"""Align the schema with the models.

Migrations 001-009 left the database different from what the models declare, so an
app that ran `ipk db upgrade` got a weaker schema than one built from the models:

- Foreign keys gain the models' ON DELETE rules: deleting a plan, feature, role or
  permission removes its links (CASCADE); deleting a user removes their plans (CASCADE);
  a plan that users are on can't be deleted (RESTRICT).
- Indexes the models declare are added (foreign-key columns, user_providers.user_id).
- Duplicate unique constraints are dropped where a unique index already enforces the
  same rule (users.email, roles.code), and the remaining ones take the models' names.
- user_plans.custom_limits becomes NOT NULL (NULLs become '{}' first).
- Server defaults the models don't declare are dropped; the app always sets these
  columns itself.

Takes short locks on IPK's tables while indexes build. `alembic check` against the
models is clean after it.

Revision ID: ipk_010_align_schema
Revises: ipk_009_token_family_id
Create Date: 2026-12-20 00:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'ipk_010_align_schema'
down_revision: Union[str, None] = 'ipk_009_token_family_id'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade database schema."""
    op.alter_column('feature_usage', 'feature_usage',
               existing_type=sa.BIGINT(),
               server_default=None,
               existing_nullable=False)
    op.create_index(op.f('ix_feature_usage_feature_id'), 'feature_usage', ['feature_id'], unique=False)
    op.create_index(op.f('ix_feature_usage_user_plan_id'), 'feature_usage', ['user_plan_id'], unique=False)
    op.drop_constraint(op.f('uq_features_code'), 'features', type_='unique')
    op.create_index(op.f('ix_features_code'), 'features', ['code'], unique=True)
    op.drop_constraint(op.f('uq_permissions_code'), 'permissions', type_='unique')
    op.create_index(op.f('ix_permissions_code'), 'permissions', ['code'], unique=True)
    op.create_index(op.f('ix_plan_limits_feature_id'), 'plan_limits', ['feature_id'], unique=False)
    op.create_unique_constraint('uq_plan_feature_limit', 'plan_limits', ['plan_id', 'feature_id'])
    op.drop_constraint(op.f('fk_plan_limits_plan_id_plans'), 'plan_limits', type_='foreignkey')
    op.drop_constraint(op.f('fk_plan_limits_feature_id_features'), 'plan_limits', type_='foreignkey')
    op.create_foreign_key(op.f('fk_plan_limits_feature_id_features'), 'plan_limits', 'features', ['feature_id'], ['id'], ondelete='CASCADE')
    op.create_foreign_key(op.f('fk_plan_limits_plan_id_plans'), 'plan_limits', 'plans', ['plan_id'], ['id'], ondelete='CASCADE')
    op.drop_constraint(op.f('uq_plan_permissions_plan_permission'), 'plan_permissions', type_='unique')
    op.create_index(op.f('ix_plan_permissions_permission_id'), 'plan_permissions', ['permission_id'], unique=False)
    op.create_unique_constraint('uq_plan_permission', 'plan_permissions', ['plan_id', 'permission_id'])
    op.drop_constraint(op.f('fk_plan_permissions_plan_id_plans'), 'plan_permissions', type_='foreignkey')
    op.drop_constraint(op.f('fk_plan_permissions_permission_id_permissions'), 'plan_permissions', type_='foreignkey')
    op.create_foreign_key(op.f('fk_plan_permissions_plan_id_plans'), 'plan_permissions', 'plans', ['plan_id'], ['id'], ondelete='CASCADE')
    op.create_foreign_key(op.f('fk_plan_permissions_permission_id_permissions'), 'plan_permissions', 'permissions', ['permission_id'], ['id'], ondelete='CASCADE')
    op.drop_constraint(op.f('uq_plans_code'), 'plans', type_='unique')
    op.create_index(op.f('ix_plans_code'), 'plans', ['code'], unique=True)
    op.drop_constraint(op.f('uq_role_permissions_role_permission'), 'role_permissions', type_='unique')
    op.create_index(op.f('ix_role_permissions_permission_id'), 'role_permissions', ['permission_id'], unique=False)
    op.create_unique_constraint('uq_role_permission', 'role_permissions', ['role_id', 'permission_id'])
    op.drop_constraint(op.f('fk_role_permissions_permission_id_permissions'), 'role_permissions', type_='foreignkey')
    op.drop_constraint(op.f('fk_role_permissions_role_id_roles'), 'role_permissions', type_='foreignkey')
    op.create_foreign_key(op.f('fk_role_permissions_role_id_roles'), 'role_permissions', 'roles', ['role_id'], ['id'], ondelete='CASCADE')
    op.create_foreign_key(op.f('fk_role_permissions_permission_id_permissions'), 'role_permissions', 'permissions', ['permission_id'], ['id'], ondelete='CASCADE')
    op.drop_constraint(op.f('uq_roles_code'), 'roles', type_='unique')
    op.execute("UPDATE user_plans SET custom_limits = '{}'::jsonb WHERE custom_limits IS NULL")
    op.alter_column('user_plans', 'custom_limits',
               existing_type=postgresql.JSONB(astext_type=sa.Text()),
               nullable=False)
    op.alter_column('user_plans', 'is_cancelled',
               existing_type=sa.BOOLEAN(),
               server_default=None,
               existing_nullable=False)
    op.create_index(op.f('ix_user_plans_plan_id'), 'user_plans', ['plan_id'], unique=False)
    op.drop_constraint(op.f('fk_user_plans_plan_id_plans'), 'user_plans', type_='foreignkey')
    op.drop_constraint(op.f('fk_user_plans_user_id_users'), 'user_plans', type_='foreignkey')
    op.create_foreign_key(op.f('fk_user_plans_user_id_users'), 'user_plans', 'users', ['user_id'], ['id'], ondelete='CASCADE')
    op.create_foreign_key(op.f('fk_user_plans_plan_id_plans'), 'user_plans', 'plans', ['plan_id'], ['id'], ondelete='RESTRICT')
    op.drop_index(op.f('ix_user_providers_external_id'), table_name='user_providers')
    op.create_index(op.f('ix_user_providers_external_user_id'), 'user_providers', ['external_user_id'], unique=False)
    op.create_index(op.f('ix_user_providers_user_id'), 'user_providers', ['user_id'], unique=False)
    op.alter_column('users', 'metadata',
               existing_type=postgresql.JSONB(astext_type=sa.Text()),
               server_default=None,
               existing_nullable=True)
    op.alter_column('users', 'is_active',
               existing_type=sa.BOOLEAN(),
               server_default=None,
               existing_nullable=False)
    op.alter_column('users', 'is_verified',
               existing_type=sa.BOOLEAN(),
               server_default=None,
               existing_nullable=False)
    op.drop_constraint(op.f('uq_users_email'), 'users', type_='unique')
    op.create_index(op.f('ix_users_role_id'), 'users', ['role_id'], unique=False)


