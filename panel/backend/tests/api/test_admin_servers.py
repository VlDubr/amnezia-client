import json

import asyncssh
import pytest
from sqlalchemy import select

from app.db.models import AuditLog, Config, Job, Server
from app.security.secretbox import SecretBox
from app.ssh.conn import HostKeyMismatch, RemoteError, host_key_fingerprint
from tests.conftest import MASTER_KEY, add_server, bearer, registered_user, run_jobs
from tests.fakes import DEFAULT_HOST_KEY


def public_key() -> str:
    return asyncssh.generate_private_key("ssh-ed25519").export_public_key("openssh").decode().strip()


PRIVATE_KEY = asyncssh.generate_private_key("ssh-ed25519").export_private_key().decode()
SERVER_KEY_1, SERVER_KEY_2 = public_key(), public_key()
JUMP_KEY_1, JUMP_KEY_2 = public_key(), public_key()
SERVER_HOST, JUMP_HOST = "203.0.113.10", "194.87.216.254"
SECRET_PW, SECRET_KEY = "SENTINEL-PASSWORD-9F2", "SENTINEL-PRIVATE-KEY-7Q1"


async def reload_server(db, server_id: int) -> Server:
    row = await db.get(Server, server_id)
    await db.refresh(row)  # the API wrote through its own session
    return row


async def sealed_jump(db, server_id: int) -> dict:
    return json.loads(SecretBox(MASTER_KEY).decrypt((await reload_server(db, server_id)).ssh_jump_enc))


async def last_update_audit(db) -> AuditLog:
    return (await db.execute(select(AuditLog).where(AuditLog.action == "server_update")
                             .order_by(AuditLog.id.desc()))).scalars().first()


def pin_keys(fake_remote, *, server: str | None = None, jump: str | None = None) -> None:
    """What each endpoint answers with; the panel pins whatever it sees when the server is added."""
    fake_remote.host_keys[(SERVER_HOST, 22)] = server or SERVER_KEY_1
    fake_remote.host_keys[(JUMP_HOST, 22)] = jump or JUMP_KEY_1


def accept_body(s, observed_key, *, target="server", host=None, port=22, revision=None) -> dict:
    """A complete host-key/accept body bound to the endpoint, fingerprint and revision the admin reviewed."""
    return {
        "target": target,
        "expected_host": host if host is not None else (JUMP_HOST if target == "jump" else s["host"]),
        "expected_port": port,
        "expected_fingerprint": host_key_fingerprint(observed_key),
        "expected_revision": revision if revision is not None else s["connection_revision"],
    }


async def current_revision(client, admin_token, server_id) -> str:
    r = await client.get(f"/api/admin/servers/{server_id}", headers=bearer(admin_token))
    assert r.status_code == 200, r.text
    return r.json()["connection_revision"]


async def test_add_server_imports_containers_and_clients(db, client, admin_token, app, fake_remote):
    r = await client.post("/api/admin/servers", json={"name": "nl-1", "host": "203.0.113.10", "ssh_user": "root",
                                                      "ssh_password": "secret"}, headers=bearer(admin_token))
    assert r.status_code == 202
    body = r.json()
    assert "ssh_password" not in body["server"] and "secret" not in r.text
    assert body["server"]["host_key"].startswith("ssh-ed25519")
    job = await client.get(f"/api/jobs/{body['job_id']}", headers=bearer(admin_token))
    assert job.json()["status"] == "queued"
    await run_jobs(app)
    assert (await client.get(f"/api/jobs/{body['job_id']}", headers=bearer(admin_token))).json()["status"] == "done"

    server = (await client.get(f"/api/admin/servers/{body['server']['id']}", headers=bearer(admin_token))).json()
    assert server["containers"] == [{"container": "amnezia-awg2", "title": "AmneziaWG", "port": "55424"}]
    assert server["imported_at"] is not None and server["last_error"] is None
    orphans = (await db.execute(select(Config.client_id).where(Config.user_id.is_(None)))).scalars().all()
    assert sorted(orphans) == ["pubA=", "pubB="]


async def test_ssh_secret_is_encrypted(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app, ssh_password="p@ss-123")
    row = await db.get(Server, s["id"])
    assert "p@ss-123" not in row.ssh_secret_enc
    assert b"p@ss-123" in SecretBox(MASTER_KEY).decrypt(row.ssh_secret_enc)


async def test_add_server_requires_a_credential(client, admin_token, fake_remote):
    r = await client.post("/api/admin/servers", json={"name": "x", "host": "h", "ssh_user": "root"},
                          headers=bearer(admin_token))
    assert r.status_code == 422 and r.json()["code"] == "ssh_credentials_required"


