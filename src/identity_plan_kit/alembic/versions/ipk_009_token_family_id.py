"""Add family_id to refresh_tokens.

Revision ID: ipk_009_token_family_id
Revises: ipk_008_token_revoked_reason
Create Date: 2026-12-10 00:00:00.000000

Links every token rotated from one sign-in, so reuse of a rotated token
revokes that one session instead of deactivating the account. Existing rows
stay NULL: rotating one starts a family rooted at its id, and reuse of a
NULL-family token revokes all of the user's sessions.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ipk_009_token_family_id"
down_revision: str | None = "ipk_008_token_revoked_reason"
branch_labels: str | list[str] | None = None
depends_on: str | list[str] | None = None


def upgrade() -> None:
    """Add nullable family_id column and its index."""
    op.add_column(
        "refresh_tokens",
        sa.Column("family_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_index("ix_refresh_tokens_family_id", "refresh_tokens", ["family_id"])


def downgrade() -> None:
    """Drop family_id column and its index."""
    op.drop_index("ix_refresh_tokens_family_id", table_name="refresh_tokens")
    op.drop_column("refresh_tokens", "family_id")
