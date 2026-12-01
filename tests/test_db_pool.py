"""Focused tests for the ``db`` target module (feature ``db-pool``).

Run from the scaffold root (``target/``):

    python3 -m pytest tests/test_db_pool.py -v

The unit tests inject a fake ``asyncpg`` module into ``sys.modules`` so they
need no database; the integration test at the bottom uses the local
docker-compose Postgres stack (``docker compose up -d db``,
``TASKS_DATABASE_URL=postgres://postgres:postgres@localhost:55432/btw``) and
is skipped automatically when that stack is not running.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import ssl
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from publisher import config as config_module  # noqa: E402
from publisher import db as db_module  # noqa: E402
from publisher.db import DB, MAX_POOL_SIZE, MIN_POOL_SIZE  # noqa: E402

LOCAL_DSN = "postgres://postgres:postgres@localhost:55432/btw"


class FakePool:
    """Minimal stand-in for an ``asyncpg.pool.Pool``."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False

    async def fetch(self, sql, *args):
        if "boom" in sql:
            raise RuntimeError("boom")
        return [{"n": 1}]

    async def fetchrow(self, sql, *args):
        if "boom" in sql:
            raise RuntimeError("boom")
        return {"n": 1}

    async def fetchval(self, sql, *args):
        if "boom" in sql:
            raise RuntimeError("boom")
        return 1

    async def close(self):
        self.closed = True


@pytest.fixture
def fake_asyncpg(monkeypatch):
    """Replace ``asyncpg`` in ``sys.modules`` with a recording fake."""
    state = {"create_pool_calls": [], "pool": None, "error": None}

    async def create_pool(**kwargs):
        state["create_pool_calls"].append(kwargs)
        if state["error"] is not None:
            raise state["error"]
        await asyncio.sleep(0.01)  # let concurrent first callers interleave
        state["pool"] = FakePool(**kwargs)
        return state["pool"]

    monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(create_pool=create_pool))
    return state


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("TASKS_DATABASE_URL", raising=False)
    monkeypatch.delenv("NODE_ENV", raising=False)
    # the config module is still a scaffold stub on this branch
    monkeypatch.setattr(config_module, "settings", None, raising=False)
    yield


@pytest.fixture(autouse=True)
def fresh_db():
    yield
    db_module.db.tasks_pool = None


# --------------------------------------------------------------------------
# singleton / lazy creation
# --------------------------------------------------------------------------


def test_module_exports_singleton_and_no_pool_at_import():
    assert isinstance(db_module.db, DB)
    # importing the module must not open a connection (ADR-008: the source's
    # import-time dbInstance.init() moves to the server lifespan)
    assert db_module.db.tasks_pool is None
    assert db_module.version() == "0.0.0"
    assert db_module.db.version() == "0.0.0"


