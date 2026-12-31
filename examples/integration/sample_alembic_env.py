"""A host app's alembic/env.py that runs identity-plan-kit's migrations next to its own.

IPK ships its migrations inside the package (branch `ipk`, revisions `ipk_001_initial`,
`ipk_002_...`). Add them to your alembic.ini as one more version location and deploy with
`alembic upgrade heads`:

    version_path_separator = newline
    version_locations =
        identity_plan_kit:alembic/versions
        %(here)s/alembic/versions

Your first revision `depends_on = "ipk_001_initial"`, so IPK's tables (users, plans, ...)
exist before yours. Create revisions on your branch with
`alembic revision --autogenerate --head app@head -m "..."`.
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from identity_plan_kit.migrations import get_ipk_metadata

from your_app.database import Base  # your models' declarative base
import your_app.models  # noqa: F401  (registers your tables on Base.metadata)
from your_app.settings import DATABASE_URL

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# IPK's models next to yours: foreign keys to `users` resolve, and `alembic check`
# confirms the database matches every model, IPK's included.
target_metadata = [Base.metadata, get_ipk_metadata()]


def run_migrations_online() -> None:
    engine = create_engine(DATABASE_URL.replace("+asyncpg", ""), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            # IPK's revisions each lock a table: don't hold one lock through the next.
            transaction_per_migration=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run_migrations_online()
