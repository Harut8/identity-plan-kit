"""Alembic environment configuration for async migrations."""

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

# Import all models to ensure they're registered with Base.metadata
from identity_plan_kit.shared.database import Base

# Import all model modules to register them
from identity_plan_kit.auth.models import user, user_provider, refresh_token  # noqa: F401
from identity_plan_kit.rbac.models import role, permission, role_permission  # noqa: F401
from identity_plan_kit.plans.models import (  # noqa: F401
    plan,
    feature,
    plan_limit,
    user_plan,
    feature_usage,
    plan_permission,
)

# Alembic Config object
config = context.config

# Interpret the config file for Python logging
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Target metadata for autogenerate support
target_metadata = Base.metadata

# `ipk db` keeps its revision in its own table, so an app that also runs Alembic on the
# same database never meets IPK's revision IDs in its `alembic_version`.
VERSION_TABLE = "ipk_alembic_version"
LEGACY_VERSION_TABLE = "alembic_version"

# Revision IDs before 1.11, when they had no `ipk_` prefix.
LEGACY_REVISION_IDS = {
    old: f"ipk_{old}"
    for old in (
        "001_initial",
        "002_add_password_hash",
        "003_add_display_name_picture",
        "004_add_user_metadata",
        "005_add_plan_timestamps",
        "006_add_auth_timestamps",
        "007_add_rbac_timestamps",
        "008_token_revoked_reason",
        "009_token_family_id",
    )
}


def get_url() -> str:
    """The database URL, with a sync driver (Alembic runs synchronously).

    `ipk db` sets `sqlalchemy.url` from IPK_DATABASE_URL; the environment variable is the
    fallback when Alembic is called directly with IPK's alembic.ini.
    """
    url = config.get_main_option("sqlalchemy.url", "")
    if not url or url.startswith("SET_"):
        url = os.environ.get("IPK_DATABASE_URL", "")
    return url.replace("+asyncpg", "")


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL and not an Engine,
    though an Engine is acceptable here as well. By skipping the Engine
    creation we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.
    """
    url = get_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table=VERSION_TABLE,
        compare_type=True,
        compare_server_default=True,
        # Each revision commits on its own, so its locks don't last into the next one.
        transaction_per_migration=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def adopt_legacy_version_table(connection: Connection) -> None:
    """Bring a database migrated by IPK before 1.11 up to the 1.11 bookkeeping, once.

    Before 1.11, `ipk db upgrade` recorded its revision in Alembic's default table, under
    IDs without the `ipk_` prefix. If `ipk_alembic_version` doesn't exist yet and
    `alembic_version` holds only IPK revisions, move them over and drop the old table. A
    table that also holds another app's revisions is left alone: that app runs IPK's
    migrations itself. Old IDs are then renamed to their `ipk_` form.
    """
    inspector = inspect(connection)
    if not inspector.has_table(VERSION_TABLE) and inspector.has_table(LEGACY_VERSION_TABLE):
        rows = [row[0] for row in connection.execute(text(f"SELECT version_num FROM {LEGACY_VERSION_TABLE}"))]  # noqa: S608
        if rows and set(rows) <= set(LEGACY_REVISION_IDS):
            connection.execute(text(f"ALTER TABLE {LEGACY_VERSION_TABLE} RENAME TO {VERSION_TABLE}"))
            connection.execute(
                text(
                    f"ALTER TABLE {VERSION_TABLE} RENAME CONSTRAINT "
                    f"{LEGACY_VERSION_TABLE}_pkc TO {VERSION_TABLE}_pkc"
                )
            )
            print(f"identity-plan-kit: moved revision {', '.join(rows)} to {VERSION_TABLE}")  # noqa: T201
    if inspect(connection).has_table(VERSION_TABLE):
        for old, new in LEGACY_REVISION_IDS.items():
            connection.execute(
                text(f"UPDATE {VERSION_TABLE} SET version_num = :new WHERE version_num = :old"),  # noqa: S608
                {"old": old, "new": new},
            )


def do_run_migrations(connection: Connection) -> None:
    """Run migrations with connection."""
    adopt_legacy_version_table(connection)
    # End the transaction the check above opened, so Alembic begins (and commits) its own.
    connection.commit()
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table=VERSION_TABLE,
        compare_type=True,
        compare_server_default=True,
        # Each revision commits on its own, so its locks don't last into the next one.
        transaction_per_migration=True,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in async mode.

    Creates an async engine and runs migrations within a connection.
    """
    # Get sync URL for alembic (it handles the connection itself)
    url = get_url()

    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = url

    # Use sync engine for migrations (Alembic doesn't fully support async)
    from sqlalchemy import create_engine

    connectable = create_engine(
        url,
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        do_run_migrations(connection)

    connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    Creates a connection and runs migrations.
    """
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
