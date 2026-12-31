"""Credits: features with a ``credit_cost`` share the plan's ``credits`` limit.

Runs on a database built by IPK's migrations, with the fixtures of the flow tests.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import select, update

pytest.importorskip("testcontainers")

from identity_plan_kit import IdentityPlanKit
from identity_plan_kit.auth.dependencies import CurrentUser
from identity_plan_kit.plans import (
    CREDITS_FEATURE_CODE,
    FeatureNotAvailableError,
    InvalidPlanDatesError,
    QuotaExceededError,
    feature_usage,
)
from identity_plan_kit.plans.models.feature import FeatureModel
from identity_plan_kit.plans.models.feature_usage import FeatureUsageModel
from identity_plan_kit.plans.models.plan import PlanModel
from identity_plan_kit.plans.models.plan_limit import PlanLimitModel
from identity_plan_kit.plans.models.user_plan import UserPlanModel
from identity_plan_kit.plans.repositories.usage_repo import UsageRepository
from identity_plan_kit.shared.exceptions import ValidationError

# Imported fixtures: every test gets its own migrated database and a started kit.
from tests.integration.flows.conftest import (  # noqa: F401
    clock,
    db_url,
    kit,
    migrated_template,
    pg_server,
    start_kit,
    world,
)
from tests.integration.flows.support import Clock, World, bearer, browser

POOL = 100
EXPORT_COST = 5
RENDER_COST = 16
CREDITS = CREDITS_FEATURE_CODE


@pytest.fixture
async def shop(world: World) -> World:
    """Pro: 100 credits a month, spent by ``export`` (5, capped at 10) and ``render`` (16).

    Free has ``export`` but no credits limit. ``max`` has 500 credits.
    """
    credits = FeatureModel(code=CREDITS, name="Credits")
    export = FeatureModel(code="export", name="Export", credit_cost=EXPORT_COST)
    render = FeatureModel(code="render", name="Render", credit_cost=RENDER_COST)
    top = PlanModel(code="max", name="Max")
    await world.add(credits, export, render, top)

    def limit(plan_id: UUID, feature: FeatureModel, amount: int) -> PlanLimitModel:
        return PlanLimitModel(
            plan_id=plan_id, feature_id=feature.id, feature_limit=amount, period="monthly"
        )

    pro, free = world.plans["pro"], world.plans["free"]
    await world.add(
        limit(pro, credits, POOL),
        limit(pro, export, 10),
        limit(pro, render, -1),
        limit(top.id, credits, 500),
        limit(top.id, export, 1000),
        limit(free, export, 10),
    )
    return world


async def used(shop: World, user_id: UUID, feature_code: str) -> int:
    """The counter as stored, 0 when it was never charged."""
    stmt = (
        select(FeatureUsageModel.feature_usage)
        .join(FeatureModel, FeatureModel.id == FeatureUsageModel.feature_id)
        .join(UserPlanModel, UserPlanModel.id == FeatureUsageModel.user_plan_id)
        .where(UserPlanModel.user_id == user_id, FeatureModel.code == feature_code)
    )
    return await shop.scalar(stmt) or 0


async def set_cost(shop: World, feature_code: str, cost: int | None) -> None:
    await shop.execute(
        update(FeatureModel).where(FeatureModel.code == feature_code).values(credit_cost=cost)
    )
    await shop.kit.plan_service.invalidate_all_plan_cache()
    await shop.kit.plan_service.invalidate_all_user_plan_cache()


class TestCharging:
    async def test_two_features_share_one_pool(self, kit: IdentityPlanKit, shop: World) -> None:
        user_id = await shop.user("pro")
        export = await kit.plan_service.check_and_consume_quota(user_id, "export", amount=2)
        render = await kit.plan_service.check_and_consume_quota(user_id, "render")

        assert (export.used, export.limit, export.credit_cost) == (2, 10, EXPORT_COST)
        assert export.credits is not None
        assert (export.credits.feature_code, export.credits.used) == (CREDITS, 10)
        assert (render.used, render.limit, render.credit_cost) == (1, -1, RENDER_COST)
        assert render.credits is not None
        assert (render.credits.used, render.credits.remaining) == (26, POOL - 26)
        assert render.resets_on == render.credits.resets_on is not None

        info = await kit.plan_service.get_usage_info(user_id, "export")
        assert info == export.__class__(
            feature_code="export",
            used=2,
            limit=10,
            period="monthly",
            remaining=8,
            credit_cost=EXPORT_COST,
            credits=render.credits,
        )
        assert (info.period_start, info.period_end) == (export.period_start, export.period_end)

    async def test_a_feature_without_a_cost_leaves_the_pool_alone(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        usage = await kit.plan_service.check_and_consume_quota(user_id, "api_calls")
        assert (usage.credit_cost, usage.credits) == (None, None)
        assert await used(shop, user_id, CREDITS) == 0

    async def test_credits_can_be_charged_directly_by_any_amount(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        usage = await kit.plan_service.check_and_consume_quota(user_id, CREDITS, amount=37)
        assert (usage.used, usage.remaining, usage.credits) == (37, POOL - 37, None)
        await kit.plan_service.release_quota(user_id, CREDITS, amount=37, charge=usage)
        assert await used(shop, user_id, CREDITS) == 0

    async def test_running_out_of_credits_leaves_the_feature_counter_untouched(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        await kit.plan_service.check_and_consume_quota(user_id, "render", amount=6)  # 96

        with pytest.raises(QuotaExceededError) as error:
            await kit.plan_service.check_and_consume_quota(user_id, "export")

        assert (error.value.feature_code, error.value.used, error.value.limit) == (CREDITS, 96, 100)
        assert await used(shop, user_id, "export") == 0
        assert await used(shop, user_id, CREDITS) == 96

    async def test_hitting_the_feature_cap_leaves_the_pool_untouched(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        await kit.plan_service.check_and_consume_quota(user_id, "export", amount=10)

        with pytest.raises(QuotaExceededError) as error:
            await kit.plan_service.check_and_consume_quota(user_id, "export")

        assert error.value.feature_code == "export"
        assert await used(shop, user_id, CREDITS) == 10 * EXPORT_COST

    async def test_concurrent_charges_never_overspend_the_pool(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        features = ["export", "render"] * 15
        results = await asyncio.gather(
            *(kit.plan_service.check_and_consume_quota(user_id, code) for code in features),
            return_exceptions=True,
        )

        errors = [result for result in results if isinstance(result, BaseException)]
        assert all(isinstance(error, QuotaExceededError) for error in errors), errors
        exports = await used(shop, user_id, "export")
        renders = await used(shop, user_id, "render")
        spent = await used(shop, user_id, CREDITS)
        assert spent == exports * EXPORT_COST + renders * RENDER_COST
        assert POOL - RENDER_COST < spent <= POOL
        assert len(results) - len(errors) == exports + renders

    @pytest.mark.parametrize("fails_on", ["pool", "feature"])
    async def test_a_callers_transaction_keeps_no_half_charge(
        self, kit: IdentityPlanKit, shop: World, fails_on: str
    ) -> None:
        user_id = await shop.user("pro")
        # "pool": the feature counter has room, the credits don't.
        code, amount = ("render", 7) if fails_on == "pool" else ("export", 11)

        async with kit.session_factory() as session, session.begin():
            await kit.plan_service.check_and_consume_quota(user_id, "export", session=session)
            with pytest.raises(QuotaExceededError):
                await kit.plan_service.check_and_consume_quota(
                    user_id, code, amount=amount, session=session
                )

        assert await used(shop, user_id, "export") == 1
        assert await used(shop, user_id, "render") == 0
        assert await used(shop, user_id, CREDITS) == EXPORT_COST

    async def test_the_pool_resets_with_the_plans_start_day(
        self, kit: IdentityPlanKit, shop: World, clock: Clock
    ) -> None:
        clock.set("2030-01-31T12:00:00")
        user_id = await shop.user("pro")
        await kit.plan_service.check_and_consume_quota(user_id, "render", amount=6)

        clock.set("2030-02-27T23:59:59")
        with pytest.raises(QuotaExceededError):
            await kit.plan_service.check_and_consume_quota(user_id, "export")

        clock.set("2030-02-28T00:00:00")
        usage = await kit.plan_service.check_and_consume_quota(user_id, "export")
        assert usage.credits is not None
        assert (usage.used, usage.credits.used) == (1, EXPORT_COST)

    async def test_a_daily_cap_on_top_of_a_monthly_pool(
        self, kit: IdentityPlanKit, shop: World, clock: Clock
    ) -> None:
        """README's video: 16 credits and at most 3 a day, out of 100 credits a month."""
        video = FeatureModel(code="video", name="Video", credit_cost=16)
        await shop.add(video)
        await shop.add(
            PlanLimitModel(
                plan_id=shop.plans["pro"], feature_id=video.id, feature_limit=3, period="daily"
            )
        )
        service = kit.plan_service
        clock.set("2030-03-10T12:00:00")
        user_id = await shop.user("pro")

        for _ in range(3):
            usage = await service.check_and_consume_quota(user_id, "video")
        assert usage.credits is not None
        assert (usage.used, usage.remaining, usage.resets_on) == (3, 0, date(2030, 3, 11))
        assert (usage.credits.used, usage.credits.resets_on) == (48, date(2030, 4, 10))
        with pytest.raises(QuotaExceededError) as capped:
            await service.check_and_consume_quota(user_id, "video")
        assert capped.value.feature_code == "video"
        assert await used(shop, user_id, CREDITS) == 48

        clock.set("2030-03-11T00:00:00")  # the cap resets, the pool does not
        for _ in range(3):
            usage = await service.check_and_consume_quota(user_id, "video")
        assert usage.credits is not None
        assert (usage.used, usage.credits.used) == (3, 96)

        clock.set("2030-03-12T00:00:00")
        with pytest.raises(QuotaExceededError) as broke:
            await service.check_and_consume_quota(user_id, "video")
        assert broke.value.feature_code == CREDITS
        info = await service.get_usage_info(user_id, "video")
        assert info.credits is not None
        assert (info.used, info.credits.used) == (0, 96)


