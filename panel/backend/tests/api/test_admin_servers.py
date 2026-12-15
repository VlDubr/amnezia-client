import json

import asyncssh
import pytest
from sqlalchemy import select

from app.db.models import AuditLog, Config, Job, Server
from app.security.secretbox import SecretBox
from app.ssh.conn import HostKeyMismatch, host_key_fingerprint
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
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept", headers=bearer(admin_token))
    assert r.status_code == 202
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

    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"ssh_jump": None}, headers=bearer(admin_token))
    assert r.json()["ssh_jump"] is None
    await db.refresh(await db.get(Server, s["id"]))
    row = await db.get(Server, s["id"])
    assert row.ssh_jump_enc is None

    # replacing the jump keeps the already pinned server host key (a changed key needs host-key/accept)
    new_jump = {"host": "185.10.20.30", "port": 22022, "user": "jump", "private_key": PRIVATE_KEY}
    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"ssh_jump": new_jump}, headers=bearer(admin_token))
    assert r.json()["ssh_jump"] == {"host": "185.10.20.30", "port": 22022, "user": "jump"}
    assert "PRIVATE KEY" not in r.text
    row = await reload_server(db, s["id"])
    assert json.loads(SecretBox(MASTER_KEY).decrypt(row.ssh_jump_enc))["private_key"] == PRIVATE_KEY
    assert row.host_key == DEFAULT_HOST_KEY


# --- editing the connection -------------------------------------------------


async def test_patch_edits_name_host_port_and_user(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"name": "renamed", "host": "198.51.100.7", "ssh_port": 2222, "ssh_user": "admin"},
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
    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"host": "198.51.100.7"},
                           headers=bearer(admin_token))
    assert r.status_code == 200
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
    r = await client.get(f"/api/admin/servers/{s['id']}/host-key", headers=bearer(admin_token))
    assert r.status_code == 200 and r.json()["changed"] is True
    assert r.json()["observed_host_key"] == SERVER_KEY_2
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json={"expected_host": "198.51.100.7",
                                "expected_fingerprint": host_key_fingerprint(SERVER_KEY_2)},
                          headers=bearer(admin_token))
    assert r.status_code == 202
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
    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"ssh_password": "  n3w-p@ss  "},
                           headers=bearer(admin_token))
    assert r.status_code == 200 and "n3w-p@ss" not in r.text and "sync_job_id" in r.json()
    row = await reload_server(db, s["id"])
    assert json.loads(SecretBox(MASTER_KEY).decrypt(row.ssh_secret_enc))["password"] == "  n3w-p@ss  "


async def test_patch_switches_the_server_from_password_to_a_private_key(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"ssh_private_key": PRIVATE_KEY},
                           headers=bearer(admin_token))
    assert r.status_code == 200 and "BEGIN OPENSSH PRIVATE KEY" not in r.text
    secret = json.loads(SecretBox(MASTER_KEY).decrypt((await reload_server(db, s["id"])).ssh_secret_enc))
    assert secret == {"password": None, "private_key": PRIVATE_KEY}


async def test_invalid_ssh_keys_are_rejected_before_any_connection(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    before = len(fake_remote.host_key_calls)
    cases = [("PATCH", f"/api/admin/servers/{s['id']}", {"ssh_private_key": f"{SECRET_KEY} broken"}),
             ("PATCH", f"/api/admin/servers/{s['id']}", {"ssh_jump": {"host": "j", "user": "root",
                                                                     "private_key": "not-a-key"}}),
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
    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"ssh_jump": {"user": "jump2"}},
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
    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"ssh_jump": {"port": 2222}},
                           headers=bearer(admin_token))
    assert r.status_code == 200 and r.json()["ssh_jump"]["port"] == 2222
    assert len(fake_remote.host_key_calls) == before
    jump = await sealed_jump(db, s["id"])
    assert jump["host_key"] == JUMP_KEY_1 and jump["password"] == "juMp-s3cret"


async def test_patch_jump_to_a_new_host_needs_credentials(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"ssh_jump": {"host": "185.10.20.30"}},
                           headers=bearer(admin_token))
    assert r.status_code == 422 and r.json()["code"] == "ssh_jump_credentials_required"
    assert (await sealed_jump(db, s["id"]))["host"] == JUMP_HOST  # untouched


async def test_patch_jump_with_new_credentials_pins_the_new_endpoint(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    fake_remote.host_keys[("185.10.20.30", 22)] = JUMP_KEY_2
    r = await client.patch(f"/api/admin/servers/{s['id']}",
                           json={"ssh_jump": {"host": "185.10.20.30", "password": "new-jump-pw"}},
                           headers=bearer(admin_token))
    assert r.status_code == 200 and r.json()["ssh_jump"] == {"host": "185.10.20.30", "port": 22, "user": "root"}
    assert "new-jump-pw" not in r.text
    jump = await sealed_jump(db, s["id"])
    assert jump["host_key"] == JUMP_KEY_2 and jump["password"] == "new-jump-pw"
    assert ("185.10.20.30", 22, None) in fake_remote.host_key_calls


@pytest.mark.parametrize("field", ["host", "port", "user"])
async def test_patch_jump_rejects_explicit_nulls(client, admin_token, app, fake_remote, field):
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"ssh_jump": {field: None}},
                           headers=bearer(admin_token))
    assert r.status_code == 422 and r.json()["code"] == "validation_error"


