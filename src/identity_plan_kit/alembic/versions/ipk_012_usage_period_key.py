"""Make end_period part of the usage counter's unique key.

A daily and a monthly period can start on the same day. They shared one row, so
switching a user between plans with different periods on that day started the
counter over. Each period now has its own row.

The constraint keeps its name, so the previous version's upserts still work. Its
index replaces ix_feature_usage_period_lookup, which covered the same columns.

Locks ``feature_usage`` while the index builds. The downgrade keeps one counter,
the longer period's, where two start on the same day.

Revision ID: ipk_012_usage_period_key
Revises: ipk_011_feature_credit_cost
Create Date: 2026-12-30 00:00:01.000000+00:00

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'ipk_012_usage_period_key'
down_revision: Union[str, None] = 'ipk_011_feature_credit_cost'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NAME = 'uq_usage_plan_feature_period'
_LOOKUP = 'ix_feature_usage_period_lookup'
_COLUMNS = ['user_plan_id', 'feature_id', 'start_period', 'end_period']


def upgrade() -> None:
    """Upgrade database schema."""
    op.drop_constraint(_NAME, 'feature_usage', type_='unique')
    op.create_unique_constraint(_NAME, 'feature_usage', _COLUMNS)
    op.drop_index(_LOOKUP, table_name='feature_usage')


def downgrade() -> None:
    """Downgrade database schema."""
    op.create_index(_LOOKUP, 'feature_usage', _COLUMNS, unique=False)
    op.execute(
        "DELETE FROM feature_usage AS short USING feature_usage AS long "
        "WHERE short.user_plan_id = long.user_plan_id AND short.feature_id = long.feature_id "
        "AND short.start_period = long.start_period AND short.end_period < long.end_period"
    )
    op.drop_constraint(_NAME, 'feature_usage', type_='unique')
    op.create_unique_constraint(_NAME, 'feature_usage', _COLUMNS[:3])
