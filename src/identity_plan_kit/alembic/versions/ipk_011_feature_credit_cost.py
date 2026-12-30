"""Add features.credit_cost.

How many credits one use of a feature takes from the plan's ``credits`` limit.
NULL (every existing feature) means none, so nothing changes until a cost is set.
The check keeps a cost positive and off the ``credits`` feature itself.

Locks ``features`` while the constraint is checked against its rows. The downgrade
drops the column, so configured costs are lost.

Revision ID: ipk_011_feature_credit_cost
Revises: ipk_010_align_schema
Create Date: 2026-12-30 00:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'ipk_011_feature_credit_cost'
down_revision: Union[str, None] = 'ipk_010_align_schema'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade database schema."""
    op.add_column('features', sa.Column('credit_cost', sa.Integer(), nullable=True))
    op.create_check_constraint(
        op.f('ck_features_credit_cost'),
        'features',
        "credit_cost IS NULL OR (credit_cost > 0 AND code <> 'credits')",
    )


def downgrade() -> None:
    """Downgrade database schema."""
    op.drop_constraint(op.f('ck_features_credit_cost'), 'features', type_='check')
    op.drop_column('features', 'credit_cost')