async def test_unreachable_server_is_rejected(client, admin_token, fake_remote):
    fake_remote.fail_with = "timed out"
    r = await client.post("/api/admin/servers", json={"name": "x", "host": "h", "ssh_user": "root",
                                                      "ssh_password": "p"}, headers=bearer(admin_token))
    assert r.status_code == 502 and r.json()["code"] == "server_unreachable"


async def test_list_patch_and_delete(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    listing = (await client.get("/api/admin/servers", headers=bearer(admin_token))).json()
    assert [x["id"] for x in listing] == [s["id"]] and listing[0]["configs_count"] == 2
    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"name": "renamed", "enabled_for_users": False},
                           headers=bearer(admin_token))
    assert r.json()["name"] == "renamed" and r.json()["enabled_for_users"] is False
    assert (await client.delete(f"/api/admin/servers/{s['id']}", headers=bearer(admin_token))).status_code == 204
    assert (await client.get(f"/api/admin/servers/{s['id']}", headers=bearer(admin_token))).status_code == 404
    assert (await db.execute(select(Config))).first() is None
    assert len(fake_remote.files) > 0  # the server itself is left untouched


async def test_sync_is_deduplicated(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    a = await client.post(f"/api/admin/servers/{s['id']}/sync", headers=bearer(admin_token))
    b = await client.post(f"/api/admin/servers/{s['id']}/sync", headers=bearer(admin_token))
    assert a.status_code == 202 and a.json()["job_id"] == b.json()["job_id"]


async def test_host_key_change_fails_job_until_accepted(db, client, admin_token, app, fake_remote):
    from app.ssh.conn import HostKeyMismatch

    s = await add_server(client, admin_token, app)
    good_factory = app.state.remote_factory

    def mismatching(server):
        raise HostKeyMismatch("host key of h changed")

    app.state.remote_factory = mismatching
    job_id = (await client.post(f"/api/admin/servers/{s['id']}/sync", headers=bearer(admin_token))).json()["job_id"]
    await run_jobs(app)
    job = (await client.get(f"/api/jobs/{job_id}", headers=bearer(admin_token))).json()
    assert job["status"] == "failed" and "host_key_mismatch" in job["last_error"]
    server = (await client.get(f"/api/admin/servers/{s['id']}", headers=bearer(admin_token))).json()
    assert "host_key_mismatch" in server["last_error"]

    app.state.remote_factory = good_factory
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, DEFAULT_HOST_KEY), headers=bearer(admin_token))
    assert r.status_code == 202, r.text
    await run_jobs(app)
    server = (await client.get(f"/api/admin/servers/{s['id']}", headers=bearer(admin_token))).json()
    assert server["last_error"] is None


