"""Run identity-plan-kit's migrations in your app.

IPK owns its tables (users, roles, plans, ...) and ships the migrations for them inside
the package, so upgrading the package brings any schema change with it. Pick one way:

## Your app uses Alembic (recommended): one more version location

Add IPK's migrations to your ``alembic.ini`` as their own branch (label ``ipk``). One
``alembic upgrade heads`` then runs IPK's migrations and yours, in one version table:

```ini
version_path_separator = newline
version_locations =
    identity_plan_kit:alembic/versions
    %(here)s/alembic/versions
```

In ``env.py``, include IPK's models in ``target_metadata`` so foreign keys to ``users``
resolve and ``alembic check`` confirms the schema matches the models:

```python
from identity_plan_kit.migrations import get_ipk_metadata

target_metadata = [YourBase.metadata, get_ipk_metadata()]
```

Make your first revision depend on IPK's (``depends_on = "ipk_001_initial"``), deploy with
``alembic upgrade heads`` (plural), and create your own revisions with
``alembic revision --autogenerate --head <your-branch>@head``.

## Your app has no Alembic: the ``ipk`` CLI

```bash
export IPK_DATABASE_URL=postgresql+asyncpg://user:pass@host/db
ipk db upgrade        # before the app starts, on every deploy
ipk db check          # exits 1 while the database is behind the installed package
```

It records its revision in its own table, ``ipk_alembic_version``.

## Don't autogenerate IPK's tables into your own migrations

Copying IPK's schema into your migrations skips its seed data (roles, plans) and its
data steps, and turns every later rename into a drop and an add. Use one of the two
ways above.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy import MetaData


def get_package_dir() -> Path:
    """Get the identity_plan_kit package directory."""
    return Path(__file__).parent


#: IPK's migrations as an Alembic ``version_locations`` entry (package resource form).
VERSION_LOCATION = "identity_plan_kit:alembic/versions"

#: The version table ``ipk db`` uses. Apps that add IPK to their own Alembic setup keep
#: IPK's revisions in their own version table instead.
VERSION_TABLE = "ipk_alembic_version"


def _resolve_alembic_root() -> Path:
    """IPK's alembic/ and alembic.ini live inside the package (wheel and editable installs)."""
    return get_package_dir()


def get_alembic_migrations_dir() -> Path:
    """
    Get the path to IPK's Alembic migrations directory.

    Useful if you want to run IPK migrations standalone or
    include them in a multi-location Alembic setup.

    Returns:
        Path to the alembic/versions directory
    """
    return _resolve_alembic_root() / "alembic" / "versions"


def get_alembic_ini_path() -> Path:
    """
    Get the path to IPK's alembic.ini file.

    Returns:
        Path to alembic.ini
    """
    return _resolve_alembic_root() / "alembic.ini"


def import_all_models() -> list[type]:
    """
    Import all IPK SQLAlchemy models.

    This ensures all models are registered with the Base metadata,
    which is necessary for Alembic autogenerate to detect them.

    Returns:
        List of all model classes

    Example:
        ```python
        # In your alembic/env.py
        from identity_plan_kit.migrations import import_all_models

        # This registers all IPK models with the metadata
        models = import_all_models()
        ```
    """
    # Import all model modules to register them with Base.metadata
    from identity_plan_kit.auth.models.refresh_token import RefreshTokenModel
    from identity_plan_kit.auth.models.user import UserModel
    from identity_plan_kit.auth.models.user_provider import UserProviderModel
    from identity_plan_kit.plans.models.feature import FeatureModel
    from identity_plan_kit.plans.models.feature_usage import FeatureUsageModel
    from identity_plan_kit.plans.models.plan import PlanModel
    from identity_plan_kit.plans.models.plan_limit import PlanLimitModel
    from identity_plan_kit.plans.models.plan_permission import PlanPermissionModel
    from identity_plan_kit.plans.models.user_plan import UserPlanModel
    from identity_plan_kit.rbac.models.permission import PermissionModel
    from identity_plan_kit.rbac.models.role import RoleModel
    from identity_plan_kit.rbac.models.role_permission import RolePermissionModel

    return [
        # Auth models
        UserModel,
        UserProviderModel,
        RefreshTokenModel,
        # RBAC models
        RoleModel,
        PermissionModel,
        RolePermissionModel,
        # Plan models
        PlanModel,
        FeatureModel,
        PlanLimitModel,
        PlanPermissionModel,
        UserPlanModel,
        FeatureUsageModel,
    ]


def get_ipk_metadata() -> MetaData:
    """
    Get IPK's SQLAlchemy metadata with all models registered.

    This ensures all models are imported and returns the metadata
    object that can be used for migrations.

    Returns:
        SQLAlchemy MetaData object

    Example:
        ```python
        from identity_plan_kit.migrations import get_ipk_metadata

        metadata = get_ipk_metadata()
        print(metadata.tables.keys())
        # dict_keys(['users', 'user_providers', 'refresh_tokens', ...])
        ```
    """
    # Import models to register them
    import_all_models()

    # Return the Base metadata
    from identity_plan_kit.shared.database import Base

    return Base.metadata


def configure_alembic_for_ipk() -> MetaData:
    """
    Configure Alembic to include all IPK models.

    Call this in your alembic/env.py to get the metadata for migrations.
    Make sure to import your own models BEFORE calling this function
    so they are included in the metadata.

    Returns:
        SQLAlchemy MetaData object with all models

    Example:
        ```python
        # your_app/alembic/env.py
        from logging.config import fileConfig
        from alembic import context

        # Import your models first
        from your_app.models import *  # noqa

        # Then configure IPK
        from identity_plan_kit.migrations import configure_alembic_for_ipk

        target_metadata = configure_alembic_for_ipk()

        # ... rest of env.py
        ```
    """
    return get_ipk_metadata()


# Re-export commonly used items for convenience
from identity_plan_kit.shared.database import Base
from identity_plan_kit.shared.models import (
    BaseIntModel,
    BaseModel,
    IntPrimaryKeyMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)

__all__ = [
    "VERSION_LOCATION",
    "VERSION_TABLE",
    # Base classes for models
    "Base",
    "BaseIntModel",
    "BaseModel",
    "IntPrimaryKeyMixin",
    # Mixins
    "TimestampMixin",
    "UUIDPrimaryKeyMixin",
    "configure_alembic_for_ipk",
    "get_alembic_ini_path",
    "get_alembic_migrations_dir",
    "get_ipk_metadata",
    # Functions
    "get_package_dir",
    "import_all_models",
]
