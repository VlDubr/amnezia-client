"""Server credentials and container discovery."""

import hashlib
import ipaddress
import json
import re
import unicodedata
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Server, ServerContainer
from app.domain.clock import Clock
from app.drivers.base import get_driver, supported_containers
from app.errors import ApiError
from app.security.secretbox import SecretBox
from app.ssh.conn import Remote, RemoteError, SshTarget, open_remote, validate_private_key

RemoteFactory = Callable[[Server], AbstractAsyncContextManager[Remote]]

_FORBIDDEN_HOST_CHARS = "/@#?\\\"'<>|$`;&()*~!{}"
# RFC 1123 label: ASCII alnum, inner hyphens allowed, no leading/trailing hyphen, 1..63 chars.
_DNS_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def has_control_chars(value: str) -> bool:
    # Cc (control) and Cf (format: bidi overrides, zero-width joiners/spaces) can both spoof or hide a host.
    return any(ord(c) < 0x20 or ord(c) == 0x7F or unicodedata.category(c) in ("Cc", "Cf") for c in value)


def clean_host(value: str, *, allow_empty: bool = False) -> str | None:
    """A bare hostname or IP. The host is interpolated into shell scripts on the server, so a scheme, port,
    path or credential must never ride along. IPv6 is returned bare, without the brackets a URL would need.
    A DNS name must be a strict RFC 1123 hostname: ASCII labels, no empty labels, no Unicode confusables."""
    if has_control_chars(value):
        raise ValueError("host must not contain control characters")
    v = value.strip()
    if not v:
        if allow_empty:
            return None
        raise ValueError("host must not be empty")
    if any(c.isspace() or c in _FORBIDDEN_HOST_CHARS for c in v):
        raise ValueError("must be a bare hostname or IP without a port")
    candidate = v[1:-1] if v.startswith("[") and v.endswith("]") else v
    if v.startswith("-") or candidate.startswith("-"):
        raise ValueError("must be a bare hostname or IP without a port")
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        if any(c in ":[]" for c in v) or v == ".":
            raise ValueError("must be a bare hostname or IP without a port") from None
        hostname = v.removesuffix(".")  # a single trailing dot is the FQDN root, not a label
        if not 1 <= len(hostname) <= 253 or not all(_DNS_LABEL_RE.fullmatch(label) for label in hostname.split(".")):
            raise ValueError("must be a bare hostname or IP without a port")
        return v
    return candidate


def connection_revision(server: Server) -> str:
    """Optimistic-concurrency token over the stored connection settings. Hashes ciphertexts, never plaintext,
    and changes whenever the endpoint, credentials, jump host or pinned host key changes. Domain-separated so
    the digest cannot collide with a hash of the same fields used for another purpose."""
    payload = json.dumps(["panel-conn-rev-v1", server.host, server.ssh_port, server.ssh_user,
                          server.ssh_secret_enc, server.host_key, server.ssh_jump_enc])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_host(host: str) -> str:
    """Canonical form for comparing two endpoints: IPs canonicalised, DNS lowercased without a trailing dot."""
    s = host.strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    try:
        return str(ipaddress.ip_address(s))
    except ValueError:
        return s.lower().rstrip(".")


def clean_user(value: str) -> str:
    if has_control_chars(value):
        raise ValueError("user must not contain control characters")
    v = value.strip()
    if not v:
        raise ValueError("user must not be empty")
    if any(c.isspace() for c in v):
        raise ValueError("user must not contain whitespace")
    if len(v) > 64:
        raise ValueError("user must be at most 64 characters")
    return v


