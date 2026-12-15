"""Server editing and host-key safety: pure helpers, no database and no Docker needed."""

import base64
import hashlib
import json
import traceback
from unittest.mock import AsyncMock, patch

import asyncssh
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.api.admin_servers import ServerIn, ServerPatch
from app.db.models import Server
from app.errors import ApiError, install_error_handlers, sanitize_validation_errors
from app.services.servers import clean_host, clean_user, connection_revision, normalize_host, resolve_jump_patch
from app.ssh.conn import (
    HostKeyMismatch,
    RemoteError,
    SshTarget,
    fetch_host_key,
    host_key_fingerprint,
    open_remote,
    validate_private_key,
)

KEY = asyncssh.generate_private_key("ssh-ed25519")
PRIVATE_KEY = KEY.export_private_key().decode()
PUBLIC_KEY = KEY.export_public_key("openssh").decode().strip()
ENCRYPTED_KEY = KEY.export_private_key("pkcs8-pem", passphrase=b"unit-test-passphrase").decode()
OTHER_PUBLIC_KEY = asyncssh.generate_private_key("ssh-ed25519").export_public_key("openssh").decode().strip()
SYNTHETIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestHostKey"
GARBAGE_PEM = "-----BEGIN OPENSSH PRIVATE KEY-----\nQUJD\n-----END OPENSSH PRIVATE KEY-----\n"

SECRET_PW = "SENTINEL-PASSWORD-9F2"
SECRET_KEY = "SENTINEL-PRIVATE-KEY-7Q1"


# --- clean_host / normalize_host ------------------------------------------


def test_clean_host_keeps_dns_case_and_strips_surrounding_whitespace():
    assert clean_host("  Example.COM  ") == "Example.COM"


@pytest.mark.parametrize("value", ["203.0.113.10", "127.0.0.1", "::1", "2001:db8::1"])
def test_clean_host_accepts_bare_ips(value):
    assert clean_host(value) == value


@pytest.mark.parametrize("value,expected", [("[2001:db8::1]", "2001:db8::1"), ("[::1]", "::1"),
                                            ("[203.0.113.10]", "203.0.113.10")])
def test_clean_host_returns_ipv6_without_brackets(value, expected):
    assert clean_host(value) == expected


@pytest.mark.parametrize("value", ["example.com:22", "203.0.113.10:22", "[2001:db8::1]:22", "https://example.com",
                                   "ssh://example.com", "user@example.com", "example.com/path", "example.com#frag",
                                   "example.com?q=1", "a\\b", 'a"b', "a'b", "a<b", "a>b", "a|b", "ho st", ".",
                                   "[example.com]", "example.com]", "[example.com", "", "$(id)", "`id`", "a;b", "a&b",
                                   "-flag", "a*b", "a{b}"])
def test_clean_host_rejects_ports_urls_credentials_and_brackets(value):
    with pytest.raises(ValueError):
        clean_host(value)


@pytest.mark.parametrize("value", ["example.com\x00", "exa\tmple", "exam\nple", "example\rcom", "example\x7fcom",
                                   "example.com\u001b[31m"])
def test_clean_host_rejects_control_characters(value):
    with pytest.raises(ValueError):
        clean_host(value)


def test_clean_host_allow_empty_returns_none_but_still_rejects_control_chars():
    assert clean_host("", allow_empty=True) is None
    assert clean_host("   ", allow_empty=True) is None
    with pytest.raises(ValueError):
        clean_host("", allow_empty=False)
    with pytest.raises(ValueError):
        clean_host("\x00", allow_empty=True)


@pytest.mark.parametrize("value,expected", [("EXAMPLE.COM.", "example.com"), ("  Example.com  ", "example.com"),
                                            ("[2001:DB8::1]", "2001:db8::1"), ("2001:0db8:0000::1", "2001:db8::1"),
                                            ("203.0.113.10", "203.0.113.10")])
def test_normalize_host_canonicalises(value, expected):
    assert normalize_host(value) == expected


def test_normalize_host_treats_bracketed_and_bare_ipv6_as_one_host():
    assert normalize_host("[::1]") == normalize_host("::1")
    assert normalize_host("[2001:db8::1]") == normalize_host("2001:DB8::1")