def downgrade() -> None:
    """Downgrade database schema."""
    op.drop_index(op.f('ix_users_role_id'), table_name='users')
    op.create_unique_constraint(op.f('uq_users_email'), 'users', ['email'], postgresql_nulls_not_distinct=False)
    op.alter_column('users', 'is_verified',
               existing_type=sa.BOOLEAN(),
               server_default=sa.text('false'),
               existing_nullable=False)
    op.alter_column('users', 'is_active',
               existing_type=sa.BOOLEAN(),
               server_default=sa.text('true'),
               existing_nullable=False)
    op.alter_column('users', 'metadata',
               existing_type=postgresql.JSONB(astext_type=sa.Text()),
               server_default=sa.text("'{}'::jsonb"),
               existing_nullable=True)
    op.drop_index(op.f('ix_user_providers_user_id'), table_name='user_providers')
    op.drop_index(op.f('ix_user_providers_external_user_id'), table_name='user_providers')
    op.create_index(op.f('ix_user_providers_external_id'), 'user_providers', ['external_user_id'], unique=False)
    op.drop_constraint(op.f('fk_user_plans_plan_id_plans'), 'user_plans', type_='foreignkey')
    op.drop_constraint(op.f('fk_user_plans_user_id_users'), 'user_plans', type_='foreignkey')
    op.create_foreign_key(op.f('fk_user_plans_user_id_users'), 'user_plans', 'users', ['user_id'], ['id'])
    op.create_foreign_key(op.f('fk_user_plans_plan_id_plans'), 'user_plans', 'plans', ['plan_id'], ['id'])
    op.drop_index(op.f('ix_user_plans_plan_id'), table_name='user_plans')
    op.alter_column('user_plans', 'is_cancelled',
               existing_type=sa.BOOLEAN(),
               server_default=sa.text('false'),
               existing_nullable=False)
    op.alter_column('user_plans', 'custom_limits',
               existing_type=postgresql.JSONB(astext_type=sa.Text()),
               nullable=True)
    op.create_unique_constraint(op.f('uq_roles_code'), 'roles', ['code'], postgresql_nulls_not_distinct=False)
    op.drop_constraint(op.f('fk_role_permissions_permission_id_permissions'), 'role_permissions', type_='foreignkey')
    op.drop_constraint(op.f('fk_role_permissions_role_id_roles'), 'role_permissions', type_='foreignkey')
    op.create_foreign_key(op.f('fk_role_permissions_role_id_roles'), 'role_permissions', 'roles', ['role_id'], ['id'])
    op.create_foreign_key(op.f('fk_role_permissions_permission_id_permissions'), 'role_permissions', 'permissions', ['permission_id'], ['id'])
    op.drop_constraint('uq_role_permission', 'role_permissions', type_='unique')
    op.drop_index(op.f('ix_role_permissions_permission_id'), table_name='role_permissions')
    op.create_unique_constraint(op.f('uq_role_permissions_role_permission'), 'role_permissions', ['role_id', 'permission_id'], postgresql_nulls_not_distinct=False)
    op.drop_index(op.f('ix_plans_code'), table_name='plans')
    op.create_unique_constraint(op.f('uq_plans_code'), 'plans', ['code'], postgresql_nulls_not_distinct=False)
    op.drop_constraint(op.f('fk_plan_permissions_permission_id_permissions'), 'plan_permissions', type_='foreignkey')
    op.drop_constraint(op.f('fk_plan_permissions_plan_id_plans'), 'plan_permissions', type_='foreignkey')
    op.create_foreign_key(op.f('fk_plan_permissions_permission_id_permissions'), 'plan_permissions', 'permissions', ['permission_id'], ['id'])
    op.create_foreign_key(op.f('fk_plan_permissions_plan_id_plans'), 'plan_permissions', 'plans', ['plan_id'], ['id'])
    op.drop_constraint('uq_plan_permission', 'plan_permissions', type_='unique')
    op.drop_index(op.f('ix_plan_permissions_permission_id'), table_name='plan_permissions')
    op.create_unique_constraint(op.f('uq_plan_permissions_plan_permission'), 'plan_permissions', ['plan_id', 'permission_id'], postgresql_nulls_not_distinct=False)
    op.drop_constraint(op.f('fk_plan_limits_plan_id_plans'), 'plan_limits', type_='foreignkey')
    op.drop_constraint(op.f('fk_plan_limits_feature_id_features'), 'plan_limits', type_='foreignkey')
    op.create_foreign_key(op.f('fk_plan_limits_feature_id_features'), 'plan_limits', 'features', ['feature_id'], ['id'])
    op.create_foreign_key(op.f('fk_plan_limits_plan_id_plans'), 'plan_limits', 'plans', ['plan_id'], ['id'])
    op.drop_constraint('uq_plan_feature_limit', 'plan_limits', type_='unique')
    op.drop_index(op.f('ix_plan_limits_feature_id'), table_name='plan_limits')
    op.drop_index(op.f('ix_permissions_code'), table_name='permissions')
    op.create_unique_constraint(op.f('uq_permissions_code'), 'permissions', ['code'], postgresql_nulls_not_distinct=False)
    op.drop_index(op.f('ix_features_code'), table_name='features')
    op.create_unique_constraint(op.f('uq_features_code'), 'features', ['code'], postgresql_nulls_not_distinct=False)
    op.drop_index(op.f('ix_feature_usage_user_plan_id'), table_name='feature_usage')
    op.drop_index(op.f('ix_feature_usage_feature_id'), table_name='feature_usage')
    op.alter_column('feature_usage', 'feature_usage',
               existing_type=sa.BIGINT(),
               server_default=sa.text("'0'::bigint"),
               existing_nullable=False)
