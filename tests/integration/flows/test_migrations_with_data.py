"""Upgrading a database that customers already use: rows survive and the service still works.

``tests/integration/test_migrations.py`` compares empty schemas; here every table has rows.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, pool, select, text

from identity_plan_kit import IdentityPlanKit
from identity_plan_kit.auth.models.user import UserModel
from identity_plan_kit.plans.models.plan import PlanModel
from identity_plan_kit.rbac.models.role import RoleModel

from .conftest import KitFactory, make_config, run_alembic

USER, PLAN_ROW, FEATURE_ID = uuid4(), uuid4(), uuid4()


def _fill_first_release(sync_url: str) -> None:
    """Rows as 1.0 wrote them: only columns of ``ipk_001``, NULL custom limits included."""
    now = datetime.now(UTC)
    values = {
        "user": USER,
        "user_plan": PLAN_ROW,
        "feature": FEATURE_ID,
        "permission": uuid4(),
        "now": now,
        "today": now.date(),
        "ends": now.date() + timedelta(days=30),
        "expires": now + timedelta(days=30),
        "month_start": now.date().replace(day=1),
    }
    statements = [
        "INSERT INTO users (id, email, role_id) "
        "SELECT :user, 'old.customer@example.com', id FROM roles WHERE code = 'user'",
        "INSERT INTO user_providers (id, code, user_id, external_user_id) "
        "VALUES (gen_random_uuid(), 'google', :user, 'google-old')",
        "INSERT INTO refresh_tokens (id, user_id, token_hash, expires_at) "
        "VALUES (gen_random_uuid(), :user, 'old-hash', :expires)",
        "INSERT INTO permissions (id, code, type) VALUES (:permission, 'reports:read', 'role')",
        "INSERT INTO role_permissions (id, role_id, permission_id) "
        "SELECT gen_random_uuid(), id, :permission FROM roles WHERE code = 'user'",
        "INSERT INTO features (id, code, name) VALUES (:feature, 'api_calls', 'API calls')",
        "INSERT INTO plan_limits (id, plan_id, feature_id, feature_limit, period) "
        "SELECT gen_random_uuid(), id, :feature, 10, 'daily' FROM plans WHERE code = 'pro'",
        "INSERT INTO user_plans (id, user_id, plan_id, started_at, ends_at) "
        "SELECT :user_plan, :user, id, :month_start, :ends FROM plans WHERE code = 'pro'",
        "INSERT INTO feature_usage "
        "(id, user_plan_id, feature_id, feature_usage, start_period, end_period) "
        "VALUES (gen_random_uuid(), :user_plan, :feature, 4, :today, :today)",
    ]
    engine = create_engine(sync_url, poolclass=pool.NullPool)
    with engine.begin() as conn:
        for statement in statements:
            names = {name for name in values if f":{name}" in statement}
            conn.execute(text(statement), {name: values[name] for name in names})
    engine.dispose()


def _upgrade(sync_url: str, target: str = "heads", direction: str = "upgrade") -> None:
    result = run_alembic(sync_url, direction, target)
    assert result.returncode == 0, result.stderr[-3000:]


async def _assert_customer_intact(kit: IdentityPlanKit) -> None:
    async with kit.session_factory() as session:
        user = await session.scalar(select(UserModel).where(UserModel.id == USER))
    assert user is not None
    assert (user.display_name, user.is_active) == ("old.customer", True)
    assert user.created_at is not None

    permissions = await kit.rbac_service.get_user_permissions(USER, user.role_id)
    assert permissions == {"reports:read"}
    usage = await kit.plan_service.check_and_consume_quota(USER, "api_calls")
    assert (usage.used, usage.limit, usage.remaining) == (5, 10, 5)
    # custom_limits was NULL before 010.
    updated = await kit.plan_service.update_plan_limits(USER, {"api_calls": 20})
    assert updated.id == PLAN_ROW


async def test_a_customer_from_the_first_release_survives_the_upgrade(
    empty_db_url: str, start_kit: KitFactory
) -> None:
    _upgrade(empty_db_url, "ipk_001_initial")
    _fill_first_release(empty_db_url)
    _upgrade(empty_db_url)
    await _assert_customer_intact(await start_kit(db_url=empty_db_url))


async def test_rolling_the_last_release_back_and_forward_keeps_the_rows(
    empty_db_url: str, start_kit: KitFactory
) -> None:
    _upgrade(empty_db_url, "ipk_001_initial")
    _fill_first_release(empty_db_url)
    _upgrade(empty_db_url)
    _upgrade(empty_db_url, "ipk_009_token_family_id", "downgrade")
    _upgrade(empty_db_url)
    await _assert_customer_intact(await start_kit(db_url=empty_db_url))


async def test_replicas_migrating_an_empty_database_together(empty_db_url: str) -> None:
    """Two containers start `ipk db upgrade` at once: at least one finishes, none corrupts."""
    first, second = await asyncio.gather(
        *(asyncio.to_thread(run_alembic, empty_db_url, "upgrade", "heads") for _ in range(2))
    )
    assert 0 in (first.returncode, second.returncode)
    _upgrade(empty_db_url)
    check = run_alembic(empty_db_url, "check")
    assert check.returncode == 0, check.stderr[-3000:]


async def test_deleting_a_user_and_protecting_a_plan_after_the_upgrade(
    empty_db_url: str, start_kit: KitFactory
) -> None:
    from sqlalchemy.exc import IntegrityError

    _upgrade(empty_db_url, "ipk_001_initial")
    _fill_first_release(empty_db_url)
    _upgrade(empty_db_url)
    kit = await start_kit(db_url=empty_db_url)
    async with kit.session_factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(text("DELETE FROM plans WHERE code = 'pro'"))
    async with kit.session_factory() as session, session.begin():
        await session.execute(text("DELETE FROM users WHERE id = :id"), {"id": USER})
        for table in ("user_plans", "feature_usage", "refresh_tokens", "user_providers"):
            count = await session.scalar(text(f"SELECT count(*) FROM {table}"))  # noqa: S608
            assert count == 0, table


async def test_replicas_starting_together_seed_one_set_of_defaults(db_url: str) -> None:
    kits = [IdentityPlanKit(make_config(db_url)) for _ in range(4)]
    await asyncio.gather(*(kit._db_manager.init(kit.config) for kit in kits if kit._db_manager))
    for kit in kits:
        assert kit._db_manager is not None
        kit._session_factory = kit._db_manager.session_factory
    try:
        await asyncio.gather(*(kit._seed_required_defaults() for kit in kits))
        async with kits[0].session_factory() as session:
            roles = (await session.scalars(select(RoleModel.code))).all()
            plans = await session.scalar(select(func.count()).select_from(PlanModel))
        assert sorted(roles) == ["admin", "user"]
        assert plans == 2
    finally:
        for kit in kits:
            assert kit._db_manager is not None
            await kit._db_manager.close()


async def test_duplicate_plan_limits_stop_the_upgrade_until_one_is_deleted(
    empty_db_url: str,
) -> None:
    """Before 010 nothing prevented two limits for one plan and feature. Which one is right is the
    operator's call, so the upgrade names the pair, changes nothing and works after the fix."""
    _upgrade(empty_db_url, "ipk_001_initial")
    _fill_first_release(empty_db_url)
    engine = create_engine(empty_db_url, poolclass=pool.NullPool)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO plan_limits (id, plan_id, feature_id, feature_limit, period) "
                "SELECT gen_random_uuid(), plan_id, feature_id, 99, period FROM plan_limits"
            )
        )
    result = run_alembic(empty_db_url, "upgrade", "heads")
    assert result.returncode != 0
    assert "uq_plan_feature_limit" in result.stderr
    assert str(FEATURE_ID) in result.stderr
    with engine.begin() as conn:
        assert conn.execute(text("SELECT count(*) FROM plan_limits")).scalar() == 2
        conn.execute(text("DELETE FROM plan_limits WHERE feature_limit = 99"))
    engine.dispose()
    _upgrade(empty_db_url)
