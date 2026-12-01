"""Target module ``db`` (build order 1). Source module: ``services-db``.

Depends on: ``config``.

Responsibilities (from the approved system design):

* Process-wide singleton async PostgreSQL pool for
  ``settings.TASKS_DATABASE_URL`` with max 10 connections, created lazily on
  first use (mirrors ``getTasksDB()``); asyncpg keeps the native ``$1..$n``
  placeholders so every SQL string ports unchanged (ADR-013).
* TLS exactly as source: an SSL context with ``verify_mode=CERT_NONE`` and
  ``check_hostname=False`` only when ``NODE_ENV=production``, otherwise no
  TLS at all.
* Idle-client pool errors are logged (``Unexpected error on idle client``)
  and swallowed, never raised; the source's ``pool.on('error')`` has no 1:1
  asyncpg equivalent, so this is a logging wrapper (ADR-013).
* Read-only access to the ``btw`` schema: ``btw.users``,
  ``btw.custom_domains``, ``btw.notes``, ``btw.memories`` — every recorded
  scenario shows a byte-identical ``pg_dump`` before/after.

Implementation (feature ``db-pool``, port of ``source/publisher/services/db.js``):

* :class:`DB` is the port of the source ``DB`` class; the module-level ``db``
  singleton is the port of ``const dbInstance = new DB();
  module.exports = dbInstance;`` — every import of this module therefore
  shares the same object and the same cached ``tasks_pool``.
* ``DB.get_pool()`` mirrors ``getTasksDB()``: the pool is created on first
  call only and then cached on the instance. The source's check-and-assign is
  synchronous, so concurrent first callers cannot create two pools; the
  ``asyncio.Lock`` preserves exactly that guarantee in async Python (never a
  second pool, never 2x10 connections).
* Pool configuration mirrors ``new Pool({connectionString, max: 10, ssl})``:
  ``asyncpg.create_pool(dsn=settings.TASKS_DATABASE_URL, min_size=1,
  max_size=10, ssl=...)``. When ``TASKS_DATABASE_URL`` is unset the ``dsn``
  argument is ``None`` and asyncpg falls back to the ``PG*`` environment
  variables, exactly like node-postgres with an undefined
  ``connectionString``.
* TLS mirrors ``ssl: process.env.NODE_ENV === "production" ?
  {rejectUnauthorized: false} : false``: an ``ssl.SSLContext`` with
  ``verify_mode=CERT_NONE`` and ``check_hostname=False`` only when
  ``NODE_ENV == "production"`` (the unverified-TLS exposure is preserved
  deliberately — see ``risks.json``; a verified-TLS switch is a human
  decision), otherwise ``ssl=None`` (no ssl).
* The source registers ``pool.on("error", ...)`` so that a backend error or
  network partition on an *idle* client is logged via
  ``console.error("Unexpected error on idle client", err)`` and swallowed,
  never raised. asyncpg has no pool ``error`` event, so per ADR-013 the
  observable behaviour is reproduced by wrappers around pool acquisition
  (:meth:`DB.acquire_pool`) and around query execution (:meth:`DB.query`,
  :meth:`DB.fetch`, :meth:`DB.fetchrow`, :meth:`DB.fetchval`): any failure
  there is logged with the same message and never raised. Raw pool access
  through :meth:`DB.get_pool` keeps the source's per-query error propagation
  for the callers that catch it themselves (the internal-routes 200 envelope
  and the ADR-007 empty-body 500 path).
* The source's import-time ``dbInstance.init()`` is deliberately *not*
  executed at import here: per ADR-008 that eager warm-up moves to the server
  lifespan startup, so importing ``publisher.db`` never opens a connection by
  itself. ``asyncpg`` is therefore imported lazily inside the first
  ``get_pool()`` call, which also keeps the stdlib-only smoke check working
  on a clean checkout with no dependencies installed.
* ``init()`` and ``version()`` mirror the source stubs (``version()`` always
  returns ``"0.0.0"``, matching ``package.json``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import ssl
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only; asyncpg is imported lazily
    import asyncpg

__all__ = [
    "DB",
    "IDLE_CLIENT_ERROR_MESSAGE",
    "MAX_POOL_SIZE",
    "MIN_POOL_SIZE",
    "VERSION",
    "acquire_pool",
    "db",
    "fetch",
    "fetchrow",
    "fetchval",
    "get_pool",
    "init",
    "query",
    "version",
]

logger = logging.getLogger(__name__)

#: Source ``new Pool({max: 10})`` -> ``max_size=10``.
MAX_POOL_SIZE = 10

#: Approved mapping (ADR-013): ``create_pool(..., min_size=1, max_size=10)``.
MIN_POOL_SIZE = 1

#: Source ``console.error("Unexpected error on idle client", err)``.
IDLE_CLIENT_ERROR_MESSAGE = "Unexpected error on idle client"

#: Source ``version() { return "0.0.0"; }`` (matches package.json).
VERSION = "0.0.0"


def _settings_value(name: str) -> str | None:
    """Read one configuration value the way the source read ``process.env``.

    The ``config`` module (build order 0, feature ``config-settings``) owns
    the settings singleton, so ``settings.<NAME>`` wins when it is available;
    while ``config`` is still a scaffold stub the raw process environment is
    read instead — exactly the source's ``process.env.<NAME>`` behaviour.
    """
    try:
        from publisher import config
    except ImportError:  # pragma: no cover - config is a build-order dependency
        config = None  # type: ignore[assignment]
    settings = getattr(config, "settings", None) if config is not None else None
    value = getattr(settings, name, None) if settings is not None else None
    if value is None:
        value = os.environ.get(name)
    return value


def _tls_context(node_env: str | None) -> ssl.SSLContext | None:
    """Mirror ``ssl: NODE_ENV === 'production' ? {rejectUnauthorized: false} : false``.

    ``rejectUnauthorized: false`` maps to an SSL context that neither checks
    the hostname nor verifies the certificate chain (``CERT_NONE``). Any other
    ``NODE_ENV`` (including an unset one) gets no ssl at all.
    """
    if node_env == "production":
        context = ssl.create_default_context()
        # check_hostname must be cleared before verify_mode can be CERT_NONE
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    return None


def _log_idle_client_error(err: BaseException) -> None:
    """Port of ``console.error("Unexpected error on idle client", err)``."""
    logger.error("%s %s", IDLE_CLIENT_ERROR_MESSAGE, err)


class DB:
    """Port of the source ``DB`` class in ``services/db.js``.

    The single instance of this class (module-level :data:`db`) is the
    process-wide singleton; ``tasks_pool`` holds the one shared pool and is
    created lazily on the first :meth:`get_pool` call.
    """

    def __init__(self) -> None:
        # mirrors `this.tasks_pool` — None until the first get_pool() call
        self.tasks_pool: Any = None
        # the source's check-and-assign is synchronous (atomic), so concurrent
        # first callers cannot create two pools; the lock preserves that here
        self._pool_lock = asyncio.Lock()

    async def get_pool(self) -> Any:
        """Mirror of ``getTasksDB()``: lazily create and cache the one pool.

        Raw access: unlike the source's ``pool.on('error')`` handler (and the
        wrappers below) this can raise if pool creation itself fails, so
        callers that need per-query/per-acquisition errors (the
        internal-routes envelope, ADR-007) use this directly, exactly like
        the source's ``await db.getTasksDB()`` followed by ``pool.query(...)``.
        """
        if self.tasks_pool is None:
            async with self._pool_lock:
                if self.tasks_pool is None:
                    import asyncpg  # lazy: importing publisher.db needs no deps

                    self.tasks_pool = await asyncpg.create_pool(
                        dsn=_settings_value("TASKS_DATABASE_URL"),
                        min_size=MIN_POOL_SIZE,
                        max_size=MAX_POOL_SIZE,
                        ssl=_tls_context(_settings_value("NODE_ENV")),
                    )
        return self.tasks_pool

    async def acquire_pool(self) -> Any:
        """Pool acquisition with the swallowed idle-error semantics (ADR-013).

        The source's ``pool.on('error')`` handler logs and never raises for
        idle-client failures; asyncpg has no such event, so this wrapper
        reproduces the observable part: on failure it logs
        ``Unexpected error on idle client`` and returns ``None`` instead of
        raising.
        """
        try:
            return await self.get_pool()
        except Exception as err:  # noqa: BLE001 - swallowed by design (ADR-013)
            _log_idle_client_error(err)
            return None

    async def query(self, sql: str, *args: Any) -> list[Any]:
        """``pool.query(sql, [params])`` behind the ADR-013 wrapper.

        Returns the rows list (the source destructures ``{ rows }``); on any
        failure the error is logged as ``Unexpected error on idle client`` and
        swallowed — an empty list is returned, never an exception.
        """
        try:
            pool = await self.get_pool()
            return list(await pool.fetch(sql, *args))
        except Exception as err:  # noqa: BLE001 - swallowed by design (ADR-013)
            _log_idle_client_error(err)
            return []

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        """``await pool.fetch(sql, *params)`` behind the ADR-013 wrapper."""
        return await self.query(sql, *args)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        """``await pool.fetchrow(sql, *params)`` behind the ADR-013 wrapper."""
        try:
            pool = await self.get_pool()
            return await pool.fetchrow(sql, *args)
        except Exception as err:  # noqa: BLE001 - swallowed by design (ADR-013)
            _log_idle_client_error(err)
            return None

    async def fetchval(self, sql: str, *args: Any) -> Any:
        """``await pool.fetchval(sql, *params)`` behind the ADR-013 wrapper."""
        try:
            pool = await self.get_pool()
            return await pool.fetchval(sql, *args)
        except Exception as err:  # noqa: BLE001 - swallowed by design (ADR-013)
            _log_idle_client_error(err)
            return None

    async def init(self) -> None:
        """Mirror of the source ``init()`` (``await this.getTasksDB()``).

        In the port this is called explicitly from the server lifespan startup
        (ADR-008), not at import time.
        """
        await self.get_pool()

    async def close(self) -> None:
        """Close and forget the cached pool (lifespan shutdown / test reset)."""
        pool, self.tasks_pool = self.tasks_pool, None
        if pool is not None:
            await pool.close()

    def version(self) -> str:
        """Mirror of the source stub: always ``"0.0.0"``."""
        return VERSION


#: Port of ``const dbInstance = new DB(); module.exports = dbInstance;``.
#: The source also ran ``dbInstance.init()`` at require time; per ADR-008 that
#: eager warm-up belongs to the server lifespan, so it is intentionally not
#: executed here — importing this module opens no connection.
db = DB()


async def get_pool() -> Any:
    """Module-level delegate for ``await db.get_pool()``."""
    return await db.get_pool()


async def acquire_pool() -> Any:
    """Module-level delegate for ``await db.acquire_pool()`` (ADR-013)."""
    return await db.acquire_pool()


async def query(sql: str, *args: Any) -> list[Any]:
    """Module-level delegate for ``await db.query(sql, *args)`` (ADR-013)."""
    return await db.query(sql, *args)


async def fetch(sql: str, *args: Any) -> list[Any]:
    """Module-level delegate for ``await db.fetch(sql, *args)`` (ADR-013)."""
    return await db.fetch(sql, *args)


async def fetchrow(sql: str, *args: Any) -> Any:
    """Module-level delegate for ``await db.fetchrow(sql, *args)`` (ADR-013)."""
    return await db.fetchrow(sql, *args)


async def fetchval(sql: str, *args: Any) -> Any:
    """Module-level delegate for ``await db.fetchval(sql, *args)`` (ADR-013)."""
    return await db.fetchval(sql, *args)


async def init() -> None:
    """Module-level delegate for ``await db.init()`` (lifespan warm-up)."""
    await db.init()


def version() -> str:
    """Module-level delegate for ``db.version()`` — always ``"0.0.0"``."""
    return db.version()