# --- clean_user -------------------------------------------------------------


def test_clean_user_strips_and_accepts_a_login():
    assert clean_user("  jump-user ") == "jump-user"


@pytest.mark.parametrize("value", ["", "   ", "ro ot", "ro\tot", "root\n", "root\x00", "x" * 65])
def test_clean_user_rejects_empty_whitespace_control_and_overlong(value):
    with pytest.raises(ValueError):
        clean_user(value)


# --- validate_private_key ---------------------------------------------------


def test_validate_private_key_accepts_a_generated_key():
    validate_private_key(PRIVATE_KEY)  # must not raise


@pytest.mark.parametrize("key", ["not-a-key", "", GARBAGE_PEM, ENCRYPTED_KEY, f"{SECRET_KEY} malformed material"])
def test_validate_private_key_rejects_without_echoing_the_key(key):
    with pytest.raises(ValueError) as e:
        validate_private_key(key)
    assert str(e.value) == "invalid or passphrase-protected SSH private key"
    rendered = "".join(traceback.format_exception(type(e.value), e.value, e.value.__traceback__))
    assert SECRET_KEY not in rendered and SECRET_KEY not in str(e.value)
    assert "PRIVATE KEY" not in str(e.value)


def test_validate_private_key_rejects_a_passphrase_protected_key():
    with pytest.raises(ValueError, match="passphrase-protected"):
        validate_private_key(ENCRYPTED_KEY)
    assert asyncssh.import_private_key(ENCRYPTED_KEY, passphrase=b"unit-test-passphrase") is not None


# --- host_key_fingerprint ---------------------------------------------------


def test_host_key_fingerprint_matches_openssh_for_a_real_key():
    # asyncssh computes the same SHA256 over the wire blob: an independent oracle for the helper.
    assert host_key_fingerprint(PUBLIC_KEY) == asyncssh.import_public_key(PUBLIC_KEY).get_fingerprint()
    assert host_key_fingerprint(PUBLIC_KEY).startswith("SHA256:")
    assert host_key_fingerprint(PUBLIC_KEY) != host_key_fingerprint(OTHER_PUBLIC_KEY)


def test_host_key_fingerprint_ignores_comment_and_surrounding_whitespace():
    assert host_key_fingerprint(f"  {PUBLIC_KEY} admin@panel  ") == host_key_fingerprint(PUBLIC_KEY)


def test_host_key_fingerprint_of_the_synthetic_test_key():
    blob = SYNTHETIC_KEY.split()[1]
    expected = "SHA256:" + base64.b64encode(
        hashlib.sha256(base64.b64decode(blob + "=" * (-len(blob) % 4), validate=True)).digest()).decode().rstrip("=")
    assert host_key_fingerprint(SYNTHETIC_KEY) == expected


@pytest.mark.parametrize("value", [None, "", "   ", "\t\n"])
def test_host_key_fingerprint_of_nothing_is_none(value):
    assert host_key_fingerprint(value) is None


@pytest.mark.parametrize("line", ["ssh-ed25519 !!!not-base64!!!", "just-one-field"])
def test_host_key_fingerprint_falls_back_to_hashing_the_line(line):
    expected = "SHA256:" + base64.b64encode(hashlib.sha256(line.encode("utf-8")).digest()).decode().rstrip("=")
    assert host_key_fingerprint(line) == expected


# --- sanitize_validation_errors ---------------------------------------------


def test_sanitize_validation_errors_keeps_only_loc_type_msg():
    errors = [{"loc": ("body", "ssh_password"), "type": "string_type", "msg": "Input should be a valid string",
               "input": SECRET_PW, "ctx": {"secret": SECRET_KEY}, "url": "https://errors.pydantic.dev/2/x"}]
    out = sanitize_validation_errors(errors)
    assert out == [{"loc": ["body", "ssh_password"], "type": "string_type",
                    "msg": "Input should be a valid string"}]
    assert SECRET_PW not in json.dumps(out) and SECRET_KEY not in json.dumps(out)


def test_sanitize_validation_errors_defaults_missing_keys():
    assert sanitize_validation_errors([{}]) == [{"loc": [], "type": "", "msg": ""}]
    assert sanitize_validation_errors([]) == []