async def test_install_container_validates_type(client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.post(f"/api/admin/servers/{s['id']}/containers", json={"container": "amnezia-sftp"},
                          headers=bearer(admin_token))
    assert r.status_code == 422 and r.json()["code"] == "unsupported_container"


async def test_install_container_enqueues_job(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.post(f"/api/admin/servers/{s['id']}/containers",
                          json={"container": "amnezia-wireguard", "port": "51999"}, headers=bearer(admin_token))
    assert r.status_code == 202
    job = await db.get(Job, r.json()["job_id"])
    assert job.kind == "install_container" and job.payload_json == {"container": "amnezia-wireguard",
                                                                    "port": "51999"}


async def test_user_cannot_manage_servers(db, client, fake_remote):
    _, token = await registered_user(db, client)
    assert (await client.get("/api/admin/servers", headers=bearer(token))).status_code == 403


async def test_installable_protocols(client, admin_token):
    r = await client.get("/api/admin/servers/installable", headers=bearer(admin_token))
    names = {c["container"]: c["title"] for c in r.json()}
    assert {"amnezia-awg2", "amnezia-wireguard", "amnezia-xray", "amnezia-openvpn", "amnezia-socks5proxy",
            "amnezia-telemt", "amnezia-mtproxy"} <= set(names)
    assert "amnezia-ipsec" not in names and names["amnezia-xray"] == "XRay"


async def test_install_port_must_be_a_real_port(client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    for port in ("0", "70000"):
        r = await client.post(f"/api/admin/servers/{s['id']}/containers",
                              json={"container": "amnezia-wireguard", "port": port}, headers=bearer(admin_token))
        assert r.status_code == 422, port


JUMP = {"host": "194.87.216.254", "port": 22, "user": "root", "password": "juMp-s3cret"}


async def test_add_server_with_relay_and_jump(db, client, admin_token, app, fake_remote):
    from sqlalchemy import select as sa_select

    from app.db.models import AuditLog

    r = await client.post("/api/admin/servers",
                          json={"name": "de-1", "host": "31.76.54.100", "ssh_user": "root", "ssh_password": "pw",
                                "client_host": "89.37.193.163", "ssh_jump": JUMP}, headers=bearer(admin_token))
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["server"]["client_host"] == "89.37.193.163"
    assert body["server"]["ssh_jump"] == {"host": "194.87.216.254", "port": 22, "user": "root"}
    assert "juMp-s3cret" not in r.text and "password" not in str(body["server"]["ssh_jump"])
    await run_jobs(app)
    server = (await client.get(f"/api/admin/servers/{body['server']['id']}", headers=bearer(admin_token))).json()
    assert server["ssh_jump"] == {"host": "194.87.216.254", "port": 22, "user": "root"}
    row = await db.get(Server, body["server"]["id"])
    assert "juMp-s3cret" not in row.ssh_jump_enc
    assert b"juMp-s3cret" in SecretBox(MASTER_KEY).decrypt(row.ssh_jump_enc)
    assert row.ssh_jump_enc  # sealed, with the jump host key inside
    entry = (await db.execute(sa_select(AuditLog).where(AuditLog.action == "server_add"))).scalar_one()
    assert entry.details_json["ssh_jump"] == {"host": "194.87.216.254", "port": 22, "user": "root"}
    assert "juMp-s3cret" not in str(entry.details_json)


async def test_add_server_jump_requires_a_credential(client, admin_token, fake_remote):
    r = await client.post("/api/admin/servers",
                          json={"name": "x", "host": "h", "ssh_user": "root", "ssh_password": "p",
                                "ssh_jump": {"host": "j", "user": "root"}}, headers=bearer(admin_token))
    assert r.status_code == 422


async def test_patch_client_host_and_jump_clearing(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app, client_host="89.37.193.163", ssh_jump=JUMP)
    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"client_host": None}, headers=bearer(admin_token))
    assert r.json()["client_host"] is None
    assert r.json()["ssh_jump"] == {"host": "194.87.216.254", "port": 22, "user": "root"}  # untouched
    await db.refresh(await db.get(Server, s["id"]))
    row = await db.get(Server, s["id"])
    assert row.ssh_jump_enc is not None

    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_jump": None, "expected_revision": s["connection_revision"]},
                           headers=bearer(admin_token))
    assert r.json()["ssh_jump"] is None
    rev_after_clear = r.json()["connection_revision"]
    await db.refresh(await db.get(Server, s["id"]))
    row = await db.get(Server, s["id"])
    assert row.ssh_jump_enc is None

    # replacing the jump keeps the already pinned server host key (a changed key needs host-key/accept)
    new_jump = {"host": "185.10.20.30", "port": 22022, "user": "jump", "private_key": PRIVATE_KEY}
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_jump": new_jump, "expected_revision": rev_after_clear},
                           headers=bearer(admin_token))
    assert r.json()["ssh_jump"] == {"host": "185.10.20.30", "port": 22022, "user": "jump"}
    assert "PRIVATE KEY" not in r.text
    row = await reload_server(db, s["id"])
    assert json.loads(SecretBox(MASTER_KEY).decrypt(row.ssh_jump_enc))["private_key"] == PRIVATE_KEY
    assert row.host_key == DEFAULT_HOST_KEY


# --- editing the connection -------------------------------------------------


async def test_patch_edits_name_host_port_and_user(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"name": "renamed", "host": "198.51.100.7", "ssh_port": 2222, "ssh_user": "admin",
                                 "expected_revision": s["connection_revision"]},
                           headers=bearer(admin_token))
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["name"], body["host"], body["ssh_port"], body["ssh_user"]) == ("renamed", "198.51.100.7", 2222,
                                                                               "admin")
    job = await db.get(Job, body["sync_job_id"])
    assert job.kind == "reconcile" and job.server_id == s["id"]
    row = await reload_server(db, s["id"])
    assert row.host_key == DEFAULT_HOST_KEY  # an edit never silently re-pins an already pinned key
    assert row.last_error is None


async def test_editing_the_host_keeps_the_old_pin_until_it_is_accepted(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app)
    fake_remote.host_keys[("198.51.100.7", 22)] = SERVER_KEY_2
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"host": "198.51.100.7", "expected_revision": s["connection_revision"]},
                           headers=bearer(admin_token))
    assert r.status_code == 200, r.text
    row = await reload_server(db, s["id"])
    assert row.host == "198.51.100.7" and row.host_key == SERVER_KEY_1  # carried over, never silently re-pinned

    # The stale pin makes the sync fail, as a real SSH client refuses an endpoint whose key changed.
    good_factory = app.state.remote_factory

    def mismatching(server):
        raise HostKeyMismatch(f"host key of {server.host} changed")

    app.state.remote_factory = mismatching
    await run_jobs(app)
    assert "host_key_mismatch" in (await reload_server(db, s["id"])).last_error

    # Reading a host key does not verify the destination pin (asyncssh.get_server_host_key only reads it),
    # so the admin can still see the new key and accept it: the recovery path stays open.
    app.state.remote_factory = good_factory
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", headers=bearer(admin_token))
    assert r.status_code == 200 and r.json()["changed"] is True
    assert r.json()["observed_host_key"] == SERVER_KEY_2
    rev = r.json()["connection_revision"]  # the revision after the host edit, for chaining the accept
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, SERVER_KEY_2, host="198.51.100.7", revision=rev),
                          headers=bearer(admin_token))
    assert r.status_code == 202, r.text
    await run_jobs(app)
    row = await reload_server(db, s["id"])
    assert row.host_key == SERVER_KEY_2 and row.last_error is None