async def resolve_jump_patch(existing_jump: dict | None, patch_data: dict[str, Any],
                             fetch_key: Callable[[str, int], Awaitable[str]]) -> tuple[dict[str, Any], bool]:
    """Merges a partial jump edit into the stored jump record and returns (record to seal, new credentials?).

    Stored credentials may only be reused for the same host that was already pinned: a different host could
    be an attacker's machine collecting the jump password. Reusing them keeps the pinned key even when the
    port changes, while new credentials on a new endpoint pin the key of that endpoint."""
    for field in ("host", "port", "user"):
        if field in patch_data and patch_data[field] is None:
            raise ApiError(422, "validation_error", "jump host, port and user cannot be null")
    if existing_jump is not None:
        host = patch_data["host"] if "host" in patch_data else existing_jump.get("host")
        port = patch_data["port"] if "port" in patch_data else (existing_jump.get("port") or 22)
        user = patch_data["user"] if "user" in patch_data else existing_jump.get("user")
    else:
        host, user, port = patch_data.get("host"), patch_data.get("user"), patch_data.get("port", 22)
        if not host or not user:
            raise ApiError(422, "validation_error", "jump host and user are required")
    try:
        host = clean_host(str(host))
        user = clean_user(str(user))
    except ValueError as e:
        raise ApiError(422, "validation_error", str(e)) from e
    port = int(port)

    raw_pw, raw_key = patch_data.get("password"), patch_data.get("private_key")
    new_pw, new_key = (raw_pw if raw_pw else None), (raw_key if raw_key else None)
    if new_key is not None:
        try:
            validate_private_key(new_key)
        except ValueError:
            raise ApiError(422, "invalid_ssh_key", "invalid or passphrase-protected SSH private key") from None
    has_new_creds = bool(new_pw or new_key)
    same_host = (existing_jump is not None and bool(existing_jump.get("host"))
                 and normalize_host(existing_jump["host"]) == normalize_host(host))
    same_endpoint = same_host and int(existing_jump.get("port") or 22) == port
    existing_host_key = existing_jump.get("host_key") if existing_jump else None
    if has_new_creds:
        final_pw, final_key = new_pw, new_key  # switching password <-> key drops the previous method
        jump_host_key = existing_host_key if (same_endpoint and existing_host_key) else await fetch_key(host, port)
    else:
        reusable = (same_host and bool(existing_jump.get("password") or existing_jump.get("private_key"))
                    and bool(existing_host_key))
        if not reusable:
            raise ApiError(422, "ssh_jump_credentials_required", "give a jump password or a private key")
        final_pw, final_key = existing_jump.get("password"), existing_jump.get("private_key")
        jump_host_key = existing_host_key  # a port change alone must not re-pin the key
    return ({"host": host, "port": port, "user": user, "password": final_pw, "private_key": final_key,
             "host_key": jump_host_key}, has_new_creds)


def seal_ssh_secret(box: SecretBox, password: str | None, private_key: str | None) -> str:
    return box.encrypt(json.dumps({"password": password, "private_key": private_key}))


def seal_jump_secret(box: SecretBox, jump: dict) -> str:
    return box.encrypt(json.dumps(jump))


def jump_target(server: Server, box: SecretBox) -> SshTarget | None:
    """The server's SSH jump host, or None when the server is reached directly."""
    if not server.ssh_jump_enc:
        return None
    jump = json.loads(box.decrypt(server.ssh_jump_enc))
    return SshTarget(host=jump.get("host", ""), port=jump.get("port") or 22, user=jump.get("user", "root"),
                     password=jump.get("password"), private_key=jump.get("private_key"),
                     host_key=jump.get("host_key"))


def ssh_target(server: Server, box: SecretBox) -> SshTarget:
    secret = json.loads(box.decrypt(server.ssh_secret_enc))
    return SshTarget(host=server.host, port=server.ssh_port, user=server.ssh_user, password=secret.get("password"),
                     private_key=secret.get("private_key"), host_key=server.host_key, jump=jump_target(server, box))


def make_remote_factory(box: SecretBox) -> RemoteFactory:
    def factory(server: Server) -> AbstractAsyncContextManager[Remote]:
        return open_remote(ssh_target(server, box))

    return factory


async def discover_containers(db: AsyncSession, server: Server, remote: Remote, clock: Clock) -> list[str]:
    """Records the supported Amnezia containers running on the server together with their parameters."""
    running = set(await remote.list_containers())
    found = sorted(running & supported_containers())
    await db.execute(delete(ServerContainer).where(ServerContainer.server_id == server.id,
                                                   ServerContainer.container.not_in(found)))
    existing = {sc.container: sc for sc in (await db.execute(
        select(ServerContainer).where(ServerContainer.server_id == server.id))).scalars()}
    for container in found:
        try:
            params = await get_driver(container).read_params(remote)
        except (RemoteError, ValueError, KeyError):
            # An unreadable container keeps its previous parameters; it is still recorded so that
            # reconcile tries it and reports the error on the server.
            if container not in existing:
                db.add(ServerContainer(server_id=server.id, container=container, params_json={},
                                       refreshed_at=clock.now()))
            continue
        row = existing.get(container)
        if row is None:
            db.add(ServerContainer(server_id=server.id, container=container, params_json=params,
                                   refreshed_at=clock.now()))
        else:
            row.params_json = params
            row.refreshed_at = clock.now()
    return found
