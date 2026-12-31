"""Subscriptions from assignment to expiry, through the public service and the HTTP guards."""

from __future__ import annotations

import asyncio
from datetime import date
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from identity_plan_kit import IdentityPlanKit
from identity_plan_kit.auth.domain.exceptions import UserNotFoundError
from identity_plan_kit.plans.domain.exceptions import (
    InvalidCustomLimitsError,
    InvalidPlanDatesError,
    PlanAuthorizationError,
    PlanNotFoundError,
    QuotaExceededError,
    UserPlanNotFoundError,
)
from identity_plan_kit.plans.models.plan import PlanModel
from identity_plan_kit.plans.models.plan_limit import PlanLimitModel
from identity_plan_kit.plans.models.user_plan import UserPlanModel

from .conftest import KitFactory
from .support import (
    FEATURE,
    FREE_LIMIT,
    PRO_LIMIT,
    Clock,
    World,
    bearer,
    browser,
    build_app,
    days,
    seed,
    today,
)

# PlanExpiredError and UserPlanNotFoundError declare 402; the kit's handlers answer 403 and 404.
NO_PLAN = {402, 403, 404}


class TestExpiry:
    async def test_last_paid_day_works_and_the_next_day_does_not(
        self, kit: IdentityPlanKit, world: World, clock: Clock
    ) -> None:
        clock.set("2030-06-10T09:00:00")
        user_id = await world.user("pro", ends_at=clock.today + days(20))
        headers = bearer(user_id)

        async with browser(build_app(kit)) as client:
            clock.set("2030-06-30T23:59:59")
            assert (await client.get("/pro", headers=headers)).status_code == 200
            assert (await client.post("/generate", headers=headers)).status_code == 200

            # The plan is still in the cache when midnight passes.
            clock.set("2030-07-01T00:00:00")
            assert await kit.user_plan_cache.get(user_id) is not None
            assert (await client.post("/generate", headers=headers)).status_code in NO_PLAN
            assert (await client.get("/pro", headers=headers)).status_code in NO_PLAN
            profile = (await client.get("/auth/profile", headers=headers)).json()
            assert profile["data"]["plan"] is None

        assert await world.total_usage(user_id) == 1

    async def test_every_read_path_agrees_that_the_plan_ended(
        self, kit: IdentityPlanKit, world: World, clock: Clock
    ) -> None:
        clock.set("2030-06-10T09:00:00")
        user_id = await world.user("pro", ends_at=clock.today)
        assert await kit.plan_service.check_feature_access(user_id, FEATURE) is True

        clock.set("2030-06-11T00:00:00")
        assert await kit.plan_service.check_feature_access(user_id, FEATURE) is False
        assert await kit.plan_service.get_user_plan_or_none(user_id) is None
        assert await kit.plan_service.get_user_plan_with_details(user_id) is None
        with pytest.raises(UserPlanNotFoundError):
            await kit.plan_service.get_user_plan(user_id)
        for operation in (
            kit.plan_service.extend_plan(user_id, clock.today + days(30)),
            kit.plan_service.update_plan_limits(user_id, {FEATURE: 5}),
            kit.plan_service.reset_usage(user_id),
            kit.plan_service.release_quota(user_id, FEATURE),
        ):
            with pytest.raises(UserPlanNotFoundError):
                await operation
        assert await kit.plan_service.cancel_plan(user_id) is False
        assert await kit.plan_service.resume_plan(user_id) is False

    async def test_a_plan_with_a_future_start_begins_on_that_day(
        self, kit: IdentityPlanKit, world: World, clock: Clock
    ) -> None:
        clock.set("2030-06-10T09:00:00")
        user_id = await world.user("free", ends_at=clock.today + days(4))
        await kit.plan_service.assign_plan(
            user_id,
            "pro",
            started_at=clock.today + days(5),
            ends_at=clock.today + days(30),
            expire_current=False,
        )
        assert (await kit.plan_service.get_user_plan(user_id)).plan_code == "free"

        clock.set("2030-06-15T00:00:00")
        assert (await kit.plan_service.get_user_plan(user_id)).plan_code == "pro"


