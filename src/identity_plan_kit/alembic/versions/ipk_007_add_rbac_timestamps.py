"""Add created_at and updated_at to RBAC tables.

Revision ID: ipk_007_add_rbac_timestamps
Revises: ipk_006_add_auth_timestamps
Create Date: 2026-06-10 00:00:00.000000

Brings RBAC tables (roles, permissions, role_permissions) under the standard
BaseModel that mandates audit columns. The previous migrations
``ipk_005_add_plan_timestamps`` and ``ipk_006_add_auth_timestamps`` covered the
plan-feature and auth tables; this one closes the same gap for RBAC tables.

Existing rows are backfilled to ``now()`` via ``server_default``.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ipk_007_add_rbac_timestamps"
down_revision: str | None = "ipk_006_add_auth_timestamps"
branch_labels: str | list[str] | None = None
depends_on: str | list[str] | None = None


_TABLES = (
    "roles",
    "permissions",
    "role_permissions",
)


def upgrade() -> None:
    """Add created_at/updated_at to RBAC tables."""
    for table in _TABLES:
        op.add_column(
            table,
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
        )
        op.add_column(
            table,
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
        )


def downgrade() -> None:
    """Remove created_at/updated_at from RBAC tables."""
    for table in _TABLES:
        op.drop_column(table, "updated_at")
        op.drop_column(table, "created_at")
