"""server_lock: acquisition timeout, cancellation safety and never leaking an advisory lock (M3).

The fake-connection tests assert the discard path deterministically; the real-PostgreSQL tests prove the
lock is actually released after a timeout, a cancellation, or a synchronous invalidate, so the pool never
reuses a connection that still holds it.
"""

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.db.models import Server
from app.jobs.locks import SERVER_LOCK_CLASS, ServerBusy, server_lock


class FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar(self):
        return self._value


class FakeSyncConn:
    """The synchronous escape hatch server_lock uses to discard a connection without awaiting."""

    def __init__(self, owner):
        self._owner = owner

    def invalidate(self):
        self._owner.invalidated = True  # force-close happens first, exactly like asyncpg terminate
        if self._owner.invalidate_raises is not None:
            raise self._owner.invalidate_raises


class FakeConn:
    def __init__(self, *, acquire_hangs=False, unlock_raises=False, unlock_hangs=False, try_lock=True,
                 commit_raises=False, invalidate_raises=None):
        self.acquire_hangs = acquire_hangs
        self.unlock_raises = unlock_raises
        self.unlock_hangs = unlock_hangs
        self.try_lock = try_lock
        self.commit_raises = commit_raises
        self.invalidate_raises = invalidate_raises
        self.invalidated = False
        self.unlock_attempts = 0
        self.commits = 0
        self.acquire_started = asyncio.Event()
        self.unlock_started = asyncio.Event()
        self.sync_connection = FakeSyncConn(self)

    async def execute(self, stmt):
        sql = str(stmt)
        if "pg_advisory_unlock" in sql:
            self.unlock_attempts += 1
            self.unlock_started.set()
            if self.unlock_hangs:
                await asyncio.sleep(3600)
            if self.unlock_raises:
                raise RuntimeError("unlock failed")
            return FakeResult(True)
        if "pg_try_advisory_lock" in sql:
            return FakeResult(self.try_lock)
        self.acquire_started.set()
        if self.acquire_hangs:
            await asyncio.sleep(3600)
        return FakeResult(True)

    async def commit(self):
        self.commits += 1
        if self.commit_raises and self.commits == 1:
            raise RuntimeError("commit failed")

    async def invalidate(self):  # the async path must NOT be used by the discard branch
        raise AssertionError("server_lock must discard via the synchronous sync_connection.invalidate()")


class FakeConnect:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *exc):
        return False


def stub_sessionmaker(conn):
    return SimpleNamespace(kw={"bind": SimpleNamespace(connect=lambda: FakeConnect(conn))})


async def test_unlock_failure_invalidates_the_connection():
    conn = FakeConn(unlock_raises=True)
    async with server_lock(stub_sessionmaker(conn), 1):
        pass
    assert conn.unlock_attempts == 1 and conn.invalidated  # could not confirm release -> discard, never pool it


async def test_acquire_timeout_raises_server_busy_and_discards():
    conn = FakeConn(acquire_hangs=True, unlock_raises=True)
    with pytest.raises(ServerBusy):
        async with server_lock(stub_sessionmaker(conn), 1, acquire_timeout=0.1):
            pass
    assert conn.invalidated  # uncertain acquisition -> release attempted -> failed -> invalidated


async def test_cancellation_during_acquisition_invalidates():
    conn = FakeConn(acquire_hangs=True, unlock_raises=True)

    async def acquire():
        async with server_lock(stub_sessionmaker(conn), 1):
            pass

    task = asyncio.create_task(acquire())
    await asyncio.wait_for(conn.acquire_started.wait(), 1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert conn.invalidated


async def test_cancellation_during_unlock_invalidates_and_leaves_no_task():
    conn = FakeConn(unlock_hangs=True)
    holding = asyncio.Event()
    before = asyncio.all_tasks()

    async def hold():
        async with server_lock(stub_sessionmaker(conn), 1):
            holding.set()
            await asyncio.sleep(3600)

    task = asyncio.create_task(hold())
    await holding.wait()
    task.cancel()  # delivered in the body; the finally then starts the (hanging) unlock
    await asyncio.wait_for(conn.unlock_started.wait(), 1.0)
    task.cancel()  # delivered while the unlock is in flight
    with pytest.raises(asyncio.CancelledError):
        await task
    assert conn.invalidated
    assert not (asyncio.all_tasks() - before)  # wait_for reaped the unlock; no detached task survives


async def test_try_lock_false_raises_server_busy_without_unlock():
    conn = FakeConn(try_lock=False)
    with pytest.raises(ServerBusy):
        async with server_lock(stub_sessionmaker(conn), 1, wait=False):
            pass
    assert conn.unlock_attempts == 0 and not conn.invalidated  # never held it, so nothing to release


async def test_commit_failure_after_try_lock_still_attempts_unlock():
    conn = FakeConn(try_lock=True, commit_raises=True)
    with pytest.raises(RuntimeError):
        async with server_lock(stub_sessionmaker(conn), 1, wait=False):
            pass
    assert conn.unlock_attempts == 1  # the lock was taken, so a failed commit must still release it


@pytest.mark.parametrize("exc", [RuntimeError("discard failed"), asyncio.CancelledError()])
async def test_invalidate_raising_still_force_closes_first(exc):
    conn = FakeConn(unlock_raises=True, invalidate_raises=exc)
    with pytest.raises(type(exc)):
        async with server_lock(stub_sessionmaker(conn), 1):
            pass
    assert conn.invalidated  # the physical connection was discarded before the exception escaped


# --- real PostgreSQL: the lock is genuinely released -------------------------


async def _server(db) -> int:
    server = Server(name="s", host="h", ssh_port=22, ssh_user="r", ssh_secret_enc="x")
    db.add(server)
    await db.commit()
    return server.id


async def test_acquire_timeout_raises_server_busy_on_real_pg(sessionmaker, db):
    sid = await _server(db)
    async with server_lock(sessionmaker, sid):  # holds the lock on one connection
        with pytest.raises(ServerBusy):
            async with server_lock(sessionmaker, sid, acquire_timeout=0.3):  # blocks on another, then times out
                pass
    async with server_lock(sessionmaker, sid, acquire_timeout=2.0):  # outer released cleanly
        pass


async def test_cancellation_releases_the_lock_on_real_pg(sessionmaker, db):
    sid = await _server(db)
    holding = asyncio.Event()

    async def hold():
        async with server_lock(sessionmaker, sid):
            holding.set()
            await asyncio.sleep(3600)

    task = asyncio.create_task(hold())
    await holding.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with server_lock(sessionmaker, sid, acquire_timeout=2.0):  # must not be blocked by a leaked lock
        pass


async def test_sync_invalidate_discards_a_held_lock_on_real_pg(sessionmaker, db):
    sid = await _server(db)
    engine = sessionmaker.kw["bind"]
    async with engine.connect() as conn:
        await conn.execute(select(func.pg_advisory_lock(SERVER_LOCK_CLASS, sid)))
        await conn.commit()
        conn.sync_connection.invalidate()  # the exact discard path server_lock's finally uses
    # the physical connection was force-closed, so PostgreSQL dropped the session advisory lock
    async with server_lock(sessionmaker, sid, acquire_timeout=2.0):
        pass