async def test_patch_without_connection_changes_enqueues_no_sync(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"name": "  renamed  ", "bandwidth_mbps": 500},
                           headers=bearer(admin_token))
    assert r.status_code == 200 and r.json()["name"] == "renamed" and r.json()["bandwidth_mbps"] == 500
    assert "sync_job_id" not in r.json()


async def test_patch_rotates_the_ssh_password_keeping_its_whitespace(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_password": "  n3w-p@ss  ", "expected_revision": s["connection_revision"]},
                           headers=bearer(admin_token))
    assert r.status_code == 200 and "n3w-p@ss" not in r.text and "sync_job_id" in r.json()
    row = await reload_server(db, s["id"])
    assert json.loads(SecretBox(MASTER_KEY).decrypt(row.ssh_secret_enc))["password"] == "  n3w-p@ss  "


async def test_patch_switches_the_server_from_password_to_a_private_key(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_private_key": PRIVATE_KEY, "expected_revision": s["connection_revision"]},
                           headers=bearer(admin_token))
    assert r.status_code == 200 and "BEGIN OPENSSH PRIVATE KEY" not in r.text
    secret = json.loads(SecretBox(MASTER_KEY).decrypt((await reload_server(db, s["id"])).ssh_secret_enc))
    assert secret == {"password": None, "private_key": PRIVATE_KEY}


async def test_invalid_ssh_keys_are_rejected_before_any_connection(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    before = len(fake_remote.host_key_calls)
    cases = [("PATCH", f"/api/admin/servers/{s['id']}", {"ssh_private_key": f"{SECRET_KEY} broken",
                                                         "expected_revision": s["connection_revision"]}),
             ("PATCH", f"/api/admin/servers/{s['id']}", {"ssh_jump": {"host": "j", "user": "root",
                                                                     "private_key": "not-a-key"},
                                                         "expected_revision": s["connection_revision"]}),
             ("POST", "/api/admin/servers", {"name": "x", "host": "h", "ssh_user": "root",
                                             "ssh_private_key": "not-a-key"})]
    for method, url, payload in cases:
        r = await client.request(method, url, json=payload, headers=bearer(admin_token))
        assert r.status_code == 422 and r.json()["code"] == "invalid_ssh_key", r.text
        assert SECRET_KEY not in r.text and "not-a-key" not in r.text
    assert len(fake_remote.host_key_calls) == before  # nothing was contacted
    secret = json.loads(SecretBox(MASTER_KEY).decrypt((await reload_server(db, s["id"])).ssh_secret_enc))
    assert secret == {"password": "secret", "private_key": None}  # and nothing was stored


async def test_validation_errors_never_echo_secrets(client, admin_token, app, fake_remote):
    r = await client.post("/api/admin/servers", json={"host": SERVER_HOST, "ssh_user": "root",
                                                      "ssh_password": SECRET_PW, "ssh_private_key": SECRET_KEY},
                          headers=bearer(admin_token))
    assert r.status_code == 422 and r.json()["code"] == "validation_error"
    assert SECRET_PW not in r.text and SECRET_KEY not in r.text
    assert all(set(d) == {"loc", "type", "msg"} for d in r.json()["details"])


async def test_patch_validation_errors_never_echo_secrets(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"host": f"{SECRET_KEY} bad host", "ssh_password": SECRET_PW},
                           headers=bearer(admin_token))
    assert r.status_code == 422 and SECRET_PW not in r.text and SECRET_KEY not in r.text
    assert (await reload_server(db, s["id"])).host == SERVER_HOST


# --- partial jump edits -----------------------------------------------------


async def test_patch_jump_user_keeps_the_custom_port_credentials_and_pin(db, client, admin_token, app, fake_remote):
    fake_remote.host_keys[(JUMP_HOST, 22022)] = JUMP_KEY_1
    s = await add_server(client, admin_token, app, ssh_jump={**JUMP, "port": 22022})
    assert (await sealed_jump(db, s["id"]))["host_key"] == JUMP_KEY_1
    before = len(fake_remote.host_key_calls)
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_jump": {"user": "jump2"}, "expected_revision": s["connection_revision"]},
                           headers=bearer(admin_token))
    assert r.status_code == 200, r.text
    assert r.json()["ssh_jump"] == {"host": JUMP_HOST, "port": 22022, "user": "jump2"}
    assert len(fake_remote.host_key_calls) == before  # no re-pin, no new contact
    jump = await sealed_jump(db, s["id"])
    assert jump["password"] == "juMp-s3cret" and jump["host_key"] == JUMP_KEY_1 and jump["port"] == 22022


