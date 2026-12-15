import hmac
import json
import logging
from contextlib import AsyncExitStack
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.audit import audit
from app.api.deps import AdminDep, ClockDep, Db, SecretBoxDep, check_rate
from app.db.models import Config, Server, ServerContainer
from app.domain.load import recommendations
from app.domain.metrics import IFACE_RE
from app.drivers.base import get_driver, installable_containers, supported_containers
from app.drivers.xray import XrayRenderOptions
from app.errors import ApiError
from app.jobs.locks import ServerBusy, server_lock
from app.jobs.queue import enqueue
from app.security.secretbox import SecretBox
from app.services import load_summary
from app.services.servers import (
    clean_host,
    clean_user,
    connection_revision,
    has_control_chars,
    jump_target,
    normalize_host,
    resolve_jump_patch,
    seal_jump_secret,
    seal_ssh_secret,
)
from app.services.sync import enqueue_server_sync
from app.ssh.conn import HostKeyMismatch, RemoteError, SshTarget, host_key_fingerprint, validate_private_key

router = APIRouter(prefix="/api/admin/servers", tags=["admin"])

log = logging.getLogger("panel.admin_servers")

# Bounds only the wait for the server lock, never the work done while holding it (M3).
LOCK_ACQUIRE_TIMEOUT_S = 15.0


def _clean_name_value(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("name must not be empty")
    if len(v) > 128:
        raise ValueError("name must be at most 128 characters")
    if has_control_chars(v):
        raise ValueError("name must not contain control characters")
    return v


def _validate_key(key: str | None) -> None:
    if not key:
        return
    try:
        validate_private_key(key)
    except ValueError:
        raise ApiError(422, "invalid_ssh_key", "invalid or passphrase-protected SSH private key") from None


class JumpIn(BaseModel):
    """An SSH jump host the panel connects to the server through (the server may only accept SSH from it)."""
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=22, ge=1, le=65535)
    user: str = Field(min_length=1, max_length=64)
    password: str | None = None
    private_key: str | None = None

    @field_validator("host")
    @classmethod
    def _clean_host(cls, v: str) -> str:
        return clean_host(v)

    @field_validator("user")
    @classmethod
    def _clean_user(cls, v: str) -> str:
        return clean_user(v)

    @model_validator(mode="after")
    def _credential_required(self) -> "JumpIn":
        if not self.password and not self.private_key:
            raise ValueError("give a jump password or a private key")
        return self


class JumpPatch(BaseModel):
    """A partial jump edit: an absent field keeps the stored value, an explicit null is rejected."""
    host: str | None = Field(default=None, min_length=1, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    user: str | None = Field(default=None, min_length=1, max_length=64)
    password: str | None = None
    private_key: str | None = None

    @field_validator("host")
    @classmethod
    def _clean_host(cls, v: str | None) -> str | None:
        return None if v is None else clean_host(v)

    @field_validator("user")
    @classmethod
    def _clean_user(cls, v: str | None) -> str | None:
        return None if v is None else clean_user(v)


class ServerIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    host: str = Field(min_length=1, max_length=255)
    ssh_port: int = Field(default=22, ge=1, le=65535)
    ssh_user: str = Field(min_length=1, max_length=64)
    ssh_password: str | None = None
    ssh_private_key: str | None = None
    enabled_for_users: bool = True
    # Address clients connect to when it differs from the SSH host (a relay in front of this server).
    client_host: str | None = Field(default=None, max_length=255)
    ssh_jump: JumpIn | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        return _clean_name_value(v)

    @field_validator("host")
    @classmethod
    def _clean_host(cls, v: str) -> str:
        return clean_host(v)

    @field_validator("ssh_user")
    @classmethod
    def _clean_user(cls, v: str) -> str:
        return clean_user(v)

    @field_validator("client_host")
    @classmethod
    def _clean_client_host(cls, v: str | None) -> str | None:
        return clean_host(v, allow_empty=True) if v is not None else None


class ServerPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    host: str | None = Field(default=None, min_length=1, max_length=255)
    enabled_for_users: bool | None = None
    ssh_port: int | None = Field(default=None, ge=1, le=65535)
    ssh_user: str | None = Field(default=None, min_length=1, max_length=64)
    ssh_password: str | None = None
    ssh_private_key: str | None = None
    # Load capacities: an explicit null clears the value, an absent field leaves it.
    bandwidth_mbps: int | None = Field(default=None, ge=1, le=1_000_000)
    expected_clients: int | None = Field(default=None, ge=1, le=100_000)
    metrics_iface: str | None = Field(default=None, pattern=IFACE_RE.pattern)
    client_host: str | None = Field(default=None, max_length=255)  # an explicit null falls back to host
    ssh_jump: JumpPatch | None = None  # an explicit null removes the jump host
    # Optimistic concurrency: required for any connection change, must match the revision the admin last saw.
    expected_revision: str | None = Field(default=None, max_length=64)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str | None) -> str | None:
        return None if v is None else _clean_name_value(v)

    @field_validator("host")
    @classmethod
    def _clean_host(cls, v: str | None) -> str | None:
        return None if v is None else clean_host(v)

    @field_validator("ssh_user")
    @classmethod
    def _clean_user(cls, v: str | None) -> str | None:
        return None if v is None else clean_user(v)

    @field_validator("client_host")
    @classmethod
    def _clean_client_host(cls, v: str | None) -> str | None:
        return clean_host(v, allow_empty=True) if v is not None else None


