"""Quota counting: period boundaries, idempotency keys, refunds, and several app instances."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest
from sqlalchemy import update

from identity_plan_kit import IdentityPlanKit
from identity_plan_kit.plans.domain.exceptions import QuotaExceededError
from identity_plan_kit.plans.models.plan_limit import PlanLimitModel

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


class TestPeriodBoundaries:
    async def test_a_daily_quota_resets_at_midnight_utc(
        self, kit: IdentityPlanKit, world: World, clock: Clock
    ) -> None:
        clock.set("2030-03-09T23:59:59")
        user_id = await world.user("free")
        await kit.plan_service.check_and_consume_quota(user_id, FEATURE, amount=FREE_LIMIT)
        with pytest.raises(QuotaExceededError):
            await kit.plan_service.check_and_consume_quota(user_id, FEATURE)

        clock.set("2030-03-10T00:00:00")
        assert (await kit.plan_service.get_usage_info(user_id, FEATURE)).used == 0
        assert (await kit.plan_service.check_and_consume_quota(user_id, FEATURE)).used == 1

    @pytest.mark.parametrize(
        ("last_moment", "next_month"),
        [
            ("2030-01-31T23:59:59", "2030-02-01T00:00:00"),
            ("2030-02-28T23:59:59", "2030-03-01T00:00:00"),
            ("2032-02-29T23:59:59", "2032-03-01T00:00:00"),
            ("2030-04-30T23:59:59", "2030-05-01T00:00:00"),
            ("2030-12-31T23:59:59", "2031-01-01T00:00:00"),
        ],
    )
    async def test_a_monthly_quota_of_a_plan_started_on_the_first_resets_on_the_first(
        self,
        kit: IdentityPlanKit,
        world: World,
        clock: Clock,
        last_moment: str,
        next_month: str,
    ) -> None:
        clock.set(f"{last_moment[:8]}01T00:00:00")
        user_id = await world.user("pro")
        await kit.plan_service.check_and_consume_quota(user_id, FEATURE, amount=PRO_LIMIT - 1)

        clock.set(last_moment)
        assert (await kit.plan_service.check_and_consume_quota(user_id, FEATURE)).used == PRO_LIMIT
        with pytest.raises(QuotaExceededError):
            await kit.plan_service.check_and_consume_quota(user_id, FEATURE)

        clock.set(next_month)
        assert (await kit.plan_service.check_and_consume_quota(user_id, FEATURE)).used == 1

    @pytest.mark.parametrize(
        ("started", "last_moment", "reset"),
        [
            ("2030-01-15", "2030-02-14T23:59:59", "2030-02-15T00:00:00"),
            ("2030-01-31", "2030-02-27T23:59:59", "2030-02-28T00:00:00"),
            ("2032-01-30", "2032-02-28T23:59:59", "2032-02-29T00:00:00"),
            ("2030-12-20", "2031-01-19T23:59:59", "2031-01-20T00:00:00"),
        ],
    )
    async def test_a_monthly_quota_resets_on_the_day_the_plan_started(
        self,
        kit: IdentityPlanKit,
        world: World,
        clock: Clock,
        started: str,
        last_moment: str,
        reset: str,
    ) -> None:
        clock.set(f"{started}T00:00:00")
        user_id = await world.user("pro")
        await kit.plan_service.check_and_consume_quota(user_id, FEATURE, amount=PRO_LIMIT)

        clock.set(last_moment)
        with pytest.raises(QuotaExceededError):
            await kit.plan_service.check_and_consume_quota(user_id, FEATURE)
        before = await kit.plan_service.get_usage_info(user_id, FEATURE)
        assert (before.used, before.resets_on) == (PRO_LIMIT, date.fromisoformat(reset[:10]))

        clock.set(reset)
        usage = await kit.plan_service.check_and_consume_quota(user_id, FEATURE)
        assert (usage.used, usage.period_start) == (1, date.fromisoformat(reset[:10]))

    async def test_a_lifetime_quota_never_resets(
        self, kit: IdentityPlanKit, world: World, clock: Clock
    ) -> None:
        await world.execute(
            update(PlanLimitModel)
            .where(PlanLimitModel.id == world.limits["free"])
            .values(period=None)
        )
        clock.set("2030-01-01T00:00:00")
        user_id = await world.user("free")
        await kit.plan_service.check_and_consume_quota(user_id, FEATURE, amount=FREE_LIMIT)

        clock.set("2045-01-01T00:00:00")
        with pytest.raises(QuotaExceededError):
            await kit.plan_service.check_and_consume_quota(user_id, FEATURE)

    async def test_a_reset_clears_only_the_current_period(
        self, kit: IdentityPlanKit, world: World, clock: Clock
    ) -> None:
        clock.set("2030-03-09T12:00:00")
        user_id = await world.user("free")
        await kit.plan_service.check_and_consume_quota(user_id, FEATURE, amount=2)
        clock.set("2030-03-10T12:00:00")
        await kit.plan_service.check_and_consume_quota(user_id, FEATURE, amount=3)

        await kit.plan_service.reset_usage(user_id, FEATURE)
        assert (await kit.plan_service.get_usage_info(user_id, FEATURE)).used == 0
        assert await world.total_usage(user_id) == 2

    async def test_a_refund_after_midnight_leaves_the_new_day_alone(
        self, kit: IdentityPlanKit, world: World, clock: Clock
    ) -> None:
        """A long request is charged before midnight and fails after it."""
        clock.set("2030-03-09T23:59:59")
        user_id = await world.user("free")
        charge, _ = await kit.plan_service.charge_quota(user_id, FEATURE)

        clock.set("2030-03-10T00:00:05")
        await kit.plan_service.check_and_consume_quota(user_id, FEATURE)
        await kit.plan_service.release_quota(user_id, FEATURE, charge=charge)
        assert (await kit.plan_service.get_usage_info(user_id, FEATURE)).used == 1


class TestIdempotencyKeys:
    async def test_a_refused_charge_does_not_burn_the_key(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id = await world.user("free")
        await kit.plan_service.check_and_consume_quota(user_id, FEATURE, amount=FREE_LIMIT)
        with pytest.raises(QuotaExceededError):
            await kit.plan_service.charge_quota(user_id, FEATURE, idempotency_key="k")

        await kit.plan_service.assign_plan(user_id, "pro")
        first = await kit.plan_service.charge_quota(user_id, FEATURE, idempotency_key="k")
        second = await kit.plan_service.charge_quota(user_id, FEATURE, idempotency_key="k")
        assert [first[1], second[1]] == [True, False]
        assert first[0] == second[0]

    async def test_a_key_belongs_to_one_user(self, kit: IdentityPlanKit, world: World) -> None:
        users = [await world.user("free") for _ in range(3)]
        charged = [
            (await kit.plan_service.charge_quota(user_id, FEATURE, idempotency_key="same"))[1]
            for user_id in users
        ]
        assert charged == [True, True, True]

    async def test_a_key_is_free_again_after_its_ttl(self, start_kit: KitFactory) -> None:
        kit = await start_kit(quota_idempotency_ttl_seconds=1)
        world = await seed(kit)
        user_id = await world.user("free")
        assert (await kit.plan_service.charge_quota(user_id, FEATURE, idempotency_key="k"))[1]
        assert not (await kit.plan_service.charge_quota(user_id, FEATURE, idempotency_key="k"))[1]
        await asyncio.sleep(1.2)
        assert (await kit.plan_service.charge_quota(user_id, FEATURE, idempotency_key="k"))[1]
        assert await world.total_usage(user_id) == 2

    async def test_a_failed_request_can_be_retried_with_its_key(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id = await world.user("free")
        headers = bearer(user_id) | {"X-Idempotency-Key": "order-1"}
        async with browser(build_app(kit)) as client:
            failed = await client.post("/generate", params={"fail": True}, headers=headers)
            assert failed.status_code == 502
            assert await world.total_usage(user_id) == 0

            assert (await client.post("/generate", headers=headers)).status_code == 200
            assert (await client.post("/generate", headers=headers)).status_code == 409
        assert await world.total_usage(user_id) == 1


class TestSeveralInstances:
    """Two kits on one database and one Redis, as behind a load balancer."""

    async def test_instances_share_one_limit(self, start_kit: KitFactory, redis_url: str) -> None:
        kits = [await start_kit(redis_url=redis_url) for _ in range(2)]
        world = await seed(kits[0])
        user_id = await world.user("free")
        results = await asyncio.gather(
            *(
                kits[i % 2].plan_service.check_and_consume_quota(user_id, FEATURE)
                for i in range(40)
            ),
            return_exceptions=True,
        )
        granted = [result for result in results if not isinstance(result, BaseException)]
        assert len(granted) == FREE_LIMIT
        assert sorted(usage.used for usage in granted) == [1, 2, 3]
        assert all(
            isinstance(result, QuotaExceededError)
            for result in results
            if isinstance(result, BaseException)
        )
        assert await world.total_usage(user_id) == FREE_LIMIT

    async def test_one_key_is_charged_once_across_instances(
        self, start_kit: KitFactory, redis_url: str
    ) -> None:
        kits = [await start_kit(redis_url=redis_url) for _ in range(2)]
        world = await seed(kits[0])
        user_id = await world.user("free")
        results = await asyncio.gather(
            *(
                kits[i % 2].plan_service.charge_quota(user_id, FEATURE, idempotency_key="k")
                for i in range(20)
            )
        )
        assert sum(charged for _, charged in results) == 1
        assert {usage.used for usage, _ in results} == {1}
        assert await world.total_usage(user_id) == 1

    async def test_plan_changes_reach_the_other_instance_at_once(
        self, start_kit: KitFactory, redis_url: str
    ) -> None:
        kits = [await start_kit(redis_url=redis_url) for _ in range(2)]
        world = await seed(kits[0])
        user_id = await world.user("free")
        one, other = (kit.plan_service for kit in kits)
        assert (await other.check_and_consume_quota(user_id, FEATURE)).limit == FREE_LIMIT

        await one.assign_plan(user_id, "pro", ends_at=today() + days(30))
        assert (await other.check_and_consume_quota(user_id, FEATURE)).limit == PRO_LIMIT
        await one.update_plan_limits(user_id, {FEATURE: 5})
        assert (await other.get_usage_info(user_id, FEATURE)).limit == 5
        await one.cancel_plan(user_id, immediate=True)
        assert await other.check_feature_access(user_id, FEATURE) is False


async def test_charges_during_an_upgrade_are_neither_lost_nor_doubled(
    kit: IdentityPlanKit, world: World
) -> None:
    user_id = await world.user("pro")
    charges = [kit.plan_service.check_and_consume_quota(user_id, FEATURE) for _ in range(30)]
    results = await asyncio.gather(
        *charges[:15],
        kit.plan_service.assign_plan(user_id, "pro"),
        *charges[15:],
        return_exceptions=True,
    )
    assert not [result for result in results if isinstance(result, BaseException)]
    assert await world.total_usage(user_id) == 30