async def test_patch_jump_port_keeps_the_pinned_key(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    before = len(fake_remote.host_key_calls)
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_jump": {"port": 2222}, "expected_revision": s["connection_revision"]},
                           headers=bearer(admin_token))
    assert r.status_code == 200 and r.json()["ssh_jump"]["port"] == 2222
    assert len(fake_remote.host_key_calls) == before
    jump = await sealed_jump(db, s["id"])
    assert jump["host_key"] == JUMP_KEY_1 and jump["password"] == "juMp-s3cret"


async def test_patch_jump_to_a_new_host_needs_credentials(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_jump": {"host": "185.10.20.30"}, "expected_revision": s["connection_revision"]},
                           headers=bearer(admin_token))
    assert r.status_code == 422 and r.json()["code"] == "ssh_jump_credentials_required"
    assert (await sealed_jump(db, s["id"]))["host"] == JUMP_HOST  # untouched


async def test_patch_jump_with_new_credentials_pins_the_new_endpoint(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    fake_remote.host_keys[("185.10.20.30", 22)] = JUMP_KEY_2
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_jump": {"host": "185.10.20.30", "password": "new-jump-pw"},
                                 "expected_revision": s["connection_revision"]},
                           headers=bearer(admin_token))
    assert r.status_code == 200 and r.json()["ssh_jump"] == {"host": "185.10.20.30", "port": 22, "user": "root"}
    assert "new-jump-pw" not in r.text
    jump = await sealed_jump(db, s["id"])
    assert jump["host_key"] == JUMP_KEY_2 and jump["password"] == "new-jump-pw"
    assert ("185.10.20.30", 22, None) in fake_remote.host_key_calls


@pytest.mark.parametrize("field", ["host", "port", "user"])
async def test_patch_jump_rejects_explicit_nulls(client, admin_token, app, fake_remote, field):
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_jump": {field: None}, "expected_revision": s["connection_revision"]},
                           headers=bearer(admin_token))
    assert r.status_code == 422 and r.json()["code"] == "validation_error"


async def test_patch_jump_none_is_audited_as_null(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_jump": None, "expected_revision": s["connection_revision"]},
                           headers=bearer(admin_token))
    assert r.status_code == 200 and r.json()["ssh_jump"] is None
    assert (await reload_server(db, s["id"])).ssh_jump_enc is None
    entry = await last_update_audit(db)
    assert entry.details_json["ssh_jump"] is None
    assert "juMp-s3cret" not in str(entry.details_json)
    assert "ssh_jump_credentials" not in entry.details_json["fields"]


async def test_patch_audit_names_credential_changes_without_logging_secrets(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"name": "de-1", "ssh_password": "rotated-pw",
                                 "ssh_jump": {"password": "rotated-jump-pw"},
                                 "expected_revision": s["connection_revision"]}, headers=bearer(admin_token))
    assert r.status_code == 200
    entry = await last_update_audit(db)
    assert entry.details_json["fields"] == ["name", "ssh_credentials", "ssh_jump_credentials"]
    assert entry.details_json["ssh_jump"] == {"host": JUMP_HOST, "port": 22, "user": "root"}
    assert "rotated-pw" not in str(entry.details_json) and "rotated-jump-pw" not in str(entry.details_json)


# --- inspecting and accepting host keys -------------------------------------


async def test_inspect_host_key_reports_both_endpoints_without_pinning(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    fake_remote.host_keys[(SERVER_HOST, 22)] = SERVER_KEY_2
    fake_remote.host_keys[(JUMP_HOST, 22)] = JUMP_KEY_2

    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", headers=bearer(admin_token))
    assert r.status_code == 200, r.text
    assert r.json() == {"target": "server", "host": SERVER_HOST, "port": 22, "current_host_key": SERVER_KEY_1,
                        "current_fingerprint": host_key_fingerprint(SERVER_KEY_1), "observed_host_key": SERVER_KEY_2,
                        "observed_fingerprint": host_key_fingerprint(SERVER_KEY_2), "changed": True,
                        "connection_revision": s["connection_revision"]}
    assert fake_remote.host_key_calls[-1][2] is not None  # reached through the stored jump

    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", json={"target": "jump"},
                          headers=bearer(admin_token))
    assert r.status_code == 200
    assert r.json() == {"target": "jump", "host": JUMP_HOST, "port": 22, "current_host_key": JUMP_KEY_1,
                        "current_fingerprint": host_key_fingerprint(JUMP_KEY_1), "observed_host_key": JUMP_KEY_2,
                        "observed_fingerprint": host_key_fingerprint(JUMP_KEY_2), "changed": True,
                        "connection_revision": s["connection_revision"]}
    assert fake_remote.host_key_calls[-1] == (JUMP_HOST, 22, None)  # no credentials sent to the jump

    assert (await reload_server(db, s["id"])).host_key == SERVER_KEY_1  # read-only
    assert (await sealed_jump(db, s["id"]))["host_key"] == JUMP_KEY_1