def test_import_works_without_asyncpg_installed():
    code = (
        "import sys; sys.modules['asyncpg'] = None;"
        f" sys.path.insert(0, {str(ROOT)!r});"
        " import publisher.db as m;"
        " assert m.db.tasks_pool is None;"
        " print('import-ok', m.version())"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    assert "import-ok 0.0.0" in proc.stdout


def test_get_pool_creates_pool_lazily_once_and_caches_it(fake_asyncpg, monkeypatch):
    monkeypatch.setenv("TASKS_DATABASE_URL", "postgres://u:p@db-host:5432/btw")

    async def main():
        d = DB()
        assert d.tasks_pool is None  # lazy: nothing before first use
        pool1 = await d.get_pool()
        pool2 = await d.get_pool()
        assert pool1 is pool2
        assert d.tasks_pool is pool1
        return pool1

    pool = asyncio.run(main())
    assert len(fake_asyncpg["create_pool_calls"]) == 1
    kwargs = fake_asyncpg["create_pool_calls"][0]
    assert kwargs["dsn"] == "postgres://u:p@db-host:5432/btw"
    assert kwargs["max_size"] == MAX_POOL_SIZE == 10
    assert kwargs["min_size"] == MIN_POOL_SIZE == 1
    assert kwargs["ssl"] is None  # NODE_ENV unset -> no ssl
    assert pool is fake_asyncpg["pool"]


def test_concurrent_first_callers_create_exactly_one_pool(fake_asyncpg, monkeypatch):
    monkeypatch.setenv("TASKS_DATABASE_URL", "postgres://u:p@db-host:5432/btw")

    async def main():
        d = DB()
        pools = await asyncio.gather(*[d.get_pool() for _ in range(20)])
        return d, pools

    d, pools = asyncio.run(main())
    assert len(fake_asyncpg["create_pool_calls"]) == 1
    assert all(p is pools[0] for p in pools)
    assert d.tasks_pool is pools[0]


def test_unset_tasks_database_url_passes_none_dsn_for_pg_env_fallback(fake_asyncpg):
    asyncio.run(DB().get_pool())
    assert fake_asyncpg["create_pool_calls"][0]["dsn"] is None


def test_settings_object_wins_over_raw_environ(fake_asyncpg, monkeypatch):
    monkeypatch.setenv("TASKS_DATABASE_URL", "postgres://env-host/btw")
    monkeypatch.setattr(
        config_module,
        "settings",
        types.SimpleNamespace(TASKS_DATABASE_URL="postgres://settings-host/btw", NODE_ENV=None),
        raising=False,
    )
    asyncio.run(DB().get_pool())
    assert fake_asyncpg["create_pool_calls"][0]["dsn"] == "postgres://settings-host/btw"


# --------------------------------------------------------------------------
# TLS mapping (production-only unverified TLS)
# --------------------------------------------------------------------------


def test_production_node_env_uses_unverified_tls_context(fake_asyncpg, monkeypatch):
    monkeypatch.setenv("NODE_ENV", "production")
    asyncio.run(DB().get_pool())
    ctx = fake_asyncpg["create_pool_calls"][0]["ssl"]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_NONE
    assert ctx.check_hostname is False


@pytest.mark.parametrize("node_env", ["development", "test", "Production", "PRODUCTION", ""])
def test_non_production_node_env_passes_no_ssl(fake_asyncpg, monkeypatch, node_env):
    monkeypatch.setenv("NODE_ENV", node_env)
    asyncio.run(DB().get_pool())
    assert fake_asyncpg["create_pool_calls"][0]["ssl"] is None


# --------------------------------------------------------------------------
# ADR-013 wrapper: log 'Unexpected error on idle client' and never raise
# --------------------------------------------------------------------------


def test_acquire_pool_swallows_and_logs_idle_error(fake_asyncpg, caplog):
    fake_asyncpg["error"] = OSError("connection refused")
    with caplog.at_level(logging.ERROR, logger="publisher.db"):
        result = asyncio.run(DB().acquire_pool())
    assert result is None  # swallowed, never raised
    assert "Unexpected error on idle client" in caplog.text
    assert "connection refused" in caplog.text


def test_query_wrapper_swallows_and_logs_idle_error(fake_asyncpg, caplog):
    async def main():
        d = DB()
        await d.get_pool()  # pool exists; the query itself fails
        with caplog.at_level(logging.ERROR, logger="publisher.db"):
            rows = await d.query("select boom")
            row = await d.fetchrow("select boom")
            val = await d.fetchval("select boom")
            ok = await d.fetchval("select 1")
        return rows, row, val, ok

    rows, row, val, ok = asyncio.run(main())
    assert rows == [] and row is None and val is None  # swallowed, never raised
    assert ok == 1  # healthy queries still work through the same wrapper
    assert caplog.text.count("Unexpected error on idle client") == 3


def test_query_wrapper_swallows_pool_acquisition_failure(fake_asyncpg, caplog):
    fake_asyncpg["error"] = OSError("cannot connect")
    with caplog.at_level(logging.ERROR, logger="publisher.db"):
        rows = asyncio.run(DB().query("select 1"))
    assert rows == []
    assert "Unexpected error on idle client" in caplog.text


def test_module_level_delegates_use_the_singleton(fake_asyncpg, monkeypatch):
    monkeypatch.setenv("TASKS_DATABASE_URL", "postgres://u:p@db-host:5432/btw")

    async def main():
        pool = await db_module.get_pool()
        assert pool is await db_module.get_pool()
        assert await db_module.fetchval("select 1") == 1
        assert await db_module.fetchrow("select 1") == {"n": 1}
        assert await db_module.fetch("select 1") == [{"n": 1}]
        assert await db_module.query("select 1") == [{"n": 1}]
        assert await db_module.acquire_pool() is pool
        await db_module.init()
        return pool

    pool = asyncio.run(main())
    assert db_module.db.tasks_pool is pool
    assert len(fake_asyncpg["create_pool_calls"]) == 1
    db_module.db.tasks_pool = None


# --------------------------------------------------------------------------
# integration against the local docker-compose btw stack (skipped if absent)
# --------------------------------------------------------------------------


def _local_pg_available() -> bool:
    try:
        with socket.create_connection(("localhost", 55432), timeout=1):
            return True
    except OSError:
        return False


def _pg_dump() -> str:
    containers = subprocess.run(
        ["docker", "ps", "--format", "{{.Names}}"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    container = next((c for c in containers if "db-1" in c or "db" in c), None)
    if container is None:
        pytest.skip("local docker-compose Postgres container not found")
    return subprocess.run(
        ["docker", "exec", container, "pg_dump", "-U", "postgres", "btw"],
        capture_output=True, text=True, check=True,
    ).stdout


@pytest.mark.skipif(not _local_pg_available(), reason="local btw Postgres on localhost:55432 not running")
def test_pool_against_local_btw_stack_stays_read_only(monkeypatch):
    monkeypatch.setenv("TASKS_DATABASE_URL", LOCAL_DSN)
    monkeypatch.delenv("NODE_ENV", raising=False)

    dump_before = _pg_dump()

    async def main():
        d = DB()
        pool = await d.get_pool()
        assert pool.get_max_size() == 10
        assert await d.fetchval("select 1") == 1
        # the read-only btw schema queries the consumers run
        assert await d.fetch(
            "select * from btw.users ORDER BY id ASC LIMIT 1000 OFFSET 0"
        ) == []
        assert await d.fetch(
            "select user_id, html, image, slug, title, published_at, private "
            "from btw.notes where published_at is not null AND publish = TRUE "
            "ORDER BY published_at DESC LIMIT 1000 OFFSET 0"
        ) == []
        assert await d.fetch(
            "select * from btw.custom_domains ORDER BY id ASC LIMIT 1000 OFFSET 0"
        ) == []
        assert await d.fetch(
            "SELECT * FROM btw.memories WHERE user_id = $1 AND private = false "
            "ORDER BY visited_date DESC NULLS LAST, created_at DESC",
            1,
        ) == []
        # $1..$n placeholders pass through unchanged (ADR-013)
        assert await d.fetchval("select $1::int + $2::int", 1, 2) == 3
        await d.close()
        assert d.tasks_pool is None

    asyncio.run(main())

    dump_after = _pg_dump()
    assert dump_before == dump_after  # byte-identical pg_dump: read-only port