def test_raw_pydantic_errors_carry_the_secrets_so_sanitizing_is_load_bearing():
    with pytest.raises(ValidationError) as e:
        ServerIn.model_validate({"host": "203.0.113.10", "ssh_user": "root", "ssh_password": SECRET_PW,
                                 "ssh_private_key": SECRET_KEY})
    raw = json.dumps(e.value.errors(), default=str)
    assert SECRET_PW in raw and SECRET_KEY in raw  # the leak the sanitizer exists to close
    clean = json.dumps(sanitize_validation_errors(e.value.errors()))
    assert SECRET_PW not in clean and SECRET_KEY not in clean


def _validation_app() -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)

    @app.post("/servers")
    async def _create(body: ServerIn) -> dict:
        return {"ok": True}

    @app.patch("/servers/{server_id}")
    async def _patch(server_id: int, body: ServerPatch) -> dict:
        return {"ok": True}

    return app


async def test_422_never_echoes_the_submitted_secrets():
    app = _validation_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        # A missing required field makes pydantic report the whole body as `input`, secrets included.
        r = await c.post("/servers", json={"host": "203.0.113.10", "ssh_user": "root", "ssh_password": SECRET_PW,
                                           "ssh_private_key": SECRET_KEY})
        assert r.status_code == 422 and r.json()["code"] == "validation_error"
        assert SECRET_PW not in r.text and SECRET_KEY not in r.text
        assert all(set(d) == {"loc", "type", "msg"} for d in r.json()["details"])

        # Same for a nested model: JumpIn requires host and user, so its whole dict becomes `input`.
        r = await c.post("/servers", json={"name": "x", "host": "203.0.113.10", "ssh_user": "root",
                                           "ssh_jump": {"password": SECRET_PW, "private_key": SECRET_KEY}})
        assert r.status_code == 422
        assert SECRET_PW not in r.text and SECRET_KEY not in r.text
        assert any(d["loc"][:2] == ["body", "ssh_jump"] for d in r.json()["details"])

        r = await c.patch("/servers/1", json={"ssh_jump": {"host": "j", "user": "root", "port": SECRET_PW,
                                                           "password": SECRET_PW, "private_key": SECRET_KEY}})
        assert r.status_code == 422
        assert SECRET_PW not in r.text and SECRET_KEY not in r.text
        assert all(set(d) == {"loc", "type", "msg"} for d in r.json()["details"])


async def test_422_details_locate_the_offending_field_without_its_value():
    app = _validation_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/servers", json={"name": "x", "host": "bad host", "ssh_user": "root",
                                           "ssh_password": SECRET_PW})
        assert r.status_code == 422
        assert any(d["loc"] == ["body", "host"] for d in r.json()["details"])
        assert "bad host" not in r.text and SECRET_PW not in r.text


# --- resolve_jump_patch -----------------------------------------------------


def fetcher() -> tuple:
    calls: list[tuple[str, int]] = []

    async def fetch(host: str, port: int) -> str:
        calls.append((host, port))
        return f"ssh-ed25519 OBSERVED-{host}-{port}"

    return fetch, calls


def stored(**overrides) -> dict:
    return {"host": "194.87.216.254", "port": 22, "user": "root", "password": "stored-pw", "private_key": None,
            "host_key": SYNTHETIC_KEY, **overrides}


async def test_new_jump_defaults_the_port_to_22_and_pins_the_observed_key():
    fetch, calls = fetcher()
    jump, new_creds = await resolve_jump_patch(None, {"host": "jump.example.com", "user": "root",
                                                      "password": "pw"}, fetch)
    assert new_creds is True and calls == [("jump.example.com", 22)]
    assert jump == {"host": "jump.example.com", "port": 22, "user": "root", "password": "pw", "private_key": None,
                    "host_key": "ssh-ed25519 OBSERVED-jump.example.com-22"}


async def test_new_jump_requires_host_and_user():
    fetch, calls = fetcher()
    for patch_data in ({"password": "pw"}, {"host": "j", "password": "pw"}, {"user": "root", "password": "pw"}):
        with pytest.raises(ApiError) as e:
            await resolve_jump_patch(None, patch_data, fetch)
        assert e.value.status == 422 and e.value.code == "validation_error"
    assert calls == []


