import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

SERVER_LOCK_CLASS = 1


class ServerBusy(Exception):
    """Another job or request is working on this server right now."""


async def _release(conn, server_id: int) -> None:
    await conn.execute(select(func.pg_advisory_unlock(SERVER_LOCK_CLASS, server_id)))
    await conn.commit()


@asynccontextmanager
async def server_lock(sessionmaker: async_sessionmaker[AsyncSession], server_id: int,
                      wait: bool = True, acquire_timeout: float | None = None) -> AsyncIterator[None]:
    """Serializes all SSH work on one server across the worker and API requests.

    A session-level advisory lock is held on a dedicated connection so that the caller's own
    transactions can commit freely while the lock stays taken. `acquire_timeout` bounds only the
    wait for the lock, never the work done while holding it.
    """
    engine = sessionmaker.kw["bind"]
    async with engine.connect() as conn:
        locked = False
        uncertain = False
        try:
            if wait:
                # The lock may be taken server-side just as a cancellation lands, so until the
                # acquisition is committed we cannot be sure we do not hold it.
                uncertain = True
                try:
                    if acquire_timeout is not None:
                        async with asyncio.timeout(acquire_timeout):
                            await conn.execute(select(func.pg_advisory_lock(SERVER_LOCK_CLASS, server_id)))
                            await conn.commit()
                    else:
                        await conn.execute(select(func.pg_advisory_lock(SERVER_LOCK_CLASS, server_id)))
                        await conn.commit()
                except TimeoutError:
                    raise ServerBusy(server_id) from None
                locked, uncertain = True, False
            else:
                uncertain = True
                got = (await conn.execute(select(func.pg_try_advisory_lock(SERVER_LOCK_CLASS, server_id)))).scalar()
                locked, uncertain = bool(got), False
                if not locked:
                    raise ServerBusy(server_id)
                await conn.commit()
            yield
        finally:
            if locked or uncertain:
                # No shield: wait_for cancels and reaps the unlock on timeout/cancellation, so no
                # detached task can later commit on a connection we are about to discard.
                try:
                    await asyncio.wait_for(_release(conn, server_id), 5.0)
                except BaseException as e:  # any failure (incl. cancellation) must discard the connection
                    # Synchronous escape hatch: invalidate() on the sync connection runs outside a
                    # greenlet, so asyncpg terminate() force-closes the physical connection without
                    # awaiting. Cancellation cannot interrupt it, PostgreSQL drops the session advisory
                    # lock, and the pool never hands out a connection still holding it.
                    conn.sync_connection.invalidate()
                    if isinstance(e, asyncio.CancelledError):
                        raise
