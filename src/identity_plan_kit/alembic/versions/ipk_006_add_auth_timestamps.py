"""Add created_at and updated_at to auth tables.

Revision ID: ipk_006_add_auth_timestamps
Revises: ipk_005_add_plan_timestamps
Create Date: 2026-05-15 00:00:00.000000

Brings ``user_providers`` and ``refresh_tokens`` under the standard BaseModel
that mandates audit columns. The previous migration ``ipk_005_add_plan_timestamps``
covered the plan-feature tables; this one closes the same gap for auth tables.

- ``user_providers`` gains both ``created_at`` and ``updated_at`` (the table was
  created without timestamps in ``001_initial_schema``).
- ``refresh_tokens`` already has ``created_at``; this migration adds only
  ``updated_at`` so the ORM (now inheriting from ``BaseModel``) does not write
  to a missing column.

Existing rows are backfilled to ``now()`` via ``server_default``.
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ipk_006_add_auth_timestamps"
down_revision: str | None = "ipk_005_add_plan_timestamps"
branch_labels: str | list[str] | None = None
depends_on: str | list[str] | None = None


def upgrade() -> None:
    """Add timestamp columns to auth tables."""
    op.add_column(
        "user_providers",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.add_column(
        "user_providers",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.add_column(
        "refresh_tokens",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )


def downgrade() -> None:
    """Remove timestamp columns from auth tables."""
    op.drop_column("refresh_tokens", "updated_at")
    op.drop_column("user_providers", "updated_at")
    op.drop_column("user_providers", "created_at")