async def test_new_jump_without_credentials_is_rejected():
    fetch, calls = fetcher()
    with pytest.raises(ApiError) as e:
        await resolve_jump_patch(None, {"host": "j", "user": "root", "port": 22}, fetch)
    assert e.value.status == 422 and e.value.code == "ssh_jump_credentials_required"
    assert calls == []


@pytest.mark.parametrize("field", ["host", "port", "user"])
async def test_explicit_null_is_rejected(field):
    fetch, calls = fetcher()
    with pytest.raises(ApiError) as e:
        await resolve_jump_patch(stored(), {field: None}, fetch)
    assert e.value.status == 422 and e.value.code == "validation_error"
    assert calls == []


async def test_omitted_custom_port_is_preserved_when_reusing_credentials():
    fetch, calls = fetcher()
    jump, new_creds = await resolve_jump_patch(stored(port=22022), {"user": "jump2"}, fetch)
    assert new_creds is False and calls == []
    assert jump["port"] == 22022 and jump["user"] == "jump2"
    assert jump["password"] == "stored-pw" and jump["host_key"] == SYNTHETIC_KEY


async def test_missing_port_on_a_stored_jump_defaults_to_22():
    fetch, _ = fetcher()
    legacy = stored()
    legacy.pop("port")
    jump, _ = await resolve_jump_patch(legacy, {"user": "root"}, fetch)
    assert jump["port"] == 22


async def test_same_host_other_port_reuses_credentials_and_keeps_the_pinned_key():
    fetch, calls = fetcher()
    jump, new_creds = await resolve_jump_patch(stored(port=22022), {"port": 2222}, fetch)
    assert new_creds is False and calls == []  # a port change alone must not re-pin
    assert jump["port"] == 2222 and jump["host_key"] == SYNTHETIC_KEY and jump["password"] == "stored-pw"


async def test_legacy_jump_without_a_pinned_key_requires_credentials():
    fetch, calls = fetcher()
    with pytest.raises(ApiError) as e:
        await resolve_jump_patch(stored(host_key=None), {"user": "root"}, fetch)
    assert e.value.status == 422 and e.value.code == "ssh_jump_credentials_required"
    assert calls == []


async def test_changed_host_without_new_credentials_is_rejected():
    fetch, calls = fetcher()
    with pytest.raises(ApiError) as e:
        await resolve_jump_patch(stored(), {"host": "185.10.20.30"}, fetch)
    assert e.value.status == 422 and e.value.code == "ssh_jump_credentials_required"
    assert calls == []  # the stored password must never be offered to a different host


@pytest.mark.parametrize("existing,patched", [("Jump.Example.COM", "jump.example.com"),
                                              ("jump.example.com.", "JUMP.example.com"),
                                              ("[2001:db8::1]", "2001:DB8::1"),
                                              ("2001:0db8:0000::1", "[2001:db8::1]")])
async def test_host_identity_ignores_case_trailing_dot_and_ipv6_brackets(existing, patched):
    fetch, calls = fetcher()
    jump, new_creds = await resolve_jump_patch(stored(host=existing), {"host": patched}, fetch)
    assert new_creds is False and calls == []
    assert jump["host_key"] == SYNTHETIC_KEY and jump["password"] == "stored-pw"


async def test_switching_from_password_to_key_clears_the_password():
    fetch, calls = fetcher()
    jump, new_creds = await resolve_jump_patch(stored(), {"private_key": PRIVATE_KEY}, fetch)
    assert new_creds is True and calls == []  # same endpoint: the pin stays
    assert jump["password"] is None and jump["private_key"] == PRIVATE_KEY
    assert jump["host_key"] == SYNTHETIC_KEY


async def test_switching_from_key_to_password_clears_the_key():
    fetch, calls = fetcher()
    jump, new_creds = await resolve_jump_patch(stored(password=None, private_key=PRIVATE_KEY),
                                               {"password": "new-pw"}, fetch)
    assert new_creds is True and calls == []
    assert jump["private_key"] is None and jump["password"] == "new-pw"


