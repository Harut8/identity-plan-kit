"""Add revoked_reason to refresh_tokens.

Revision ID: ipk_008_token_revoked_reason
Revises: ipk_007_add_rbac_timestamps
Create Date: 2026-12-05 00:00:00.000000

Records why a refresh token was revoked so reuse detection escalates only
when a *rotated* token is replayed. Tokens revoked by logout or by a bulk
revoke are stale sessions, not theft. Existing revoked rows stay NULL
(reason unknown) and are treated as ended sessions.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ipk_008_token_revoked_reason"
down_revision: str | None = "ipk_007_add_rbac_timestamps"
branch_labels: str | list[str] | None = None
depends_on: str | list[str] | None = None


def upgrade() -> None:
    """Add nullable revoked_reason column."""
    op.add_column(
        "refresh_tokens",
        sa.Column("revoked_reason", sa.String(length=32), nullable=True),
    )


def downgrade() -> None:
    """Drop revoked_reason column."""
    op.drop_column("refresh_tokens", "revoked_reason")
