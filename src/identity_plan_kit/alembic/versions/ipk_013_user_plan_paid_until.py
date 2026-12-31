"""Add user_plans.paid_until.

The end of the paid time, when a plan stays open longer than what was paid for
(a grace period): monthly limits don't start over from that date on. NULL (every
existing row) means the same as ``ends_at``.

Adding the nullable column rewrites nothing, so ``user_plans`` is locked only
briefly. The downgrade drops the column, so the dates are lost.

Revision ID: ipk_013_user_plan_paid_until
Revises: ipk_012_usage_period_key
Create Date: 2026-12-31 00:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'ipk_013_user_plan_paid_until'
down_revision: Union[str, None] = 'ipk_012_usage_period_key'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade database schema."""
    op.add_column('user_plans', sa.Column('paid_until', sa.Date(), nullable=True))


def downgrade() -> None:
    """Downgrade database schema."""
    op.drop_column('user_plans', 'paid_until')
