"""resume_plan undoes a scheduled cancellation on the same plan row, keeping its usage."""

from datetime import date, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from identity_plan_kit.plans.models.user_plan import UserPlanModel
from identity_plan_kit.plans.services.plan_service import PlanService
from tests.integration.test_concurrent_service_races import (
    create_service_test_infrastructure,
    create_test_config,
)

pytest.importorskip("testcontainers")


async def _service(db_engine: AsyncEngine, database_url: str, suffix: str):
    session_factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as setup_session:
        async with setup_session.begin():
            user_id, _, pro_code, feature_code = await create_service_test_infrastructure(
                setup_session, f"{suffix}_{id(db_engine)}"
            )
    service = PlanService(
        config=create_test_config(database_url),
        session_factory=session_factory,
        plan_cache_ttl_seconds=0,
        user_plan_cache_ttl_seconds=0,
    )
    return service, session_factory, user_id, pro_code, feature_code


async def test_resume_keeps_the_same_plan_row_and_its_usage(
    db_engine: AsyncEngine, database_url: str
) -> None:
    service, session_factory, user_id, pro_code, feature_code = await _service(
        db_engine, database_url, "resume"
    )
    ends_at = date.today() + timedelta(days=30)
    assigned = await service.assign_plan(user_id=user_id, plan_code=pro_code, ends_at=ends_at)
    await service.check_and_consume_quota(user_id=user_id, feature_code=feature_code, amount=7)

    assert await service.cancel_plan(user_id) is True
    assert await service.resume_plan(user_id) is True

    async with session_factory() as session:
        rows = (await session.execute(select(UserPlanModel).where(UserPlanModel.user_id == user_id))).scalars().all()
    assert [(row.id, row.is_cancelled, row.cancelled_at, row.ends_at) for row in rows] == [
        (assigned.id, False, None, ends_at)
    ]
    usage = await service.get_usage_info(user_id=user_id, feature_code=feature_code)
    assert usage.used == 7


async def test_resume_without_a_cancellation_does_nothing(
    db_engine: AsyncEngine, database_url: str
) -> None:
    service, _, user_id, pro_code, _ = await _service(db_engine, database_url, "resume_noop")
    assert await service.resume_plan(user_id) is False  # no plan at all
    await service.assign_plan(user_id=user_id, plan_code=pro_code)
    assert await service.resume_plan(user_id) is False  # active, not cancelled