async def test_inspect_host_key_without_a_jump_is_422(client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", json={"target": "jump"},
                          headers=bearer(admin_token))
    assert r.status_code == 422 and r.json()["code"] == "no_ssh_jump"
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", headers=bearer(admin_token))
    assert r.status_code == 200 and r.json()["changed"] is False


async def test_accept_host_key_rotates_the_destination_only(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    fake_remote.host_keys[(SERVER_HOST, 22)] = SERVER_KEY_2
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, SERVER_KEY_2), headers=bearer(admin_token))
    assert r.status_code == 202, r.text
    assert r.json()["target"] == "server" and r.json()["host_key"] == SERVER_KEY_2
    assert r.json()["fingerprint"] == host_key_fingerprint(SERVER_KEY_2)
    assert r.json()["connection_revision"]  # the accept response carries the new revision for chaining
    assert (await db.get(Job, r.json()["job_id"])).kind == "reconcile"
    assert (await reload_server(db, s["id"])).host_key == SERVER_KEY_2
    assert (await sealed_jump(db, s["id"]))["host_key"] == JUMP_KEY_1  # the jump pin is untouched


async def test_accept_host_key_rotates_the_jump_only(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    fake_remote.host_keys[(JUMP_HOST, 22)] = JUMP_KEY_2
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, JUMP_KEY_2, target="jump"), headers=bearer(admin_token))
    assert r.status_code == 202, r.text
    assert r.json()["target"] == "jump" and r.json()["host_key"] == JUMP_KEY_2
    assert (await reload_server(db, s["id"])).host_key == SERVER_KEY_1  # the server pin is untouched
    jump = await sealed_jump(db, s["id"])
    assert jump["host_key"] == JUMP_KEY_2 and jump["password"] == "juMp-s3cret"  # credentials kept


async def test_accept_host_key_handles_simultaneous_rotation(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    fake_remote.host_keys[(SERVER_HOST, 22)] = SERVER_KEY_2
    fake_remote.host_keys[(JUMP_HOST, 22)] = JUMP_KEY_2
    rev = s["connection_revision"]
    for target, key in (("jump", JUMP_KEY_2), ("server", SERVER_KEY_2)):
        r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                              json=accept_body(s, key, target=target, revision=rev),
                              headers=bearer(admin_token))
        assert r.status_code == 202, r.text
        rev = r.json()["connection_revision"]  # each accept changes the pin, so chain the new revision
    assert (await reload_server(db, s["id"])).host_key == SERVER_KEY_2
    assert (await sealed_jump(db, s["id"]))["host_key"] == JUMP_KEY_2
    entries = (await db.execute(select(AuditLog).where(AuditLog.action == "server_host_key_accept")
                                .order_by(AuditLog.id))).scalars().all()
    assert [(e.details_json["target"], e.details_json["host"], e.details_json["port"]) for e in entries] == [
        ("jump", JUMP_HOST, 22), ("server", SERVER_HOST, 22)]
    assert entries[-1].details_json["fingerprint"] == host_key_fingerprint(SERVER_KEY_2)
    assert "juMp-s3cret" not in str([e.details_json for e in entries])


async def test_accept_host_key_rejects_a_stale_fingerprint(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    fake_remote.host_keys[(SERVER_HOST, 22)] = SERVER_KEY_2
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, SERVER_KEY_1), headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "host_key_changed_again"
    assert (await reload_server(db, s["id"])).host_key == SERVER_KEY_1


@pytest.mark.parametrize("override", [{"expected_host": "198.51.100.99"}, {"expected_port": 2222},
                                      {"expected_host": "198.51.100.99", "expected_port": 2222}])
async def test_accept_host_key_rejects_a_stale_endpoint(db, client, admin_token, app, fake_remote, override):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    payload = {**accept_body(s, SERVER_KEY_1), **override}
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept", json=payload,
                          headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "conflict"
    assert (await reload_server(db, s["id"])).host_key == SERVER_KEY_1


async def test_accept_host_key_rejects_a_stale_jump_endpoint(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, JUMP_KEY_1, target="jump", host=SERVER_HOST),
                          headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "conflict"
    assert (await sealed_jump(db, s["id"]))["host_key"] == JUMP_KEY_1


async def test_accept_host_key_normalises_the_expected_host(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app, host="Example.COM")
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, DEFAULT_HOST_KEY, host="example.com."), headers=bearer(admin_token))
    assert r.status_code == 202, r.text