async def test_password_whitespace_is_never_stripped():
    fetch, _ = fetcher()
    jump, _ = await resolve_jump_patch(stored(), {"password": "  p@ss with spaces  "}, fetch)
    assert jump["password"] == "  p@ss with spaces  "


async def test_invalid_new_key_is_rejected_without_echoing_it():
    fetch, calls = fetcher()
    with pytest.raises(ApiError) as e:
        await resolve_jump_patch(stored(), {"private_key": f"{SECRET_KEY} broken"}, fetch)
    assert e.value.status == 422 and e.value.code == "invalid_ssh_key"
    assert SECRET_KEY not in e.value.message and calls == []


async def test_new_credentials_on_the_same_endpoint_keep_the_pinned_key():
    fetch, calls = fetcher()
    jump, new_creds = await resolve_jump_patch(stored(port=22022), {"password": "rotated"}, fetch)
    assert new_creds is True and calls == []
    assert jump["host_key"] == SYNTHETIC_KEY and jump["password"] == "rotated" and jump["port"] == 22022


async def test_new_credentials_on_a_changed_endpoint_pin_the_new_key():
    fetch, calls = fetcher()
    jump, new_creds = await resolve_jump_patch(stored(port=22022), {"host": "185.10.20.30",
                                                                    "password": "pw"}, fetch)
    assert new_creds is True and calls == [("185.10.20.30", 22022)]
    assert jump["host_key"] == "ssh-ed25519 OBSERVED-185.10.20.30-22022"
    assert jump["host"] == "185.10.20.30" and jump["port"] == 22022


async def test_empty_credential_strings_count_as_absent():
    fetch, calls = fetcher()
    jump, new_creds = await resolve_jump_patch(stored(), {"password": "", "private_key": ""}, fetch)
    assert new_creds is False and calls == [] and jump["password"] == "stored-pw"


async def test_invalid_host_or_user_in_a_patch_is_a_422():
    fetch, calls = fetcher()
    for patch_data in ({"host": "bad host", "password": "pw"}, {"user": "ro ot", "password": "pw"},
                       {"host": "jump:22", "password": "pw"}):
        with pytest.raises(ApiError) as e:
            await resolve_jump_patch(stored(), patch_data, fetch)
        assert e.value.status == 422 and e.value.code == "validation_error"
    assert calls == []


async def test_a_string_port_from_a_legacy_record_is_coerced():
    fetch, calls = fetcher()
    jump, _ = await resolve_jump_patch(stored(port="22022"), {"user": "root"}, fetch)
    assert jump["port"] == 22022 and calls == []


# --- fetch_host_key / host-key mismatch propagation -------------------------


async def test_fetch_host_key_propagates_a_jump_host_key_mismatch():
    jump = SshTarget(host="jump.example.com", port=22, user="root", password="pw", private_key=None,
                     host_key=PUBLIC_KEY)

    async def refuse(host, port, **kwargs):
        raise asyncssh.HostKeyNotVerifiable("host key mismatch")

    with patch("app.ssh.conn.asyncssh.connect", side_effect=refuse), pytest.raises(HostKeyMismatch) as e:
        await fetch_host_key("203.0.113.10", 22, jump=jump)
    assert "jump.example.com" in str(e.value)
    assert not isinstance(e.value, asyncssh.Error)  # so _fetch_host_key can map it to 409, not 502


async def test_fetch_host_key_still_wraps_transport_failures():
    async def refuse(host, port, **kwargs):
        raise OSError("connection refused")

    with patch("app.ssh.conn.asyncssh.get_server_host_key", side_effect=refuse), pytest.raises(RemoteError) as e:
        await fetch_host_key("203.0.113.10", 22)
    assert "cannot reach 203.0.113.10:22" in str(e.value)


# --- L3: strict RFC 1123 DNS allowlist and Unicode Cf rejection --------------


@pytest.mark.parametrize("value", ["h", "example.com", "sub-1.example.com.", "Example.COM", "a.b", "host"])
def test_clean_host_accepts_strict_dns_names(value):
    assert clean_host(value) == value


