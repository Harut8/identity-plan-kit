"""Credit costs, a usage counter per period and a plan's paid date.

``features.credit_cost``: how many credits one use of a feature takes from the
plan's ``credits`` limit. NULL (every existing feature) means none, so nothing
changes until a cost is set. The check keeps a cost positive and off the
``credits`` feature itself.

``end_period`` joins the usage counter's unique key. A daily and a monthly
period can start on the same day. They shared one row, so switching a user
between plans with different periods on that day started the counter over. The
constraint keeps its name, so the previous version's upserts still work. Its
index replaces ix_feature_usage_period_lookup, which covered the same columns.

``user_plans.paid_until``: the end of the paid time, when a plan stays open
longer than what was paid for (a grace period): monthly limits don't start over
from that date on. NULL (every existing row) means the same as ``ends_at``.

One transaction. It takes the tables in the order a charge reads them
(``user_plans``, ``features``, ``feature_usage``), so a running charge waits
instead of deadlocking.

The downgrade drops the two columns, so configured costs and paid dates are
lost, and keeps one counter, the longer period's, where two start on the same
day.

Revision ID: ipk_011_credits_and_periods
Revises: ipk_010_align_schema
Create Date: 2026-12-31 00:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'ipk_011_credits_and_periods'
down_revision: Union[str, None] = 'ipk_010_align_schema'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NAME = 'uq_usage_plan_feature_period'
_LOOKUP = 'ix_feature_usage_period_lookup'
_COLUMNS = ['user_plan_id', 'feature_id', 'start_period', 'end_period']


def upgrade() -> None:
    """Upgrade database schema."""
    op.add_column('user_plans', sa.Column('paid_until', sa.Date(), nullable=True))

    op.add_column('features', sa.Column('credit_cost', sa.Integer(), nullable=True))
    op.create_check_constraint(
        op.f('ck_features_credit_cost'),
        'features',
        "credit_cost IS NULL OR (credit_cost > 0 AND code <> 'credits')",
    )

    op.drop_constraint(_NAME, 'feature_usage', type_='unique')
    op.create_unique_constraint(_NAME, 'feature_usage', _COLUMNS)
    op.drop_index(_LOOKUP, table_name='feature_usage')


def downgrade() -> None:
    """Downgrade database schema."""
    op.drop_column('user_plans', 'paid_until')

    op.drop_constraint(op.f('ck_features_credit_cost'), 'features', type_='check')
    op.drop_column('features', 'credit_cost')

    op.create_index(_LOOKUP, 'feature_usage', _COLUMNS, unique=False)
    op.execute(
        "DELETE FROM feature_usage AS short USING feature_usage AS long "
        "WHERE short.user_plan_id = long.user_plan_id AND short.feature_id = long.feature_id "
        "AND short.start_period = long.start_period AND short.end_period < long.end_period"
    )
    op.drop_constraint(_NAME, 'feature_usage', type_='unique')
    op.create_unique_constraint(_NAME, 'feature_usage', _COLUMNS[:3])