class TestLimits:
    async def test_a_custom_limit_on_credits(self, kit: IdentityPlanKit, shop: World) -> None:
        user_id = await shop.user("pro")
        await kit.plan_service.update_plan_limits(user_id, {CREDITS: 10})
        usage = await kit.plan_service.check_and_consume_quota(user_id, "export", amount=2)
        assert usage.credits is not None
        assert (usage.credits.limit, usage.credits.remaining) == (10, 0)
        with pytest.raises(QuotaExceededError):
            await kit.plan_service.check_and_consume_quota(user_id, "export")

    async def test_a_charge_that_names_no_pool_row_refunds_nothing(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        charge = await kit.plan_service.check_and_consume_quota(user_id, "export")
        assert charge.credits is not None
        broken = replace(charge, credits=replace(charge.credits, user_plan_id=None))

        with pytest.raises(ValidationError):
            await kit.plan_service.release_quota(user_id, "export", charge=broken)

        assert await counters(shop, user_id) == [(CREDITS, EXPORT_COST), ("export", 1)]

    async def test_unlimited_credits_are_still_counted(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        await kit.plan_service.update_plan_limits(user_id, {CREDITS: -1})
        usage = await kit.plan_service.check_and_consume_quota(user_id, "render", amount=50)
        assert usage.credits is not None
        assert (usage.credits.used, usage.credits.remaining) == (50 * RENDER_COST, -1)

    async def test_a_plan_without_a_credits_limit_does_not_grant_the_feature(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("free")
        service = kit.plan_service
        assert await service.check_feature_access(user_id, "export") is False  # from the DB
        assert await service.check_feature_access(user_id, "export") is False  # cached
        for call in (
            service.check_and_consume_quota(user_id, "export"),
            service.get_usage_info(user_id, "export"),
            service.release_quota(user_id, "export"),
        ):
            with pytest.raises(FeatureNotAvailableError):
                await call
        assert await used(shop, user_id, "export") == 0
        assert await service.check_feature_access(user_id, "api_calls") is True


class TestRefunds:
    async def test_returns_what_was_taken_after_the_cost_changed(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        await kit.plan_service.check_and_consume_quota(user_id, "export")
        charge, _ = await kit.plan_service.charge_quota(user_id, "export", amount=2)
        await set_cost(shop, "export", 30)

        released = await kit.plan_service.release_quota(user_id, "export", amount=2, charge=charge)

        assert (released.used, released.credit_cost) == (1, EXPORT_COST)
        assert released.credits is not None
        assert released.credits.used == EXPORT_COST
        assert await used(shop, user_id, CREDITS) == EXPORT_COST

    async def test_without_a_charge_uses_the_current_cost(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        await kit.plan_service.check_and_consume_quota(user_id, "export", amount=4)  # 20
        await set_cost(shop, "export", 7)

        released = await kit.plan_service.release_quota(user_id, "export", amount=2)

        assert released.credits is not None
        assert (released.used, released.credit_cost, released.credits.used) == (2, 7, 6)

    @pytest.mark.parametrize("switch", ["change_plan", "assign_plan"])
    async def test_goes_to_the_charged_rows_after_a_plan_switch(
        self, kit: IdentityPlanKit, shop: World, switch: str
    ) -> None:
        user_id = await shop.user("pro")
        charge, _ = await kit.plan_service.charge_quota(user_id, "export")
        await getattr(kit.plan_service, switch)(user_id, "max")

        await kit.plan_service.release_quota(user_id, "export", charge=charge)

        assert await used(shop, user_id, "export") == 0
        assert await used(shop, user_id, CREDITS) == 0


class TestMidnight:
    async def test_a_charge_uses_one_day_for_both_counters_and_the_result(
        self, kit: IdentityPlanKit, shop: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await shop.execute(update(PlanLimitModel).values(period="daily"))
        user_id = await shop.user("pro")
        reads: list[datetime] = []

        class _EveryReadIsTheNextDay(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
                reads.append(datetime(2030, 3, 1, tzinfo=UTC) + timedelta(days=len(reads)))
                return reads[-1]

        monkeypatch.setattr(
            "identity_plan_kit.plans.repositories.usage_repo.datetime", _EveryReadIsTheNextDay
        )
        charge, _ = await kit.plan_service.charge_quota(user_id, "export")
        assert charge.credits is not None

        rows = await shop.scalars(select(FeatureUsageModel.start_period))
        assert rows == [date(2030, 3, 1)] * 2
        assert (charge.period_start, charge.credits.period_start) == (date(2030, 3, 1),) * 2

        await kit.plan_service.release_quota(user_id, "export", charge=charge)
        assert await used(shop, user_id, "export") == 0
        assert await used(shop, user_id, CREDITS) == 0

    async def test_a_refund_after_the_reset_leaves_the_new_period_alone(
        self, kit: IdentityPlanKit, shop: World, clock: Clock
    ) -> None:
        clock.set("2030-01-15T12:00:00")
        user_id = await shop.user("pro")
        clock.set("2030-02-14T23:59:59")
        charge, _ = await kit.plan_service.charge_quota(user_id, "export", amount=3)

        clock.set("2030-02-15T00:00:05")
        await kit.plan_service.check_and_consume_quota(user_id, "export")
        released = await kit.plan_service.release_quota(user_id, "export", amount=3, charge=charge)

        assert released.credits is not None
        assert (released.used, released.credits.used) == (0, 0)  # the old period
        current = await kit.plan_service.get_usage_info(user_id, "export")
        assert current.credits is not None
        assert (current.used, current.credits.used) == (1, EXPORT_COST)


class TestLastDay:
    """A plan from Feb 9 to Mar 9: Mar 9 opens no new month unless the plan is renewed."""

    @staticmethod
    async def subscribe(shop: World, clock: Clock) -> UUID:
        """Spend 96 of the 100 credits, then go to the plan's last day."""
        clock.set("2030-02-09T12:00:00")
        user_id = await shop.user("pro", ends_at=date(2030, 3, 9))
        await shop.kit.plan_service.check_and_consume_quota(user_id, "render", amount=6)
        clock.set("2030-03-09T12:00:00")
        return user_id

    @pytest.mark.parametrize("cancelled", [False, True])
    async def test_the_last_day_gives_no_new_allowance(
        self, kit: IdentityPlanKit, shop: World, clock: Clock, cancelled: bool
    ) -> None:
        user_id = await self.subscribe(shop, clock)
        service = kit.plan_service
        if cancelled:
            await service.cancel_plan(user_id)

        with pytest.raises(QuotaExceededError) as error:
            await service.check_and_consume_quota(user_id, "export")
        assert (error.value.feature_code, error.value.used) == (CREDITS, 96)

        info = await service.get_usage_info(user_id, "render")
        assert info.credits is not None
        assert (info.used, info.credits.used) == (6, 96)
        assert (info.period_start, info.period_end) == (date(2030, 2, 9), date(2030, 3, 8))
        assert info.resets_on is info.credits.resets_on is None

        await service.check_and_consume_quota(user_id, CREDITS, amount=4)  # what was left
        assert await counters(shop, user_id) == [(CREDITS, 100), ("render", 6)]

    async def test_no_reset_is_announced_before_it_either(
        self, kit: IdentityPlanKit, shop: World, clock: Clock
    ) -> None:
        clock.set("2030-02-09T12:00:00")
        ending = await shop.user("pro", ends_at=date(2030, 3, 9))
        going_on = await shop.user("pro", ends_at=date(2030, 3, 10))
        service = kit.plan_service

        last = await service.charge_quota(ending, "export", idempotency_key="k")
        replay = await service.charge_quota(ending, "export", idempotency_key="k")
        assert last[0].resets_on is replay[0].resets_on is None
        usage = await service.check_and_consume_quota(going_on, "export")
        assert usage.resets_on == date(2030, 3, 9)

    async def test_a_renewal_on_the_last_day_opens_the_new_period(
        self, kit: IdentityPlanKit, shop: World, clock: Clock
    ) -> None:
        user_id = await self.subscribe(shop, clock)
        service = kit.plan_service
        before, _ = await service.charge_quota(user_id, CREDITS, amount=4)

        await service.extend_plan(user_id, date(2030, 5, 9))
        usage = await service.check_and_consume_quota(user_id, "render")

        assert usage.credits is not None
        assert (usage.used, usage.credits.used) == (1, RENDER_COST)
        assert (usage.period_start, usage.resets_on) == (date(2030, 3, 9), date(2030, 4, 9))
        # A refund of the charge made before the renewal stays in the period it was taken from.
        released = await service.release_quota(user_id, CREDITS, amount=4, charge=before)
        assert released.used == 96
        current = await service.get_usage_info(user_id, CREDITS)
        assert current.used == RENDER_COST

    @pytest.mark.parametrize("with_charge", [True, False])
    async def test_a_refund_on_the_last_day_returns_to_the_running_period(
        self, kit: IdentityPlanKit, shop: World, clock: Clock, with_charge: bool
    ) -> None:
        user_id = await self.subscribe(shop, clock)
        service = kit.plan_service
        await service.update_plan_limits(user_id, {CREDITS: 200})
        charge, _ = await service.charge_quota(user_id, "export")

        released = await service.release_quota(
            user_id, "export", charge=charge if with_charge else None
        )

        assert released.credits is not None
        assert (released.used, released.credits.used) == (0, 96)
        assert released.resets_on is None

    @pytest.mark.parametrize("feature_code", [None, "render"])
    async def test_a_reset_on_the_last_day_clears_the_running_period(
        self, kit: IdentityPlanKit, shop: World, clock: Clock, feature_code: str | None
    ) -> None:
        user_id = await self.subscribe(shop, clock)

        await kit.plan_service.reset_usage(user_id, feature_code)

        pool = 0 if feature_code is None else 96
        assert await counters(shop, user_id) == [(CREDITS, pool), ("render", 0)]
        async with kit.session_factory() as session:
            plan = (await shop.user_plans(user_id))[0]
            current = await UsageRepository(session).get_all_usage(
                plan.id, anchor=plan.started_at, paid_through=plan.ends_at
            )
        assert sorted(row.feature_code for row in current) == [CREDITS, "render"]


class TestGracePeriod:
    """Paid Feb 9 to Mar 9, access until Mar 12: only paid time refills the limits."""

    PAID = date(2030, 3, 9)
    ACCESS = date(2030, 3, 12)
    NEXT_PAID = date(2030, 4, 9)
    NEXT_ACCESS = date(2030, 4, 12)

    async def subscribe(self, shop: World, clock: Clock, today: str = "2030-03-10") -> UUID:
        """Spend 96 of the 100 credits in the paid month, then move to ``today``."""
        clock.set("2030-02-09T12:00:00")
        user_id = await shop.user()
        service = shop.kit.plan_service
        await service.assign_plan(user_id, "pro", ends_at=self.ACCESS, paid_until=self.PAID)
        await service.check_and_consume_quota(user_id, "render", amount=6)
        clock.set(f"{today}T12:00:00")
        return user_id

    async def assert_not_refilled(self, kit: IdentityPlanKit, shop: World, user_id: UUID) -> None:
        with pytest.raises(QuotaExceededError) as error:
            await kit.plan_service.check_and_consume_quota(user_id, "export")
        assert (error.value.feature_code, error.value.used) == (CREDITS, 96)
        info = await kit.plan_service.get_usage_info(user_id, "render")
        assert info.credits is not None
        assert (info.used, info.credits.used) == (6, 96)
        assert (info.period_start, info.period_end) == (date(2030, 2, 9), date(2030, 3, 8))
        assert info.resets_on is info.credits.resets_on is None
        assert await counters(shop, user_id) == [(CREDITS, 96), ("render", 6)]

    @pytest.mark.parametrize("today", ["2030-03-09", "2030-03-10", "2030-03-12"])
    @pytest.mark.parametrize("cancelled", [False, True], ids=["past_due", "cancelled"])
    async def test_grace_days_give_no_new_allowance(
        self, kit: IdentityPlanKit, shop: World, clock: Clock, today: str, cancelled: bool
    ) -> None:
        user_id = await self.subscribe(shop, clock, today)
        if cancelled:
            await kit.plan_service.cancel_plan(user_id)

        await self.assert_not_refilled(kit, shop, user_id)

    async def test_a_renewal_during_grace_fills_once(
        self, kit: IdentityPlanKit, shop: World, clock: Clock
    ) -> None:
        user_id = await self.subscribe(shop, clock)
        service = kit.plan_service

        async def renew() -> None:
            await service.extend_plan(user_id, self.NEXT_ACCESS, paid_until=self.NEXT_PAID)

        await renew()
        first = await service.check_and_consume_quota(user_id, "render")
        assert first.credits is not None
        assert (first.period_start, first.resets_on) == (date(2030, 3, 9), None)
        assert first.credits.used == RENDER_COST

        await renew()  # the provider sends it again
        again = await service.check_and_consume_quota(user_id, "render")
        assert again.credits is not None
        assert (again.used, again.credits.used) == (2, 2 * RENDER_COST)

        # A late copy of the previous invoice, then the newest one once more.
        await service.extend_plan(user_id, self.ACCESS, paid_until=self.PAID)
        assert (await service.get_usage_info(user_id, CREDITS)).used == 96
        await renew()
        assert (await service.get_usage_info(user_id, CREDITS)).used == 2 * RENDER_COST

    async def test_extending_only_access_gives_nothing(
        self, kit: IdentityPlanKit, shop: World, clock: Clock
    ) -> None:
        user_id = await self.subscribe(shop, clock)
        service = kit.plan_service
        longer = date(2030, 3, 20)

        with pytest.raises(InvalidPlanDatesError, match="paid_until"):
            await service.extend_plan(user_id, longer)  # would have to guess what was paid
        assert (await service.get_user_plan(user_id)).ends_at == self.ACCESS

        await service.extend_plan(user_id, longer, paid_until=self.PAID)
        await service.extend_plan(user_id, longer)  # same date: nothing to say
        assert (await service.get_user_plan(user_id)).paid_until == self.PAID
        clock.set("2030-03-20T12:00:00")
        await self.assert_not_refilled(kit, shop, user_id)

    async def test_paid_until_cannot_outlast_the_plan(
        self, kit: IdentityPlanKit, shop: World, clock: Clock
    ) -> None:
        user_id = await self.subscribe(shop, clock)
        service = kit.plan_service
        too_late = self.ACCESS + timedelta(days=1)
        with pytest.raises(InvalidPlanDatesError):
            await service.extend_plan(user_id, self.ACCESS, paid_until=too_late)
        with pytest.raises(InvalidPlanDatesError):
            await service.change_plan(user_id, "max", paid_until=too_late)
        with pytest.raises(InvalidPlanDatesError):
            await service.assign_plan(user_id, "pro", ends_at=self.PAID, paid_until=self.ACCESS)

    @pytest.mark.parametrize("paid_days_ago", [1, 0])
    async def test_a_plan_with_nothing_paid_gives_access_but_no_monthly_allowance(
        self, kit: IdentityPlanKit, shop: World, clock: Clock, paid_days_ago: int
    ) -> None:
        clock.set("2030-03-10T12:00:00")
        user_id = await shop.user()
        service = kit.plan_service
        ends_at = clock.today + timedelta(days=2)
        paid_until = clock.today - timedelta(days=paid_days_ago)
        await service.assign_plan(user_id, "pro", ends_at=ends_at, paid_until=paid_until)

        # The webhook again, and the other methods with the same dates: all accept them.
        await service.extend_plan(user_id, ends_at, paid_until=paid_until)
        await service.change_plan(user_id, "pro", ends_at=ends_at, paid_until=paid_until)

        assert await service.check_feature_access(user_id, "render") is True
        for code in ("export", CREDITS, "api_calls"):
            with pytest.raises(QuotaExceededError):
                await service.check_and_consume_quota(user_id, code)
        info = await service.get_usage_info(user_id, CREDITS)
        assert (info.limit, info.remaining, info.resets_on) == (0, 0, None)
        assert await counters(shop, user_id) == []

        await service.extend_plan(user_id, date(2030, 4, 12), paid_until=date(2030, 4, 10))
        usage = await service.check_and_consume_quota(user_id, "export")
        assert usage.credits is not None
        assert (usage.credits.limit, usage.credits.used) == (POOL, EXPORT_COST)

    async def test_a_one_day_plan_paid_to_its_end_has_its_allowance(
        self, kit: IdentityPlanKit, shop: World, clock: Clock
    ) -> None:
        clock.set("2030-03-10T12:00:00")
        user_id = await shop.user()
        await kit.plan_service.assign_plan(
            user_id, "pro", ends_at=clock.today, paid_until=clock.today
        )
        assert (await kit.plan_service.get_usage_info(user_id, CREDITS)).remaining == POOL

    async def test_a_plan_change_keeps_the_paid_date(
        self, kit: IdentityPlanKit, shop: World, clock: Clock
    ) -> None:
        user_id = await self.subscribe(shop, clock)
        service = kit.plan_service

        changed = await service.change_plan(user_id, "max")
        assert changed.paid_until == self.PAID
        usage = await service.get_usage_info(user_id, CREDITS)
        assert (usage.used, usage.remaining, usage.resets_on) == (96, 500 - 96, None)

        with pytest.raises(InvalidPlanDatesError, match="paid_until"):
            await service.change_plan(user_id, "max", ends_at=self.NEXT_ACCESS)
        await service.change_plan(
            user_id, "max", ends_at=self.NEXT_ACCESS, paid_until=self.NEXT_PAID
        )
        usage = await service.get_usage_info(user_id, CREDITS)
        assert (usage.used, usage.remaining) == (0, 500)

    @pytest.mark.parametrize("with_charge", [True, False])
    async def test_a_refund_in_grace_returns_to_the_paid_month(
        self, kit: IdentityPlanKit, shop: World, clock: Clock, with_charge: bool
    ) -> None:
        user_id = await self.subscribe(shop, clock)
        service = kit.plan_service
        await service.update_plan_limits(user_id, {CREDITS: 200})
        charge, _ = await service.charge_quota(user_id, "export")

        released = await service.release_quota(
            user_id, "export", charge=charge if with_charge else None
        )

        assert released.credits is not None
        assert (released.used, released.credits.used, released.resets_on) == (0, 96, None)
        assert await counters(shop, user_id) == [(CREDITS, 96), ("export", 0), ("render", 6)]


async def counters(shop: World, user_id: UUID) -> list[tuple[str, int]]:
    """Every counter row of the user."""
    stmt = (
        select(FeatureModel.code, FeatureUsageModel.feature_usage)
        .join(FeatureModel, FeatureModel.id == FeatureUsageModel.feature_id)
        .join(UserPlanModel, UserPlanModel.id == FeatureUsageModel.user_plan_id)
        .where(UserPlanModel.user_id == user_id)
        .order_by(FeatureModel.code, FeatureUsageModel.start_period)
    )
    async with shop.kit.session_factory() as session:
        return [(row[0], row[1]) for row in await session.execute(stmt)]


class TestSwitchingPlans:
    async def test_charges_racing_a_change_are_all_counted(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        charges = [kit.plan_service.check_and_consume_quota(user_id, "export") for _ in range(30)]
        results = await asyncio.gather(
            *charges[:15],
            kit.plan_service.change_plan(user_id, "max"),
            *charges[15:],
            return_exceptions=True,
        )

        errors = [result for result in results if isinstance(result, BaseException)]
        # Before the switch, the pro caps can refuse a charge.
        assert all(isinstance(error, QuotaExceededError) for error in errors), errors
        succeeded = 30 - len(errors)
        assert await counters(shop, user_id) == [
            (CREDITS, succeeded * EXPORT_COST),
            ("export", succeeded),
        ]
        assert len(await shop.user_plans(user_id)) == 1

    async def test_a_stale_cached_plan_charges_the_same_rows(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        await kit.plan_service.check_and_consume_quota(user_id, "export")
        # A caller-owned transaction does not invalidate: the cache still says pro.
        async with kit.session_factory() as session, session.begin():
            await kit.plan_service.change_plan(user_id, "max", session=session)

        usage = await kit.plan_service.check_and_consume_quota(user_id, "export")

        assert (usage.limit, usage.used) == (10, 2)
        assert await counters(shop, user_id) == [(CREDITS, 2 * EXPORT_COST), ("export", 2)]

    async def test_switching_back_and_forth_gives_no_fresh_credits(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        await kit.plan_service.check_and_consume_quota(user_id, "export", amount=10)
        for plan, pool in (("max", 500), ("pro", POOL), ("max", 500), ("pro", POOL)):
            await kit.plan_service.change_plan(user_id, plan)
            usage = await kit.plan_service.get_usage_info(user_id, CREDITS)
            assert (usage.used, usage.remaining) == (50, pool - 50)

    @pytest.mark.parametrize("on_the_start_day", [True, False])
    async def test_a_plan_with_a_daily_pool(
        self, kit: IdentityPlanKit, shop: World, clock: Clock, on_the_start_day: bool
    ) -> None:
        daily = PlanModel(code="daily", name="Daily")
        await shop.add(daily)
        pool = await shop.scalar(select(FeatureModel.id).where(FeatureModel.code == CREDITS))
        await shop.add(
            PlanLimitModel(plan_id=daily.id, feature_id=pool, feature_limit=20, period="daily")
        )
        service = kit.plan_service
        clock.set("2030-03-10T12:00:00")
        user_id = await shop.user("pro")
        if not on_the_start_day:
            clock.set("2030-03-11T12:00:00")
        await service.check_and_consume_quota(user_id, CREDITS, amount=90)

        await service.change_plan(user_id, "daily")
        assert (await service.get_usage_info(user_id, CREDITS)).remaining == 20
        assert (await service.check_and_consume_quota(user_id, CREDITS, amount=4)).used == 4

        await service.change_plan(user_id, "pro")
        usage = await service.get_usage_info(user_id, CREDITS)
        # Each window has its own row, also when both begin today.
        assert (usage.used, usage.remaining) == (90, POOL - 90)

    async def test_buying_again_the_same_day_starts_fresh(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        await kit.plan_service.check_and_consume_quota(user_id, "export", amount=10)
        await kit.plan_service.cancel_plan(user_id, immediate=True)
        await kit.plan_service.assign_plan(user_id, "pro")

        usage = await kit.plan_service.check_and_consume_quota(user_id, "export")

        assert usage.credits is not None
        assert (usage.used, usage.credits.used) == (1, EXPORT_COST)


async def test_racing_refunds_and_charges_leave_the_exact_pool(
    kit: IdentityPlanKit, shop: World
) -> None:
    user_id = await shop.user("pro")
    service = kit.plan_service
    first = ["export"] * 4 + ["render"] * 2
    paid = [(await service.charge_quota(user_id, code))[0] for code in first]

    await asyncio.wait_for(
        asyncio.gather(
            *(service.release_quota(user_id, u.feature_code, charge=u) for u in paid),
            *(
                service.check_and_consume_quota(user_id, code)
                for code in ("export", "render", "export")
            ),
        ),
        timeout=30,
    )

    assert await counters(shop, user_id) == [
        (CREDITS, 2 * EXPORT_COST + RENDER_COST),
        ("export", 2),
        ("render", 1),
    ]


async def test_charges_and_refunds_racing_a_reset_do_not_deadlock(
    kit: IdentityPlanKit, shop: World
) -> None:
    service = kit.plan_service
    # The feature counters exist before the credits row does: the first charge of a
    # credits window inserts it while a reset updates the others.
    for code in ("export", "render"):
        await set_cost(shop, code, None)
    users = [await shop.user("pro") for _ in range(15)]
    for user_id in users:
        for code in ("export", "render"):
            await service.check_and_consume_quota(user_id, code)
    await set_cost(shop, "export", EXPORT_COST)
    await set_cost(shop, "render", RENDER_COST)

    for _ in range(3):
        results = await asyncio.wait_for(
            asyncio.gather(
                *(
                    call
                    for user_id in users
                    for call in (
                        service.check_and_consume_quota(user_id, "export"),
                        service.reset_usage(user_id),
                        service.check_and_consume_quota(user_id, "render"),
                        service.release_quota(user_id, "export"),
                    )
                ),
                return_exceptions=True,
            ),
            timeout=30,
        )
        assert [result for result in results if isinstance(result, BaseException)] == []


@pytest.mark.parametrize("first", ["export", CREDITS])
async def test_two_charges_in_one_transaction_do_not_deadlock_with_another(
    kit: IdentityPlanKit, shop: World, first: str
) -> None:
    user_id = await shop.user("pro")
    service = kit.plan_service
    async with kit.session_factory() as session, session.begin():
        await service.check_and_consume_quota(user_id, first, amount=5, session=session)
        other = asyncio.create_task(service.check_and_consume_quota(user_id, "render"))
        await asyncio.sleep(0.3)  # let it take what it can and wait for this transaction
        assert not other.done()
        await service.check_and_consume_quota(user_id, "render", session=session)
    await asyncio.wait_for(other, timeout=10)

    assert await used(shop, user_id, "render") == 2
    spent = 5 if first == CREDITS else 5 * EXPORT_COST
    assert await used(shop, user_id, CREDITS) == spent + 2 * RENDER_COST


class TestIdempotency:
    async def test_a_replay_charges_nothing_and_carries_the_pool(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        first, charged = await kit.plan_service.charge_quota(user_id, "export", idempotency_key="k")
        again, charged_again = await kit.plan_service.charge_quota(
            user_id, "export", idempotency_key="k"
        )

        assert (charged, charged_again) == (True, False)
        assert again == first
        assert again.credits == first.credits is not None
        assert again.resets_on == first.resets_on is not None
        assert again.credits.resets_on == first.credits.resets_on
        assert await used(shop, user_id, CREDITS) == EXPORT_COST

    async def test_a_refunded_key_charges_both_counters_again(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        user_id = await shop.user("pro")
        service = kit.plan_service
        charge, _ = await service.charge_quota(user_id, "export", idempotency_key="k")
        await service.release_quota(user_id, "export", idempotency_key="k", charge=charge)
        assert await counters(shop, user_id) == [(CREDITS, 0), ("export", 0)]

        _, charged = await service.charge_quota(user_id, "export", idempotency_key="k")

        assert charged
        assert await counters(shop, user_id) == [(CREDITS, EXPORT_COST), ("export", 1)]


def _app(kit: IdentityPlanKit) -> FastAPI:
    app = FastAPI()
    kit.setup(app)

    @app.post("/export")
    async def export(
        user: CurrentUser,  # noqa: ARG001
        usage: feature_usage("export", consume=2, refund_on_error=True),  # type: ignore[valid-type]
        fail: bool = False,
    ) -> dict[str, int]:
        if fail:
            raise HTTPException(status_code=502, detail="provider timeout")
        return {"used": usage.used}

    @app.get("/export")
    async def peek(
        user: CurrentUser,  # noqa: ARG001
        usage: feature_usage("export"),  # type: ignore[valid-type]
    ) -> dict[str, int]:
        return {"used": usage.used}

    return app


def _headers(response: Any, prefix: str) -> dict[str, str]:
    return {k: v for k, v in response.headers.items() if k.startswith(prefix)}


class TestHttp:
    async def test_plans_and_features_list_the_credit_cost(
        self, kit: IdentityPlanKit, shop: World
    ) -> None:
        async with browser(_app(kit)) as client:
            plans = (await client.get("/plans")).json()["data"]["plans"]
            features = (await client.get("/plans/features")).json()["data"]["features"]

        expected = {"export": EXPORT_COST, "render": RENDER_COST, CREDITS: None, "api_calls": None}
        assert {f["code"]: f["creditCost"] for f in features} == expected
        pro = next(plan for plan in plans if plan["code"] == "pro")
        assert {limit["featureCode"]: limit["creditCost"] for limit in pro["limits"]} == expected

    async def test_headers_refund_and_the_429_body(self, kit: IdentityPlanKit, shop: World) -> None:
        user_id = await shop.user("pro")
        headers = bearer(user_id)
        async with browser(_app(kit)) as client:
            paid = await client.post("/export", headers=headers)
            assert paid.status_code == 200
            assert _headers(paid, "x-credits") == {
                "x-credits-cost": str(2 * EXPORT_COST),
                "x-credits-remaining": "90",
                "x-credits-limit": "100",
            }
            assert paid.headers["x-quota-used"] == "2"
            assert paid.headers["x-quota-limit"] == "10"

            peek = await client.get("/export", headers=headers)
            assert peek.headers["x-credits-cost"] == str(EXPORT_COST)

            failed = await client.post("/export", params={"fail": True}, headers=headers)
            assert failed.status_code == 502
            assert await used(shop, user_id, "export") == 2
            assert await used(shop, user_id, CREDITS) == 10

            await kit.plan_service.check_and_consume_quota(user_id, CREDITS, amount=85)
            refused = await client.post("/export", headers=headers)
            assert refused.status_code == 429
            error = refused.json()["error"]
            assert error["code"] == "QUOTA_EXCEEDED"
            assert "'credits': 95/100" in error["message"]
            assert refused.headers["x-quota-limit"] == "100"
            assert refused.headers["x-quota-remaining"] == "5"


async def pool_rows(shop: World, user_id: UUID) -> list[int]:
    """What each month's credits counter holds, oldest first."""
    return [amount for code, amount in await counters(shop, user_id) if code == CREDITS]


class TestMonthBoundaryRaces:
    async def test_first_charges_of_a_new_month_share_one_fresh_pool(
        self, kit: IdentityPlanKit, shop: World, clock: Clock
    ) -> None:
        clock.set("2030-03-10T12:00:00")
        user_id = await shop.user("pro", ends_at=date(2030, 12, 31))
        await kit.plan_service.check_and_consume_quota(user_id, CREDITS, amount=POOL)
        clock.set("2030-04-10T00:00:00")

        results = await asyncio.gather(
            *(
                kit.plan_service.check_and_consume_quota(user_id, CREDITS, amount=5)
                for _ in range(30)
            ),
            return_exceptions=True,
        )

        errors = [result for result in results if isinstance(result, BaseException)]
        assert all(isinstance(error, QuotaExceededError) for error in errors), errors
        assert len(results) - len(errors) == POOL // 5
        assert await pool_rows(shop, user_id) == [POOL, POOL]

    async def test_a_renewal_racing_charges_opens_one_new_month(
        self, kit: IdentityPlanKit, shop: World, clock: Clock
    ) -> None:
        clock.set("2030-03-10T12:00:00")
        user_id = await shop.user()
        service = kit.plan_service
        await service.assign_plan(
            user_id, "pro", ends_at=date(2030, 4, 15), paid_until=date(2030, 4, 10)
        )
        await service.check_and_consume_quota(user_id, CREDITS, amount=90)
        clock.set("2030-04-10T12:00:00")  # grace: not paid, so still March's pool

        def charge() -> Any:
            return service.check_and_consume_quota(user_id, CREDITS, amount=5)

        def renewal() -> Any:
            return service.extend_plan(user_id, date(2030, 5, 15), paid_until=date(2030, 5, 10))

        results = await asyncio.wait_for(
            asyncio.gather(
                *(charge() for _ in range(15)),
                renewal(),
                renewal(),  # the provider delivers the webhook twice
                *(charge() for _ in range(15)),
                return_exceptions=True,
            ),
            timeout=30,
        )

        errors = [result for result in results if isinstance(result, BaseException)]
        assert all(isinstance(error, QuotaExceededError) for error in errors), errors
        march, *april = await pool_rows(shop, user_id)
        assert 90 <= march <= POOL
        assert len(april) <= 1
        succeeded = 30 + 2 - len(errors) - 2
        assert march - 90 + sum(april) == succeeded * 5

        # Whatever ran first, the renewal is in force for the next request.
        usage = await service.check_and_consume_quota(user_id, CREDITS, amount=5)
        april_now = await pool_rows(shop, user_id)
        assert len(april_now) == 2
        assert usage.used == april_now[1] <= POOL
        await renewal()
        assert await pool_rows(shop, user_id) == april_now