@pytest.mark.parametrize("value", ["-a.com", "a-.com", "a..b", ".a", "bad_host", "a_b.com", "example-.com",
                                   "-example.com", "a" * 64 + ".com", "example.com\u202e", "example\u200b.com",
                                   "example\u200f.com", "\u0435xample.com"])
def test_clean_host_rejects_malformed_or_confusable_dns(value):
    with pytest.raises(ValueError):
        clean_host(value)


def test_clean_host_rejects_a_overlong_hostname():
    with pytest.raises(ValueError):
        clean_host(".".join(["a" * 63] * 4) + ".com")  # 4*63 + 3 dots + 4 = 260 > 253


def test_has_control_chars_rejects_format_characters():
    from app.services.servers import has_control_chars

    assert has_control_chars("abc\u202edef")  # bidi override
    assert has_control_chars("abc\u200bdef")  # zero-width space
    assert has_control_chars("abc\x00def")  # control
    assert not has_control_chars("example.com")


def test_format_characters_are_also_rejected_in_names_and_users():
    # has_control_chars is shared, so the Cf rejection deliberately widens to display names and SSH users.
    from app.api.admin_servers import _clean_name_value

    with pytest.raises(ValueError):
        _clean_name_value("bad\u200bname")
    with pytest.raises(ValueError):
        clean_user("bad\u202euser")


# --- H1: connection revision ------------------------------------------------


def _revision_server(**overrides) -> Server:
    base = {"name": "s", "host": "h", "ssh_port": 22, "ssh_user": "root", "ssh_secret_enc": "enc1",
            "host_key": "key1", "ssh_jump_enc": None}
    return Server(**{**base, **overrides})


def test_connection_revision_is_deterministic_domain_separated_and_sensitive():
    server = _revision_server()
    rev = connection_revision(server)
    assert rev == connection_revision(server)
    assert len(rev) == 64 and all(c in "0123456789abcdef" for c in rev)
    bare = hashlib.sha256(json.dumps([server.host, server.ssh_port, server.ssh_user, server.ssh_secret_enc,
                                      server.host_key, server.ssh_jump_enc]).encode()).hexdigest()
    assert rev != bare  # the domain-separation prefix makes it a distinct token
    for field, value in [("host", "h2"), ("ssh_port", 2222), ("ssh_user", "admin"), ("ssh_secret_enc", "enc2"),
                         ("host_key", "key2"), ("ssh_jump_enc", "jump-enc")]:
        assert connection_revision(_revision_server(**{field: value})) != rev
    # metadata that is not part of the connection does not bump the revision
    assert connection_revision(_revision_server(name="other", client_host="relay", bandwidth_mbps=100)) == rev


# --- H2: fail closed on a missing host-key pin ------------------------------


async def test_open_remote_fails_closed_on_an_unpinned_target():
    target = SshTarget(host="h", port=22, user="root", password="pw", private_key=None, host_key=None)
    with patch("app.ssh.conn.asyncssh.connect", new=AsyncMock()) as connect, pytest.raises(HostKeyMismatch):
        async with open_remote(target):
            pass
    connect.assert_not_called()  # refused before any connection is attempted


async def test_fetch_host_key_fails_closed_on_an_unpinned_jump():
    jump = SshTarget(host="jump.example.com", port=22, user="root", password="pw", private_key=None, host_key=None)
    with patch("app.ssh.conn.asyncssh.connect", new=AsyncMock()) as connect, \
            patch("app.ssh.conn.asyncssh.get_server_host_key", new=AsyncMock()) as get_key, \
            pytest.raises(HostKeyMismatch):
        await fetch_host_key("203.0.113.10", 22, jump=jump)
    connect.assert_not_called()
    get_key.assert_not_called()


async def test_allow_unpinned_permits_a_first_contact_connection():
    target = SshTarget(host="h", port=22, user="root", password="pw", private_key=None, host_key=None,
                       allow_unpinned=True)

    class FakeConn:
        def close(self):
            pass

        async def wait_closed(self):
            return None

    with patch("app.ssh.conn.asyncssh.connect", new=AsyncMock(return_value=FakeConn())) as connect:
        async with open_remote(target) as remote:
            assert remote.host == "h"
    connect.assert_awaited_once()