async def test_patch_jump_none_is_audited_as_null(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    r = await client.patch(f"/api/admin/servers/{s['id']}", json={"ssh_jump": None}, headers=bearer(admin_token))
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
                                 "ssh_jump": {"password": "rotated-jump-pw"}}, headers=bearer(admin_token))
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

    r = await client.get(f"/api/admin/servers/{s['id']}/host-key", headers=bearer(admin_token))
    assert r.status_code == 200, r.text
    assert r.json() == {"target": "server", "host": SERVER_HOST, "port": 22, "current_host_key": SERVER_KEY_1,
                        "current_fingerprint": host_key_fingerprint(SERVER_KEY_1), "observed_host_key": SERVER_KEY_2,
                        "observed_fingerprint": host_key_fingerprint(SERVER_KEY_2), "changed": True}
    assert fake_remote.host_key_calls[-1][2] is not None  # reached through the stored jump

    r = await client.get(f"/api/admin/servers/{s['id']}/host-key", params={"target": "jump"},
                         headers=bearer(admin_token))
    assert r.status_code == 200
    assert r.json() == {"target": "jump", "host": JUMP_HOST, "port": 22, "current_host_key": JUMP_KEY_1,
                        "current_fingerprint": host_key_fingerprint(JUMP_KEY_1), "observed_host_key": JUMP_KEY_2,
                        "observed_fingerprint": host_key_fingerprint(JUMP_KEY_2), "changed": True}
    assert fake_remote.host_key_calls[-1] == (JUMP_HOST, 22, None)  # no credentials sent to the jump

    assert (await reload_server(db, s["id"])).host_key == SERVER_KEY_1  # read-only
    assert (await sealed_jump(db, s["id"]))["host_key"] == JUMP_KEY_1


async def test_inspect_host_key_without_a_jump_is_422(client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.get(f"/api/admin/servers/{s['id']}/host-key", params={"target": "jump"},
                         headers=bearer(admin_token))
    assert r.status_code == 422 and r.json()["code"] == "no_ssh_jump"
    r = await client.get(f"/api/admin/servers/{s['id']}/host-key", headers=bearer(admin_token))
    assert r.status_code == 200 and r.json()["changed"] is False


async def test_accept_host_key_rotates_the_destination_only(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    fake_remote.host_keys[(SERVER_HOST, 22)] = SERVER_KEY_2
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json={"target": "server", "expected_host": SERVER_HOST, "expected_port": 22,
                                "expected_fingerprint": host_key_fingerprint(SERVER_KEY_2)},
                          headers=bearer(admin_token))
    assert r.status_code == 202, r.text
    assert r.json()["target"] == "server" and r.json()["host_key"] == SERVER_KEY_2
    assert r.json()["fingerprint"] == host_key_fingerprint(SERVER_KEY_2)
    assert (await db.get(Job, r.json()["job_id"])).kind == "reconcile"
    assert (await reload_server(db, s["id"])).host_key == SERVER_KEY_2
    assert (await sealed_jump(db, s["id"]))["host_key"] == JUMP_KEY_1  # the jump pin is untouched


async def test_accept_host_key_rotates_the_jump_only(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    fake_remote.host_keys[(JUMP_HOST, 22)] = JUMP_KEY_2
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json={"target": "jump", "expected_host": JUMP_HOST, "expected_port": 22,
                                "expected_fingerprint": host_key_fingerprint(JUMP_KEY_2)},
                          headers=bearer(admin_token))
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
    for target, key in (("jump", JUMP_KEY_2), ("server", SERVER_KEY_2)):
        r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                              json={"target": target, "expected_fingerprint": host_key_fingerprint(key)},
                              headers=bearer(admin_token))
        assert r.status_code == 202, r.text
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
                          json={"expected_fingerprint": host_key_fingerprint(SERVER_KEY_1)},
                          headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "host_key_changed_again"
    assert (await reload_server(db, s["id"])).host_key == SERVER_KEY_1


@pytest.mark.parametrize("payload", [{"expected_host": "198.51.100.99"}, {"expected_port": 2222},
                                     {"expected_host": "198.51.100.99", "expected_port": 2222}])
async def test_accept_host_key_rejects_a_stale_endpoint(db, client, admin_token, app, fake_remote, payload):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept", json=payload,
                          headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "conflict"
    assert (await reload_server(db, s["id"])).host_key == SERVER_KEY_1


async def test_accept_host_key_rejects_a_stale_jump_endpoint(db, client, admin_token, app, fake_remote):
    pin_keys(fake_remote)
    s = await add_server(client, admin_token, app, ssh_jump=JUMP)
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json={"target": "jump", "expected_host": SERVER_HOST}, headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "conflict"
    assert (await sealed_jump(db, s["id"]))["host_key"] == JUMP_KEY_1


async def test_accept_host_key_normalises_the_expected_host(db, client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app, host="Example.COM")
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept",
                          json={"expected_host": "example.com."}, headers=bearer(admin_token))
    assert r.status_code == 202, r.text


async def test_accept_host_key_without_a_jump_is_422(client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept", json={"target": "jump"},
                          headers=bearer(admin_token))
    assert r.status_code == 422 and r.json()["code"] == "no_ssh_jump"


async def test_host_key_mismatch_is_a_409_not_a_502(client, admin_token, app, fake_remote):
    s = await add_server(client, admin_token, app)

    async def mismatching(host, port, jump=None):
        raise HostKeyMismatch(f"host key of {host} changed")

    app.state.fetch_host_key = mismatching
    r = await client.get(f"/api/admin/servers/{s['id']}/host-key", headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "jump_host_key_mismatch"
    r = await client.post(f"/api/admin/servers/{s['id']}/host-key/accept", headers=bearer(admin_token))
    assert r.status_code == 409 and r.json()["code"] == "jump_host_key_mismatch"