async def test_accept_host_key_without_a_jump_is_422(client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, DEFAULT_HOST_KEY, target="jump"), headers=bearer(admin_token))
    assert r.status_code == 422 and r.json()["code"] == "no_ssh_jump"


async def test_host_key_mismatch_is_a_409_not_a_502(client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)

    async def mismatching(host, port, jump=None):
        raise HostKeyMismatch(f"host key of {host} changed")

    app.state.fetch_host_key = mismatching
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "jump_host_key_mismatch"
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, DEFAULT_HOST_KEY), headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "jump_host_key_mismatch"


# --- H1: optimistic connection revision -------------------------------------


async def test_connection_patch_without_revision_is_422(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"ssh_password": "new-pw"},
                           headers=bearer(admin_token))
    assert r.status_code == 422 and r.json()["code"] == "revision_required"
    secret = json.loads(SecretBox(MASTER_KEY).decrypt((await reload_server(db, s["id"])).ssh_secret_enc))
    assert secret["password"] == "secret"  # nothing was written


async def test_metadata_patch_needs_no_revision(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"name": "renamed", "bandwidth_mbps": 500, "client_host": "89.37.193.163",
                                 "enabled_for_users": False}, headers=bearer(admin_token))
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["name"], body["bandwidth_mbps"], body["client_host"], body["enabled_for_users"]) == (
        "renamed", 500, "89.37.193.163", False)
    assert "sync_job_id" not in body
    assert body["connection_revision"] == s["connection_revision"]  # metadata edits do not bump the revision


async def test_stale_revision_is_rejected_after_another_admin_edits(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    stale_rev = s["connection_revision"]
    # Admin B changes the host (revision bumps), then accepts the new key (revision bumps again).
    fake_remote.host_keys[("198.51.100.7", 22)] = SERVER_KEY_2
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"host": "198.51.100.7", "expected_revision": stale_rev},
                           headers=bearer(admin_token))
    assert r.status_code == 200, r.text
    rev1 = r.json()["connection_revision"]
    assert rev1 != stale_rev
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, SERVER_KEY_2, host="198.51.100.7", revision=rev1),
                          headers=bearer(admin_token))
    assert r.status_code == 202, r.text
    assert r.json()["connection_revision"] != rev1
    # Admin A's password PATCH still carries the original revision -> rejected, nothing written.
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_password": "admin-a-pw", "expected_revision": stale_rev},
                           headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "server_modified"
    secret = json.loads(SecretBox(MASTER_KEY).decrypt((await reload_server(db, s["id"])).ssh_secret_enc))
    assert secret["password"] == "secret"  # Admin A's write never landed


# --- H2: a PATCH never silently pins a legacy unpinned server ----------------


async def test_patch_does_not_auto_pin_a_legacy_unpinned_server(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    row = await reload_server(db, s["id"])
    row.host_key = None  # a legacy row that predates host-key pinning
    await db.commit()
    rev = await current_revision(client, admin_token, s["id"])
    before = len(fake_remote.host_key_calls)
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_user": "admin", "expected_revision": rev}, headers=bearer(admin_token))
    assert r.status_code == 200, r.text
    assert (await reload_server(db, s["id"])).host_key is None  # never silently re-pinned
    assert len(fake_remote.host_key_calls) == before  # no outbound key fetch to pin it


async def test_legacy_unpinned_server_is_pinned_only_via_inspect_and_accept(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    row = await reload_server(db, s["id"])
    row.host_key = None
    await db.commit()
    rev = await current_revision(client, admin_token, s["id"])
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", headers=bearer(admin_token))
    assert r.status_code == 200, r.text
    assert r.json()["current_host_key"] is None and r.json()["changed"] is True
    observed = r.json()["observed_host_key"]
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, observed, revision=rev), headers=bearer(admin_token))
    assert r.status_code == 202, r.text
    assert (await reload_server(db, s["id"])).host_key == observed  # the explicit accept pins it