class TestCancelAndResume:
    async def test_scheduled_cancellation_keeps_access_until_the_paid_date(
        self, kit: IdentityPlanKit, world: World, clock: Clock
    ) -> None:
        clock.set("2030-06-10T09:00:00")
        user_id = await world.user("pro", ends_at=clock.today + days(5))
        assert await kit.plan_service.cancel_plan(user_id) is True
        # A repeated webhook changes nothing.
        cancelled_at = (await world.user_plans(user_id))[0].cancelled_at
        assert await kit.plan_service.cancel_plan(user_id) is False
        assert (await world.user_plans(user_id))[0].cancelled_at == cancelled_at

        clock.set("2030-06-15T23:59:59")
        usage = await kit.plan_service.check_and_consume_quota(user_id, FEATURE)
        assert usage.used == 1

        clock.set("2030-06-16T00:00:00")
        assert await kit.plan_service.check_feature_access(user_id, FEATURE) is False
        assert await kit.plan_service.resume_plan(user_id) is False

    async def test_immediate_cancellation_beats_a_warm_cache(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id = await world.user("pro", ends_at=today() + days(30))
        async with browser(build_app(kit)) as client:
            assert (await client.get("/pro", headers=bearer(user_id))).status_code == 200
            assert await kit.plan_service.cancel_plan(user_id, immediate=True) is True
            assert (await client.get("/pro", headers=bearer(user_id))).status_code in NO_PLAN
        assert await kit.plan_service.resume_plan(user_id) is False

    async def test_scheduled_then_immediate_keeps_the_first_cancellation_time(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id = await world.user("pro", ends_at=today() + days(30))
        await kit.plan_service.cancel_plan(user_id)
        first = (await world.user_plans(user_id))[0].cancelled_at
        assert await kit.plan_service.cancel_plan(user_id, immediate=True) is True
        row = (await world.user_plans(user_id))[0]
        assert row.cancelled_at == first
        assert row.ends_at < today()


class TestRenewalAndPlanChange:
    async def test_renewal_keeps_the_row_the_usage_and_the_custom_limits(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id = await world.user("pro", ends_at=today() + days(1))
        plan_id = (await world.user_plans(user_id))[0].id
        await kit.plan_service.update_plan_limits(user_id, {FEATURE: 7})
        await kit.plan_service.check_and_consume_quota(user_id, FEATURE, amount=5)

        for _ in range(2):  # the payment provider delivers the renewal twice
            renewed = await kit.plan_service.extend_plan(user_id, today() + days(31))
            assert (renewed.id, renewed.ends_at) == (plan_id, today() + days(31))

        usage = await kit.plan_service.get_usage_info(user_id, FEATURE)
        assert (usage.used, usage.limit, usage.remaining) == (5, 7, 2)

    async def test_upgrade_and_downgrade_apply_to_the_next_request(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id = await world.user("free")
        for _ in range(FREE_LIMIT):
            await kit.plan_service.check_and_consume_quota(user_id, FEATURE)
        with pytest.raises(QuotaExceededError):
            await kit.plan_service.check_and_consume_quota(user_id, FEATURE)

        await kit.plan_service.assign_plan(user_id, "pro", ends_at=today() + days(30))
        usage = await kit.plan_service.check_and_consume_quota(user_id, FEATURE, amount=10)
        assert (usage.used, usage.limit) == (10, PRO_LIMIT)

        await kit.plan_service.assign_plan(user_id, "free")
        usage = await kit.plan_service.check_and_consume_quota(user_id, FEATURE)
        assert (usage.used, usage.limit) == (1, FREE_LIMIT)
        assert sum(row.ends_at >= today() for row in await world.user_plans(user_id)) == 1

    async def test_a_refused_change_leaves_the_current_plan_alone(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id = await world.user("pro", ends_at=today() + days(30))
        before = await kit.plan_service.get_user_plan(user_id)

        with pytest.raises(PlanNotFoundError):
            await kit.plan_service.assign_plan(user_id, "no-such-plan")
        with pytest.raises(InvalidPlanDatesError):
            await kit.plan_service.assign_plan(
                user_id, "free", started_at=today(), ends_at=today() - days(1)
            )
        for bad in ({FEATURE: -2}, {FEATURE: "10"}, {FEATURE: None}):
            with pytest.raises(InvalidCustomLimitsError):
                await kit.plan_service.update_plan_limits(user_id, bad)  # type: ignore[arg-type]

        assert await kit.plan_service.get_user_plan(user_id) == before
        assert len(await world.user_plans(user_id)) == 1

    async def test_assigning_a_plan_to_an_unknown_user_names_the_user(
        self,
        kit: IdentityPlanKit,
        world: World,  # noqa: ARG002 - seeds the plans
    ) -> None:
        with pytest.raises(UserNotFoundError):
            await kit.plan_service.assign_plan(uuid4(), "pro")

    async def test_assigning_a_plan_replaces_every_overlapping_plan(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id = await world.user("free", ends_at=today() + days(60))
        await kit.plan_service.assign_plan(
            user_id, "free", ends_at=today() + days(90), expire_current=False
        )
        await kit.plan_service.assign_plan(user_id, "pro", ends_at=today() + days(30))
        assert (await kit.plan_service.get_user_plan(user_id)).plan_code == "pro"

    async def test_concurrent_webhooks_leave_one_consistent_plan(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        """Renewal, limit change, cancellation and upgrades arrive together."""
        service = kit.plan_service
        for _ in range(5):
            user_id = await world.user("free", ends_at=today() + days(30))
            results = await asyncio.gather(
                service.assign_plan(user_id, "pro", ends_at=today() + days(30)),
                service.assign_plan(user_id, "pro", ends_at=today() + days(30)),
                service.extend_plan(user_id, today() + days(60)),
                service.update_plan_limits(user_id, {FEATURE: 50}),
                service.cancel_plan(user_id),
                service.check_and_consume_quota(user_id, FEATURE),
                return_exceptions=True,
            )
            # Losing a race may look like "no active plan"; nothing else may surface.
            errors = [result for result in results if isinstance(result, BaseException)]
            assert all(isinstance(error, UserPlanNotFoundError) for error in errors), errors
            active = [row for row in await world.user_plans(user_id) if row.ends_at >= today()]
            assert len(active) == 1
            assert (await service.get_user_plan(user_id)).id == active[0].id


class TestCustomLimits:
    async def test_zero_blocks_and_minus_one_is_unlimited(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id = await world.user("free")
        await kit.plan_service.update_plan_limits(user_id, {FEATURE: 0})
        with pytest.raises(QuotaExceededError):
            await kit.plan_service.check_and_consume_quota(user_id, FEATURE)

        await kit.plan_service.update_plan_limits(user_id, {FEATURE: -1})
        usage = await kit.plan_service.check_and_consume_quota(user_id, FEATURE, amount=10_000)
        assert (usage.limit, usage.remaining) == (-1, -1)

    async def test_lowering_a_limit_below_the_usage_reports_nothing_left(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        """-1 means unlimited, so an overdrawn quota must not report it."""
        user_id = await world.user("free")
        await kit.plan_service.check_and_consume_quota(user_id, FEATURE, amount=3)
        await kit.plan_service.update_plan_limits(user_id, {FEATURE: 2})
        with pytest.raises(QuotaExceededError):
            await kit.plan_service.check_and_consume_quota(user_id, FEATURE)
        usage = await kit.plan_service.get_usage_info(user_id, FEATURE)
        assert (usage.used, usage.limit, usage.remaining) == (3, 2, 0)


class TestChangePlan:
    async def test_usage_and_the_reset_day_carry_over(
        self, kit: IdentityPlanKit, world: World, clock: Clock
    ) -> None:
        big = PlanModel(code="big", name="Big")
        await world.add(big)
        await world.add(
            PlanLimitModel(
                plan_id=big.id, feature_id=world.feature_id, feature_limit=500, period="monthly"
            )
        )
        service = kit.plan_service
        clock.set("2030-01-17T12:00:00")
        user_id = await world.user("pro")
        await service.check_and_consume_quota(user_id, FEATURE, amount=80)
        before = await service.get_user_plan(user_id)

        clock.set("2030-02-05T12:00:00")
        changed = await service.change_plan(user_id, "big")

        assert (changed.id, changed.plan_code) == (before.id, "big")
        assert (changed.started_at, changed.ends_at) == (before.started_at, before.ends_at)
        assert await service.get_user_plan(user_id) == changed
        usage = await service.get_usage_info(user_id, FEATURE)
        assert (usage.used, usage.limit, usage.remaining) == (80, 500, 420)
        assert usage.resets_on == date(2030, 2, 17)

        await service.check_and_consume_quota(user_id, FEATURE, amount=100)
        await service.change_plan(user_id, "pro")
        usage = await service.get_usage_info(user_id, FEATURE)
        assert (usage.used, usage.limit, usage.remaining) == (180, PRO_LIMIT, 0)
        with pytest.raises(QuotaExceededError):
            await service.check_and_consume_quota(user_id, FEATURE)
        assert len(await world.user_plans(user_id)) == 1

        clock.set("2030-02-17T00:00:00")
        assert (await service.check_and_consume_quota(user_id, FEATURE)).used == 1

    async def test_clears_a_scheduled_cancellation_and_custom_limits(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        service = kit.plan_service
        user_id = await world.user("free")
        await service.update_plan_limits(user_id, {FEATURE: 7})
        await service.cancel_plan(user_id)
        ends_at = today() + days(30)

        changed = await service.change_plan(user_id, "pro", ends_at=ends_at)

        assert (changed.custom_limits, changed.ends_at) == ({}, ends_at)
        row = (await world.user_plans(user_id))[0]
        assert (row.is_cancelled, row.cancelled_at, row.custom_limits) == (False, None, {})
        assert (row.plan_id, row.ends_at) == (world.plans["pro"], ends_at)
        kept = await service.change_plan(user_id, "pro", custom_limits={FEATURE: 9})
        assert (kept.custom_limits, kept.ends_at) == ({FEATURE: 9}, ends_at)

    async def test_refuses_what_it_cannot_do(self, kit: IdentityPlanKit, world: World) -> None:
        service = kit.plan_service
        user_id = await world.user("free")
        with pytest.raises(PlanNotFoundError):
            await service.change_plan(user_id, "no-such-plan")
        with pytest.raises(InvalidPlanDatesError):
            await service.change_plan(user_id, "pro", ends_at=today() - days(1))
        with pytest.raises(InvalidCustomLimitsError):
            await service.change_plan(user_id, "pro", custom_limits={FEATURE: -2})
        with pytest.raises(UserPlanNotFoundError):
            await service.change_plan(await world.user(), "pro")
        assert (await service.get_user_plan(user_id)).plan_code == "free"

    async def test_in_the_callers_transaction(self, kit: IdentityPlanKit, world: World) -> None:
        service = kit.plan_service
        user_id = await world.user("free")
        await service.check_and_consume_quota(user_id, FEATURE)  # warms the cache

        async with kit.session_factory() as session:
            await service.change_plan(user_id, "pro", session=session)
            assert (await service.get_user_plan(user_id, session=session)).plan_code == "pro"
            await session.rollback()
        # From the database: the cached plan would hide a wrong commit.
        assert (await world.user_plans(user_id))[0].plan_id == world.plans["free"]

        async with kit.session_factory() as session, session.begin():
            await service.change_plan(user_id, "pro", session=session)
        await service.invalidate_user_plan_cache(user_id)
        assert (await service.get_usage_info(user_id, FEATURE)).limit == PRO_LIMIT

    async def test_keeps_a_renewal_committed_after_the_caller_read_the_plan(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        service = kit.plan_service
        user_id = await world.user("free", ends_at=today() + days(10))
        renewed = today() + days(40)

        async with kit.session_factory() as session, session.begin():
            mine = select(UserPlanModel).where(UserPlanModel.user_id == user_id)
            # Stays in the session's identity map, with its plan loaded.
            held = await session.scalar(mine.options(selectinload(UserPlanModel.plan)))
            await service.extend_plan(user_id, renewed)
            changed = await service.change_plan(user_id, "pro", session=session)

        assert held is not None
        assert changed.ends_at == renewed
        assert (await world.user_plans(user_id))[0].ends_at == renewed

    async def test_keeps_custom_limits_committed_after_the_caller_read_the_plan(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        service = kit.plan_service
        user_id = await world.user("free")

        async with kit.session_factory() as session, session.begin():
            mine = select(UserPlanModel).where(UserPlanModel.user_id == user_id)
            held = await session.scalar(mine)
            await service.update_plan_limits(user_id, {FEATURE: 7})
            await service.update_plan_limits(user_id, {"other": 1}, session=session)

        assert held is not None
        assert (await world.user_plans(user_id))[0].custom_limits == {FEATURE: 7, "other": 1}

    async def test_leaves_a_plan_the_caller_holds_with_its_limits(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        service = kit.plan_service
        user_id = await world.user("free")

        async with kit.session_factory() as session, session.begin():
            held = await session.scalar(
                select(PlanModel)
                .where(PlanModel.code == "free")
                .options(
                    selectinload(PlanModel.permissions),
                    selectinload(PlanModel.limits).selectinload(PlanLimitModel.feature),
                )
            )
            await service.extend_plan(user_id, today() + days(3), session=session)
            assert held is not None
            assert len(held.limits) == 1
            usage = await service.check_and_consume_quota(user_id, FEATURE, session=session)

        assert usage.used == 1

    @pytest.mark.parametrize("call", ["resume_plan", "cancel_plan"])
    async def test_cancel_and_resume_see_what_was_committed_meanwhile(
        self, kit: IdentityPlanKit, world: World, call: str
    ) -> None:
        service = kit.plan_service
        user_id = await world.user("free")
        # What the caller's session reads, then what another request commits.
        if call == "cancel_plan":
            await service.cancel_plan(user_id)
        meanwhile = service.resume_plan if call == "cancel_plan" else service.cancel_plan

        async with kit.session_factory() as session, session.begin():
            mine = select(UserPlanModel).where(UserPlanModel.user_id == user_id)
            held = await session.scalar(mine.options(selectinload(UserPlanModel.plan)))
            await meanwhile(user_id)
            done = await getattr(service, call)(user_id, session=session)
            assert held is not None
            assert held.plan is not None

        assert done is True
        row = (await world.user_plans(user_id))[0]
        assert row.is_cancelled is (call == "cancel_plan")


class TestCallerOwnedTransaction:
    async def test_rollback_undoes_the_change_and_the_cache_never_saw_it(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id = await world.user("free")
        await kit.plan_service.get_user_plan_with_details(user_id)  # warm

        async with kit.session_factory() as session:
            await kit.plan_service.assign_plan(user_id, "pro", session=session)
            seen = await kit.plan_service.get_user_plan(user_id, session=session)
            assert seen.plan_code == "pro"
            await session.rollback()

        details = await kit.plan_service.get_user_plan_with_details(user_id)
        assert details is not None
        assert details[1].code == "free"
        assert len(await world.user_plans(user_id)) == 1

    async def test_a_failed_assignment_keeps_the_callers_transaction_usable(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id = await world.user("free")
        async with kit.session_factory() as session, session.begin():
            with pytest.raises(PlanNotFoundError):
                await kit.plan_service.assign_plan(user_id, "no-such-plan", session=session)
            await kit.plan_service.assign_plan(user_id, "pro", session=session)
        await kit.plan_service.invalidate_user_plan_cache(user_id)
        assert (await kit.plan_service.get_user_plan(user_id)).plan_code == "pro"


async def test_the_authorization_callback_guards_every_write(start_kit: KitFactory) -> None:
    kit = await start_kit()
    world = await seed(kit)
    user_id = await world.user("free")
    asked: list[str] = []

    async def deny(operation: str, target: UUID, _context: object) -> bool:
        assert target == user_id
        asked.append(operation)
        return False

    kit.plan_service._authorization_callback = deny
    before = await kit.plan_service.get_user_plan(user_id)
    service = kit.plan_service
    for operation in (
        service.assign_plan(user_id, "pro"),
        service.change_plan(user_id, "pro"),
        service.cancel_plan(user_id, immediate=True),
        service.resume_plan(user_id),
        service.extend_plan(user_id, today() + days(400)),
        service.update_plan_limits(user_id, {FEATURE: -1}),
        service.reset_usage(user_id),
    ):
        with pytest.raises(PlanAuthorizationError):
            await operation
    assert asked == [
        "assign_plan",
        "change_plan",
        "cancel_plan",
        "resume_plan",
        "extend_plan",
        "update_plan_limits",
        "reset_usage",
    ]
    assert await kit.plan_service.get_user_plan(user_id) == before