class HostKeyAcceptIn(BaseModel):
    """What the admin saw when they decided to trust the key. Every field is required: acceptance is bound to
    the exact endpoint, fingerprint and connection revision the admin reviewed, so a concurrent edit or a key
    that moved again is rejected rather than silently trusted."""
    target: Literal["server", "jump"]
    expected_host: str = Field(min_length=1, max_length=255)
    expected_port: int = Field(ge=1, le=65535)
    expected_fingerprint: str = Field(min_length=1, max_length=128)
    expected_revision: str = Field(min_length=1, max_length=64)


class HostKeyInspectIn(BaseModel):
    target: Literal["server", "jump"] = "server"


# Module-level singleton so an empty POST body defaults to target="server" without a call in the default (B008).
_HOST_KEY_INSPECT_DEFAULT = HostKeyInspectIn()


class ContainerIn(BaseModel):
    container: str
    port: str | None = Field(default=None, pattern=r"^\d{1,5}$")
    force: bool = False  # reinstall over an existing container: new server keys, all its configs stop working

    @field_validator("port")
    @classmethod
    def _port_in_range(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not 1 <= int(v) <= 65535:
            raise ValueError("port must be between 1 and 65535")
        return str(int(v))  # canonical form: "0443" and "443" are one port and one dedupe key


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _jump_public(box: SecretBox, server: Server) -> dict | None:
    """The jump host as shown to the admin: never its credentials."""
    if not server.ssh_jump_enc:
        return None
    jump = json.loads(box.decrypt(server.ssh_jump_enc))
    return {"host": jump.get("host"), "port": jump.get("port") or 22, "user": jump.get("user")}


async def server_out(db: AsyncSession, server: Server, box: SecretBox, level: tuple | None = None) -> dict:
    containers = (await db.execute(
        select(ServerContainer).where(ServerContainer.server_id == server.id).order_by(ServerContainer.container)
    )).scalars().all()
    configs = (await db.execute(
        select(func.count()).select_from(Config).where(Config.server_id == server.id, Config.deleted_at.is_(None))
    )).scalar_one()
    return {
        "id": server.id, "name": server.name, "host": server.host, "ssh_port": server.ssh_port,
        "ssh_user": server.ssh_user, "enabled_for_users": server.enabled_for_users, "host_key": server.host_key,
        "client_host": server.client_host, "ssh_jump": _jump_public(box, server),
        "imported_at": _iso(server.imported_at), "last_ok_at": _iso(server.last_ok_at),
        "last_error": server.last_error, "created_at": _iso(server.created_at), "configs_count": configs,
        "containers": [{"container": c.container, "title": get_driver(c.container).title,
                        "port": c.params_json.get("port")} for c in containers],
        "load": level[0] if level else "unknown", "load_pct": level[1] if level else None,
        "bandwidth_mbps": server.bandwidth_mbps, "expected_clients": server.expected_clients,
        "metrics_iface": server.metrics_iface, "connection_revision": connection_revision(server),
    }


async def _level(db: AsyncSession, server: Server, now: datetime) -> tuple:
    return (await load_summary.levels(db, [server], now))[server.id]


async def _get(db: AsyncSession, server_id: int) -> Server:
    server = await db.get(Server, server_id)
    if server is None:
        raise ApiError(404, "not_found", "server not found")
    return server


async def _fetch_host_key(request: Request, host: str, port: int, jump: SshTarget | None = None) -> str:
    try:
        return await request.app.state.fetch_host_key(host, port, jump=jump)
    except HostKeyMismatch as e:  # a RemoteError, but a changed pin is a decision for the admin, not a 502
        # The raw exception can carry an SSH banner or key material; log it, never return it to the client.
        log.warning("host key mismatch reading %s:%s: %s", host, port, e)
        raise ApiError(409, "jump_host_key_mismatch", "jump host key does not match the pinned key") from e
    except RemoteError as e:
        log.warning("could not reach SSH endpoint %s:%s: %s", host, port, e)
        raise ApiError(502, "server_unreachable", "could not reach the SSH endpoint") from e


def _jump_sealed(box: SecretBox, jump: JumpIn, host_key: str | None) -> str:
    return seal_jump_secret(box, {"host": jump.host, "port": jump.port, "user": jump.user,
                                  "password": jump.password or None, "private_key": jump.private_key or None,
                                  "host_key": host_key})


def _jump_target_of(jump: JumpIn, host_key: str | None) -> SshTarget:
    return SshTarget(host=jump.host, port=jump.port, user=jump.user, password=jump.password or None,
                     private_key=jump.private_key or None, host_key=host_key)


def _accepted(body: dict) -> JSONResponse:
    return JSONResponse(status_code=202, content=body)


@router.post("", status_code=202)
async def add_server(body: ServerIn, request: Request, admin: AdminDep, db: Db, box: SecretBoxDep):
    if not body.ssh_password and not body.ssh_private_key:
        raise ApiError(422, "ssh_credentials_required", "give an SSH password or a private key")
    _validate_key(body.ssh_private_key)
    if body.ssh_jump:
        _validate_key(body.ssh_jump.private_key)
    jump_host_key: str | None = None
    jump: SshTarget | None = None
    if body.ssh_jump:
        jump_host_key = await _fetch_host_key(request, body.ssh_jump.host, body.ssh_jump.port)
        jump = _jump_target_of(body.ssh_jump, jump_host_key)
    host_key = await _fetch_host_key(request, body.host, body.ssh_port, jump=jump)
    server = Server(name=body.name, host=body.host, ssh_port=body.ssh_port, ssh_user=body.ssh_user,
                    ssh_secret_enc=seal_ssh_secret(box, body.ssh_password or None, body.ssh_private_key or None),
                    host_key=host_key, client_host=body.client_host,
                    ssh_jump_enc=_jump_sealed(box, body.ssh_jump, jump_host_key) if body.ssh_jump else None,
                    enabled_for_users=body.enabled_for_users)
    db.add(server)
    await db.flush()
    job = await enqueue_server_sync(db, server.id, "server_import")
    audit(db, admin.actor, "server_add", f"server:{server.id}", host=body.host,
          **({"client_host": body.client_host} if body.client_host else {}),
          **({"ssh_jump": {"host": body.ssh_jump.host, "port": body.ssh_jump.port, "user": body.ssh_jump.user}}
             if body.ssh_jump else {}))
    await db.commit()
    request.app.state.sampler.kick(server.id)  # hardware facts and a first sample without waiting a minute
    return _accepted({"server": await server_out(db, server, box), "job_id": job.id})


@router.get("/installable")
async def installable(_: AdminDep) -> list[dict]:
    """Protocols the panel can install on a server."""
    return [{"container": c, "title": get_driver(c).title} for c in sorted(installable_containers())]


@router.get("")
async def list_servers(_: AdminDep, db: Db, box: SecretBoxDep, clock: ClockDep) -> list[dict]:
    servers = (await db.execute(select(Server).order_by(Server.id))).scalars().all()
    levels = await load_summary.levels(db, list(servers), clock.now())  # one query for all servers
    return [await server_out(db, s, box, levels[s.id]) for s in servers]


@router.get("/{server_id}")
async def get_server(server_id: int, _: AdminDep, db: Db, box: SecretBoxDep, clock: ClockDep) -> dict:
    server = await _get(db, server_id)
    return await server_out(db, server, box, await _level(db, server, clock.now()))


@router.get("/{server_id}/load")
async def server_load(server_id: int, _: AdminDep, db: Db, clock: ClockDep,
                      range: Literal["24h", "7d"] = "24h") -> dict:
    server = await _get(db, server_id)
    now = clock.now()
    window = (await load_summary.windows(db, [server.id], now))[server.id]
    history = await load_summary.history(db, server, now)
    capacity = load_summary.capacity_of(server)
    level, pct, _eligible = await _level(db, server, now)
    containers = (await db.execute(select(ServerContainer.container).where(
        ServerContainer.server_id == server.id, ServerContainer.container.in_(supported_containers())))).scalars()
    untracked = sorted(get_driver(c).title for c in containers if not get_driver(c).traffic_counters)
    specs = server.specs_json or {}
    return {
        "specs": specs, "specs_at": _iso(server.specs_at),
        "current": await load_summary.last_sample(db, server.id, now),
        "window": {name: {"avg": m.avg, "points": m.points, "last_at": _iso(m.last_at)}
                   for name, m in (("cpu", window.cpu), ("mem", window.mem), ("net", window.net_mbps),
                                   ("clients", window.clients))},
        "level": level, "utilisation": pct,
        "capacity": {"bandwidth_mbps": server.bandwidth_mbps, "expected_clients": server.expected_clients,
                     "metrics_iface": server.metrics_iface},
        "hints": {"link_mbps": specs.get("link_mbps"), "peak_mbps_7d": history.peak_net_mbps_7d},
        "series": await load_summary.series(db, server.id, now, range),
        "peaks": await load_summary.peaks(db, server.id, now, range),
        "recommendations": [{"code": r.code, "severity": r.severity, "params": r.params}
                            for r in recommendations(window, history, capacity, untracked, server.metrics_error,
                                                     now)],
        "untracked_protocols": untracked,
        "metrics_error": server.metrics_error, "metrics_error_at": _iso(server.metrics_error_at),
    }


@router.patch("/{server_id}")
async def patch_server(server_id: int, body: ServerPatch, request: Request, admin: AdminDep, db: Db,
                       box: SecretBoxDep, clock: ClockDep) -> dict:
    _validate_key(body.ssh_private_key)
    changes = body.model_dump(exclude_unset=True)
    new_server_creds = bool(body.ssh_password or body.ssh_private_key)
    connection_changed = (any(changes.get(k) is not None for k in ("host", "ssh_port", "ssh_user"))
                          or new_server_creds or "ssh_jump" in changes)
    if connection_changed and body.expected_revision is None:
        raise ApiError(422, "revision_required", "expected_revision is required for connection changes")
    sync_job = None
    try:
        async with AsyncExitStack() as stack:
            if connection_changed:
                await stack.enter_async_context(
                    server_lock(request.app.state.sessionmaker, server_id, acquire_timeout=LOCK_ACQUIRE_TIMEOUT_S))
                # Read the row again under the lock: a sync may have changed it while we waited.
                server = await db.get(Server, server_id, populate_existing=True)
                if server is None:
                    raise ApiError(404, "not_found", "server not found")
                if not hmac.compare_digest(body.expected_revision, connection_revision(server)):
                    raise ApiError(409, "server_modified",
                                   "server connection settings changed; reload and try again")
            else:
                server = await _get(db, server_id)

            # Every remote fact is resolved before the ORM object is touched, so a failed fetch or a rejected
            # jump edit leaves the stored server exactly as it was.
            jump_data: dict | None = None
            jump_creds_changed = False
            if "ssh_jump" in changes and body.ssh_jump is not None:
                existing = json.loads(box.decrypt(server.ssh_jump_enc)) if server.ssh_jump_enc else None
                jump_data, jump_creds_changed = await resolve_jump_patch(
                    existing, body.ssh_jump.model_dump(exclude_unset=True),
                    lambda h, p: _fetch_host_key(request, h, p))

            for field in ("name", "host", "enabled_for_users", "ssh_port", "ssh_user"):
                if changes.get(field) is not None:
                    setattr(server, field, changes[field])
            for field in ("bandwidth_mbps", "expected_clients", "metrics_iface", "client_host"):
                if field in changes:  # an explicit null clears
                    setattr(server, field, changes[field])
            if new_server_creds:
                server.ssh_secret_enc = seal_ssh_secret(box, body.ssh_password or None, body.ssh_private_key or None)
            if "ssh_jump" in changes:
                server.ssh_jump_enc = seal_jump_secret(box, jump_data) if jump_data is not None else None
            # The pinned host key is never touched by a PATCH: a missing or changed pin goes through
            # explicit host-key/inspect + accept, so an unpinned legacy server is not silently re-pinned.

            fields = [k for k in changes
                      if k not in ("ssh_password", "ssh_private_key", "ssh_jump", "expected_revision")]
            if new_server_creds:
                fields.append("ssh_credentials")
            if "ssh_jump" in changes and jump_creds_changed:
                fields.append("ssh_jump_credentials")
            details: dict[str, Any] = {"fields": sorted(fields)}
            if "ssh_jump" in changes:
                details["ssh_jump"] = ({"host": jump_data["host"], "port": jump_data["port"],
                                        "user": jump_data["user"]} if jump_data is not None else None)
            audit(db, admin.actor, "server_update", f"server:{server.id}", **details)
            if connection_changed:
                sync_job = await enqueue_server_sync(db, server.id)
            await db.commit()  # still under the lock, so no sync sees a half-applied edit
    except ServerBusy as e:  # only the lock wait timed out; no committed transaction is ever reported as busy
        raise ApiError(409, "server_busy", "server is busy, try again") from e
    if connection_changed:
        request.app.state.sampler.kick(server.id)
    out = await server_out(db, server, box, await _level(db, server, clock.now()))
    if sync_job is not None:
        out["sync_job_id"] = sync_job.id
    return out


@router.delete("/{server_id}", status_code=204)
async def delete_server(server_id: int, admin: AdminDep, db: Db) -> Response:
    server = await _get(db, server_id)
    await db.delete(server)
    audit(db, admin.actor, "server_delete", f"server:{server_id}", host=server.host)
    await db.commit()
    return Response(status_code=204)


@router.post("/{server_id}/sync", status_code=202)
async def sync_server(server_id: int, admin: AdminDep, db: Db):
    await _get(db, server_id)
    job = await enqueue_server_sync(db, server_id)
    await db.commit()
    return _accepted({"job_id": job.id})


@router.post("/{server_id}/host-key/inspect")
async def inspect_host_key(server_id: int, request: Request, admin: AdminDep, db: Db, box: SecretBoxDep,
                           body: HostKeyInspectIn = _HOST_KEY_INSPECT_DEFAULT) -> dict:
    """Read-only: shows the pinned key next to the one the endpoint answers with right now. Nothing is
    re-pinned here, and no credential is sent to the jump — only its host key is read. POST (not GET) so the
    outbound SSH read is rate-limited per admin and concurrency-bounded, and cannot be triggered by a CSRF
    GET or a prefetch."""
    check_rate(request, "host_key_inspect", admin.actor)
    server = await _get(db, server_id)
    if body.target == "jump":
        if not server.ssh_jump_enc:
            raise ApiError(422, "no_ssh_jump", "the server has no SSH jump host")
        jump = json.loads(box.decrypt(server.ssh_jump_enc))
        host, port, current = jump.get("host") or "", jump.get("port") or 22, jump.get("host_key")
        async with request.app.state.host_key_inspect_slots:
            observed = await _fetch_host_key(request, host, port)
    else:
        host, port, current = server.host, server.ssh_port, server.host_key
        async with request.app.state.host_key_inspect_slots:
            observed = await _fetch_host_key(request, host, port, jump=jump_target(server, box))
    return {"target": body.target, "host": host, "port": port, "current_host_key": current,
            "current_fingerprint": host_key_fingerprint(current), "observed_host_key": observed,
            "observed_fingerprint": host_key_fingerprint(observed), "changed": observed != current,
            "connection_revision": connection_revision(server)}


@router.post("/{server_id}/host-key/accept", status_code=202)
async def accept_host_key(server_id: int, body: HostKeyAcceptIn, request: Request, admin: AdminDep, db: Db,
                          box: SecretBoxDep):
    try:
        async with server_lock(request.app.state.sessionmaker, server_id, acquire_timeout=LOCK_ACQUIRE_TIMEOUT_S):
            server = await db.get(Server, server_id, populate_existing=True)
            if server is None:
                raise ApiError(404, "not_found", "server not found")
            if not hmac.compare_digest(body.expected_revision, connection_revision(server)):
                raise ApiError(409, "server_modified", "server connection settings changed; reload and try again")
            if body.target == "jump":
                if not server.ssh_jump_enc:
                    raise ApiError(422, "no_ssh_jump", "the server has no SSH jump host")
                jump_data = json.loads(box.decrypt(server.ssh_jump_enc))
                host, port = jump_data.get("host") or "", jump_data.get("port") or 22
                jump = None  # the jump is reached directly, so its own pin is not consulted
            else:
                host, port = server.host, server.ssh_port
                jump_data = None
                jump = jump_target(server, box)  # the existing tunnel: accepting must not re-pin the jump
            if normalize_host(body.expected_host) != normalize_host(host):
                raise ApiError(409, "conflict", "the endpoint changed since the key was shown, reload it")
            if body.expected_port != port:
                raise ApiError(409, "conflict", "the endpoint changed since the key was shown, reload it")
            observed = await _fetch_host_key(request, host, port, jump=jump)
            fingerprint = host_key_fingerprint(observed)
            if body.expected_fingerprint != fingerprint:
                raise ApiError(409, "host_key_changed_again", "the host key changed again, reload it")
            if jump_data is not None:
                jump_data["host_key"] = observed  # only the pin changes; the jump credentials stay sealed
                server.ssh_jump_enc = seal_jump_secret(box, jump_data)
            else:
                server.host_key = observed
            server.last_error = None
            job = await enqueue_server_sync(db, server_id)
            audit(db, admin.actor, "server_host_key_accept", f"server:{server_id}", target=body.target, host=host,
                  port=port, host_key=observed, fingerprint=fingerprint)
            await db.commit()
            revision = connection_revision(server)  # after the pin write, so the client chains the next edit
    except ServerBusy as e:
        raise ApiError(409, "server_busy", "server is busy, try again") from e
    return _accepted({"target": body.target, "host_key": observed, "fingerprint": fingerprint, "job_id": job.id,
                      "connection_revision": revision})


async def _render_options_container(db: AsyncSession, server_id: int, container: str):
    await _get(db, server_id)
    if container not in supported_containers():
        raise ApiError(422, "unsupported_container", f"supported: {', '.join(sorted(supported_containers()))}")
    driver = get_driver(container)
    if getattr(driver, "render_options_model", None) is None:
        raise ApiError(422, "unsupported_container", "this protocol has no render options")
    sc = await db.get(ServerContainer, (server_id, container))
    if sc is None:
        raise ApiError(404, "not_found", "the protocol is not installed on the server")
    return driver, sc


@router.get("/{server_id}/containers/{container}/render-options")
async def get_render_options(server_id: int, container: str, _: AdminDep, db: Db) -> dict:
    driver, sc = await _render_options_container(db, server_id, container)
    options = sc.render_options_json or {}
    return {"container": container, "options": options, "effective": driver.effective_render_options(options)}


@router.patch("/{server_id}/containers/{container}/render-options")
async def patch_render_options(server_id: int, container: str, body: XrayRenderOptions, admin: AdminDep,
                               db: Db) -> dict:
    """Merges overrides into the container's render options; an explicit null resets the key to its default.
    The options apply to configs rendered afterwards (download or re-download), not to the server itself."""
    driver, sc = await _render_options_container(db, server_id, container)
    options = dict(sc.render_options_json or {})
    for key, value in body.model_dump(exclude_unset=True).items():
        if value is None:
            options.pop(key, None)
        elif key == "fragment":
            fragment = dict(options.get("fragment", {}))
            for sub, sub_value in value.items():
                if sub_value is None:
                    fragment.pop(sub, None)
                else:
                    fragment[sub] = sub_value
            if fragment:
                options["fragment"] = fragment
            else:
                options.pop("fragment", None)
        else:
            options[key] = value
    sc.render_options_json = options
    audit(db, admin.actor, "render_options_update", f"server:{server_id}", container=container, options=options)
    await db.commit()
    return {"container": container, "options": options, "effective": driver.effective_render_options(options)}


@router.post("/{server_id}/containers", status_code=202)
async def install(server_id: int, body: ContainerIn, admin: AdminDep, db: Db):
    await _get(db, server_id)
    if body.container not in installable_containers():
        raise ApiError(422, "unsupported_container", f"supported: {', '.join(sorted(installable_containers()))}")
    if not body.force and await db.get(ServerContainer, (server_id, body.container)) is not None:
        raise ApiError(409, "already_installed", "the protocol is already installed; reinstalling breaks its configs")
    payload = {"container": body.container, "port": body.port} if body.port else {"container": body.container}
    # The port is part of the payload, so installs with different ports must not dedupe into each other.
    job = await enqueue(db, "install_container", payload, server_id=server_id,
                        dedupe_key=f"install:{server_id}:{body.container}:{body.port}")
    audit(db, admin.actor, "container_install", f"server:{server_id}", container=body.container, force=body.force)
    await db.commit()
    return _accepted({"job_id": job.id})
