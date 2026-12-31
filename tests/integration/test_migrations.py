"""IPK's migrations build exactly the schema its models declare, and `ipk db` manages them.

Every other integration test builds tables with `metadata.create_all`, so a migration
that drifts from the models would pass the whole suite and only show up in an app that
runs `ipk db upgrade`.
"""

import subprocess
import sys
import time
from collections.abc import Generator

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, pool, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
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


def test_credit_cost_must_be_positive_and_never_on_credits(db_url: str, engine: Engine) -> None:
    assert _ipk(db_url, "upgrade") == 0
    insert = text(
        "INSERT INTO features (id, code, name, credit_cost) "
        "VALUES (gen_random_uuid(), :code, 'Feature', :cost)"
    )
    with engine.begin() as conn:
        conn.execute(insert, {"code": "exports", "cost": 5})
        conn.execute(insert, {"code": "api_calls", "cost": None})

    for code, cost in [("zero", 0), ("negative", -1), ("credits", 1)]:
        with pytest.raises(IntegrityError, match="ck_features_credit_cost"), engine.begin() as conn:
            conn.execute(insert, {"code": code, "cost": cost})

    with engine.begin() as conn:  # the balance itself, without a cost
        conn.execute(insert, {"code": "credits", "cost": None})


def test_counters_that_start_together_survive_and_the_downgrade_keeps_the_longer(
    db_url: str, engine: Engine
) -> None:
    assert _ipk(db_url, "upgrade") == 0
    with engine.begin() as conn:
        conn.execute(
            text(
                "WITH r AS (INSERT INTO roles (id, code, name) "
                "  VALUES (gen_random_uuid(), 'u', 'U') RETURNING id), "
                "u AS (INSERT INTO users (id, email, role_id, display_name, is_active, is_verified) "
                "  SELECT gen_random_uuid(), 'a@example.com', id, 'A', true, true FROM r RETURNING id), "
                "p AS (INSERT INTO plans (id, code, name) "
                "  VALUES (gen_random_uuid(), 'p', 'P') RETURNING id), "
                "f AS (INSERT INTO features (id, code, name) "
                "  VALUES (gen_random_uuid(), 'credits', 'C') RETURNING id), "
                "up AS (INSERT INTO user_plans "
                "  (id, user_id, plan_id, started_at, ends_at, custom_limits, is_cancelled) "
                "  SELECT gen_random_uuid(), u.id, p.id, '2030-03-10', '2031-03-10', '{}', false "
                "  FROM u, p RETURNING id) "
                "INSERT INTO feature_usage "
                "(id, user_plan_id, feature_id, feature_usage, start_period, end_period) "
                "SELECT gen_random_uuid(), up.id, f.id, w.used, '2030-03-10', w.until "
                "FROM up, f, (VALUES (4, date '2030-03-10'), (90, date '2030-04-09')) AS w(used, until)"
            )
        )

    _alembic(db_url, "downgrade", "ipk_011_feature_credit_cost")

    with engine.connect() as conn:
        assert conn.execute(text("SELECT feature_usage FROM feature_usage")).scalars().all() == [90]
    _alembic(db_url, "upgrade", "heads")


def test_each_revision_releases_its_locks_before_the_next(db_url: str, engine: Engine) -> None:
    """ipk_011 locks ``features``; that lock must be gone while ipk_012 works on usage."""
    _alembic(db_url, "upgrade", "ipk_010_align_schema")
    waiting = text(
        "SELECT count(*) FROM pg_locks "
        "WHERE NOT granted AND relation = 'feature_usage'::regclass"
    )

    with engine.connect() as reader:
        reader.execute(text("SELECT * FROM feature_usage"))  # holds ipk_012 back until rollback
        upgrade = subprocess.Popen(  # noqa: S603 - fixed argv, test only
            [sys.executable, "-m", "alembic", "-c", str(get_alembic_ini_path()), "upgrade", "heads"],
            env={"PATH": "", "IPK_DATABASE_URL": db_url},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as other:
                deadline = time.monotonic() + 60
                while not other.execute(waiting).scalar_one():
                    assert upgrade.poll() is None, "the upgrade ended without waiting"
                    assert time.monotonic() < deadline, "ipk_012 never reached feature_usage"
                    time.sleep(0.05)
                other.execute(text("SET lock_timeout = '2s'"))
                other.execute(text("SELECT credit_cost FROM features"))
            reader.rollback()
            assert upgrade.wait(timeout=60) == 0
        finally:
            upgrade.kill()
            upgrade.wait()


def test_paid_until_is_added_nullable_and_dropped_again(db_url: str, engine: Engine) -> None:
    assert _ipk(db_url, "upgrade") == 0
    columns = {c["name"]: c for c in inspect(engine).get_columns("user_plans")}
    assert columns["paid_until"]["nullable"] is True

    _alembic(db_url, "downgrade", "ipk_012_usage_period_key")

    assert "paid_until" not in {c["name"] for c in inspect(engine).get_columns("user_plans")}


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
            "ipk_013_user_plan_paid_until"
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
