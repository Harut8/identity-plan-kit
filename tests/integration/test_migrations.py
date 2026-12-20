"""IPK's migrations build exactly the schema its models declare, and `ipk db` manages them.

Every other integration test builds tables with `metadata.create_all`, so a migration
that drifts from the models would pass the whole suite and only show up in an app that
runs `ipk db upgrade`.
"""

import subprocess
import sys
from collections.abc import Generator

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, pool, text
from sqlalchemy.engine import Engine
from testcontainers.postgres import PostgresContainer
from typer.testing import CliRunner

from identity_plan_kit.cli import app
from identity_plan_kit.migrations import VERSION_TABLE, get_alembic_ini_path

_DB = "ipk_migrations"


@pytest.fixture
def db_url(postgres_container: PostgresContainer) -> str:
    server = postgres_container.get_connection_url().replace("+psycopg2", "")
    admin = create_engine(server, isolation_level="AUTOCOMMIT", poolclass=pool.NullPool)
    with admin.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {_DB}"))
        conn.execute(text(f"CREATE DATABASE {_DB}"))
    admin.dispose()
    return server.rsplit("/", 1)[0] + f"/{_DB}"


@pytest.fixture
def engine(db_url: str) -> Generator[Engine, None, None]:
    eng = create_engine(db_url, poolclass=pool.NullPool)
    yield eng
    eng.dispose()


def _config(db_url: str) -> Config:
    config = Config(str(get_alembic_ini_path()))
    config.set_main_option("sqlalchemy.url", db_url)
    return config


def _alembic(db_url: str, *args: str) -> None:
    """Alembic in a subprocess: other tests add columns to the models in this process."""
    result = subprocess.run(  # noqa: S603 - fixed argv, test only
        [sys.executable, "-m", "alembic", "-c", str(get_alembic_ini_path()), *args],
        env={"PATH": "", "IPK_DATABASE_URL": db_url},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-3000:]


def _ipk(db_url: str, *args: str) -> int:
    result = CliRunner().invoke(app, ["db", *args], env={"IPK_DATABASE_URL": db_url})
    return result.exit_code


def test_one_labelled_head() -> None:
    scripts = ScriptDirectory.from_config(_config("postgresql://unused/db"))
    assert len(scripts.get_heads()) == 1
    assert scripts.get_revision("ipk_001_initial").branch_labels == {"ipk"}


def test_migrations_match_the_models_and_round_trip(db_url: str) -> None:
    assert _ipk(db_url, "check") == 1  # empty database is behind
    assert _ipk(db_url, "upgrade") == 0
    assert _ipk(db_url, "check") == 0
    _alembic(db_url, "check")  # fails if the models and the migrations disagree
    _alembic(db_url, "downgrade", "base")
    _alembic(db_url, "upgrade", "heads")
    _alembic(db_url, "check")


def test_revision_lives_in_its_own_version_table(db_url: str, engine: Engine) -> None:
    assert _ipk(db_url, "upgrade") == 0
    tables = set(inspect(engine).get_table_names())
    assert VERSION_TABLE in tables
    assert "alembic_version" not in tables


def test_moves_a_pre_1_11_revision_out_of_alembic_version(db_url: str, engine: Engine) -> None:
    assert _ipk(db_url, "upgrade", "ipk_009_token_family_id") == 0
    with engine.begin() as conn:  # what `ipk db upgrade` left before 1.11
        conn.execute(text(f"ALTER TABLE {VERSION_TABLE} RENAME TO alembic_version"))
        conn.execute(
            text(
                f"ALTER TABLE alembic_version RENAME CONSTRAINT {VERSION_TABLE}_pkc TO alembic_version_pkc"
            )
        )
        conn.execute(
            text("UPDATE alembic_version SET version_num = '009_token_family_id'")
        )  # pre-1.11 ID

    assert _ipk(db_url, "upgrade") == 0

    tables = set(inspect(engine).get_table_names())
    assert "alembic_version" not in tables
    with engine.connect() as conn:
        assert conn.execute(text(f"SELECT version_num FROM {VERSION_TABLE}")).scalar_one() == (  # noqa: S608
            "ipk_010_align_schema"
        )


def test_leaves_a_version_table_another_app_shares(db_url: str, engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"))
        conn.execute(
            text("INSERT INTO alembic_version VALUES ('009_token_family_id'), ('hostrev')")
        )

    _ipk(db_url, "upgrade")

    with engine.connect() as conn:
        rows = set(conn.execute(text("SELECT version_num FROM alembic_version")).scalars())
    assert rows == {"009_token_family_id", "hostrev"}
