"""Fixtures for the flow tests: each test gets its own database, built by IPK's migrations."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, pool, text

pytest.importorskip("testcontainers")

from testcontainers.postgres import PostgresContainer
from testcontainers.redis import RedisContainer

from identity_plan_kit import IdentityPlanKit
from identity_plan_kit.config import IdentityPlanKitConfig
from identity_plan_kit.migrations import get_alembic_ini_path
from identity_plan_kit.shared.graceful_shutdown import get_shutdown_state
from identity_plan_kit.shared.rate_limiter import init_rate_limiter

from .support import SECRET, Clock, World, seed

_TEMPLATE = "ipk_flow_template"

KitFactory = Callable[..., Awaitable[IdentityPlanKit]]


def run_alembic(sync_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    """IPK's own migrations in a clean process, as `ipk db upgrade` runs them."""
    return subprocess.run(  # noqa: S603 - fixed argv, test only
        [sys.executable, "-m", "alembic", "-c", str(get_alembic_ini_path()), *args],
        env={"PATH": os.environ.get("PATH", ""), "IPK_DATABASE_URL": sync_url},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def server_sql(server_url: str, *statements: str) -> None:
    engine = create_engine(server_url, isolation_level="AUTOCOMMIT", poolclass=pool.NullPool)
    with engine.connect() as conn:
        for statement in statements:
            conn.execute(text(statement))
    engine.dispose()


@pytest.fixture(scope="session")
def pg_server() -> Iterator[str]:
    """Sync URL of a Postgres server used only by the flow tests."""
    with PostgresContainer("postgres:17-alpine") as container:
        yield container.get_connection_url().replace("+psycopg2", "")


@pytest.fixture(scope="session")
def migrated_template(pg_server: str) -> str:
    server_sql(pg_server, f"CREATE DATABASE {_TEMPLATE}")
    result = run_alembic(f"{pg_server.rsplit('/', 1)[0]}/{_TEMPLATE}", "upgrade", "heads")
    assert result.returncode == 0, result.stderr[-3000:]
    return _TEMPLATE


def _database(pg_server: str, create: str) -> Iterator[str]:
    name = f"flow_{uuid4().hex[:12]}"
    server_sql(pg_server, create.format(name=name))
    yield f"{pg_server.rsplit('/', 1)[0]}/{name}"
    server_sql(pg_server, f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture
def db_url(pg_server: str, migrated_template: str) -> Iterator[str]:
    """A migrated database of this test's own."""
    yield from _database(pg_server, f"CREATE DATABASE {{name}} TEMPLATE {migrated_template}")


@pytest.fixture
def empty_db_url(pg_server: str) -> Iterator[str]:
    """A database without any tables."""
    yield from _database(pg_server, "CREATE DATABASE {name}")


@pytest.fixture(scope="session")
def redis_container() -> Iterator[RedisContainer]:
    with RedisContainer("redis:7-alpine") as container:
        yield container


@pytest.fixture
def redis_url(redis_container: RedisContainer) -> str:
    redis_container.get_client().flushall()
    host = redis_container.get_container_host_ip()
    return f"redis://{host}:{redis_container.get_exposed_port(6379)}/0"


def make_config(sync_url: str, **overrides: Any) -> IdentityPlanKitConfig:
    settings: dict[str, Any] = {
        "database_url": sync_url.replace("postgresql://", "postgresql+asyncpg://"),
        "secret_key": SECRET,
        "google_client_id": "test-client-id",
        "google_client_secret": "test-client-secret",
        "google_redirect_uri": "http://test/auth/google/callback",
        "cookie_secure": False,
        "configure_logging": False,
        "database_pool_size": 10,
        "database_max_overflow": 20,
        **{
            f"rate_limit_{name}": "10000/minute"
            for name in ("login", "callback", "refresh", "logout", "profile", "plans")
        },
    }
    return IdentityPlanKitConfig(**(settings | overrides))


@pytest.fixture
async def start_kit(db_url: str) -> AsyncIterator[KitFactory]:
    """Start kits against this test's database. Two kits stand for two app instances."""
    kits: list[IdentityPlanKit] = []

    async def _start(**overrides: Any) -> IdentityPlanKit:
        config = make_config(overrides.pop("db_url", db_url), **overrides)
        kit = IdentityPlanKit(config, startup_timeout=20.0, shutdown_drain_timeout=0.1)
        await kit.startup()
        kits.append(kit)
        return kit

    yield _start

    for kit in kits:
        await kit.shutdown()
    # Both are process-wide; later tests must not inherit "draining" or a stopped Redis.
    await get_shutdown_state().reset()
    init_rate_limiter()


@pytest.fixture
async def kit(start_kit: KitFactory) -> IdentityPlanKit:
    """One instance with every cache on and no Redis: the default setup."""
    return await start_kit()


@pytest.fixture
async def world(kit: IdentityPlanKit) -> World:
    return await seed(kit)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)