async def test_legacy_unpinned_jump_must_be_accepted_before_the_server(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    box = SecretBox(MASTER_KEY)
    row = await reload_server(db, s["id"])
    row.host_key = None  # a legacy row: neither the server nor its jump has a pinned key
    jump = json.loads(box.decrypt(row.ssh_jump_enc))
    jump["host_key"] = None
    row.ssh_jump_enc = box.encrypt(json.dumps(jump))
    await db.commit()

    # Model conn.py's fail-closed jump, which the in-memory fake otherwise bypasses: an unpinned jump tunnel
    # refuses to connect, so inspecting the server through it fails until the jump key is accepted first.
    real_fetch = app.state.fetch_host_key

    async def fail_closed_fetch(host, port, jump=None):
        if jump is not None and not jump.host_key:
            raise HostKeyMismatch(f"host key of {jump.host} is not pinned")
        return await real_fetch(host, port, jump=jump)

    app.state.fetch_host_key = fail_closed_fetch
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "jump_host_key_mismatch"

    # The jump is reached directly (no tunnel), so it can still be inspected and accepted.
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", json={"target": "jump"},
                          headers=bearer(admin_token))
    assert r.status_code == 200 and r.json()["current_host_key"] is None
    jump_key, rev = r.json()["observed_host_key"], r.json()["connection_revision"]
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, jump_key, target="jump", revision=rev), headers=bearer(admin_token))
    assert r.status_code == 202, r.text

    # With the jump pinned, the server inspect now works through the tunnel and can be accepted.
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", headers=bearer(admin_token))
    assert r.status_code == 200, r.text
    server_key, rev = r.json()["observed_host_key"], r.json()["connection_revision"]
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, server_key, revision=rev), headers=bearer(admin_token))
    assert r.status_code == 202, r.text
    row = await reload_server(db, s["id"])
    assert row.host_key == server_key
    assert json.loads(box.decrypt(row.ssh_jump_enc))["host_key"] == jump_key


# --- M1: host-key acceptance requires a complete, current body --------------


async def test_accept_host_key_requires_a_complete_body(client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept", headers=bearer(admin_token))
    assert r.status_code == 422 and r.json()["code"] == "validation_error"
    full = accept_body(s, DEFAULT_HOST_KEY)
    for field in ("target", "expected_host", "expected_port", "expected_fingerprint", "expected_revision"):
        partial = {k: v for k, v in full.items() if k != field}
        r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept", json=partial,
                              headers=bearer(admin_token))
        assert r.status_code == 422 and r.json()["code"] == "validation_error", (field, r.text)


async def test_accept_host_key_rejects_a_stale_revision(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    stale = s["connection_revision"]
    fake_remote.host_keys[(SERVER_HOST, 22)] = SERVER_KEY_2
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_user": "admin", "expected_revision": stale}, headers=bearer(admin_token))
    assert r.status_code == 200, r.text
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, SERVER_KEY_2, revision=stale), headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "server_modified"
    assert (await reload_server(db, s["id"])).host_key == SERVER_KEY_1  # unchanged


# --- M3: a held lock reports server_busy, never a post-commit conflict ------


async def test_patch_reports_server_busy_when_lock_held(db, client, admin_token, app, fake_remote, sessionmaker,
                                                        monkeypatch):
    import app.api.admin_servers as mod
    from app.jobs.locks import server_lock

    monkeypatch.setattr(mod, "LOCK_ACQUIRE_TIMEOUT_S", 0.2)
    s = await add_server(client, admin_token, app)
    async with server_lock(sessionmaker, s["id"]):
        r = await client.patch(f"/api/admin/servers/{s['id']}",
                               json={"ssh_user": "admin", "expected_revision": s["connection_revision"]},
                               headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "server_busy"
    assert (await reload_server(db, s["id"])).ssh_user == "root"  # the edit never landed


# --- M4: inspect is rate-limited and the old GET route is gone --------------


async def test_inspect_host_key_is_rate_limited(client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    for _ in range(20):  # the limiter allows 20 per 60s per admin; the fixed clock never slides the window
        r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", headers=bearer(admin_token))
        assert r.status_code == 200, r.text
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", headers=bearer(admin_token))
    assert r.status_code == 429 and r.json()["code"] == "rate_limited"


async def test_old_get_host_key_route_is_gone(client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.get(f"/api/admin/servers/{s['id']}/host-key", headers=bearer(admin_token))
    assert r.status_code in (404, 405)


# --- L2: raw SSH exception text never reaches the client --------------------


async def test_ssh_exception_text_is_not_leaked(client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    banner = "SSH-2.0-OpenSSH_9.9 SECRET-BANNER-7Q1 connection refused"

    async def unreachable(host, port, jump=None):
        raise RemoteError(f"cannot reach {host}:{port}: {banner}")

    app.state.fetch_host_key = unreachable
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", headers=bearer(admin_token))
    assert r.status_code == 502 and r.json()["code"] == "server_unreachable"
    assert "SECRET-BANNER-7Q1" not in r.text and "OpenSSH" not in r.text
    assert r.json()["message"] == "could not reach the SSH endpoint"

    async def mismatching(host, port, jump=None):
        raise HostKeyMismatch(f"host key of {host} changed: {banner}")

    app.state.fetch_host_key = mismatching
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/inspect", headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "jump_host_key_mismatch"
    assert "SECRET-BANNER-7Q1" not in r.text
    assert r.json()["message"] == "jump host key does not match the pinned key"
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json=accept_body(s, DEFAULT_HOST_KEY), headers=bearer(admin_token))
    assert r.status_code == 409 and "SECRET-BANNER-7Q1" not in r.text
