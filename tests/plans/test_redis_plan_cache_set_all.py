"""Regression tests for the 2026-06 cache audit fixes (plans caches).

Covers:
- set_all() routes the all-plans list through the Lua timestamp-check script
  (previously a plain SETEX bypassed stale-write rejection).
- invalidate(plan_code) also bumps the invalidation stamp guarding the
  all-plans key (a single plan change makes the cached list stale).
- Redis caches use wall-clock time.time() for fetch/invalidation timestamps
  (monotonic clocks have an arbitrary per-host epoch and are not comparable
  across processes/hosts); in-memory caches keep time.monotonic().
- redis.ResponseError degrades gracefully to a cache miss instead of
  propagating raw out of RedisPlanCache.
"""

from __future__ import annotations

import sys
import time
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from identity_plan_kit.plans.cache.plan_cache import (
    ALL_PLANS_KEY,
    InMemoryPlanCache,
    PlanCache,
    RedisPlanCache,
)
from identity_plan_kit.plans.cache.user_plan_cache import (
    InMemoryUserPlanCache,
    RedisUserPlanCache,
    UserPlanCache,
)
from identity_plan_kit.plans.domain.entities import Plan

pytestmark = pytest.mark.anyio

if "redis.asyncio" not in sys.modules:
    pytest.skip("redis not installed", allow_module_level=True)

import redis.asyncio as redis  # noqa: E402


def _make_plan(code: str) -> Plan:
    return Plan(id=uuid4(), code=code, name=f"Plan {code}")


def _make_cache() -> tuple[RedisPlanCache, AsyncMock]:
    cache = RedisPlanCache(ttl_seconds=300)
    mock_client = AsyncMock()
    cache._client = mock_client  # type: ignore[assignment]
    return cache, mock_client


def _install_pipeline(mock_client: AsyncMock) -> MagicMock:
    """Wire ``mock_client.pipeline()`` to a faithful async-context pipeline.

    invalidate() batches its writes through a Redis pipeline. The queuing
    methods (setex/delete) are synchronous in redis-py and return the pipeline;
    only ``execute()`` is awaited. Returns the pipe mock for assertions.
    """
    pipe = MagicMock()
    pipe.setex = MagicMock(return_value=pipe)
    pipe.delete = MagicMock(return_value=pipe)
    pipe.execute = AsyncMock(return_value=[])
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=pipe)
    cm.__aexit__ = AsyncMock(return_value=False)
    mock_client.pipeline = MagicMock(return_value=cm)
    return pipe


class TestRedisSetAllStaleWritePrevention:
    """set_all() must use the same Lua timestamp check as set()."""

    async def test_set_all_routes_through_lua_timestamp_check(self) -> None:
        cache, mock_client = _make_cache()
        mock_client.eval = AsyncMock(return_value=1)

        plans = [_make_plan("free"), _make_plan("pro")]
        result = await cache.set_all(plans, fetched_at=123.5)

        assert result is True
        first_call = mock_client.eval.call_args_list[0][0]
        assert first_call[0] == RedisPlanCache.LUA_SET_WITH_TIMESTAMP_CHECK
        assert first_call[1] == 3
        assert first_call[2] == cache._make_key(ALL_PLANS_KEY)
        assert first_call[3] == cache._make_global_invalidation_key()
        assert first_call[4] == cache._make_invalidation_key(ALL_PLANS_KEY)
        assert first_call[7] == "123.5"

        # Individual plans also written through the Lua script
        assert mock_client.eval.await_count == 1 + len(plans)

    async def test_set_all_rejected_when_stale(self) -> None:
        """Lua returning 0 (stale fetch) must reject the list write."""
        cache, mock_client = _make_cache()
        mock_client.eval = AsyncMock(return_value=0)

        result = await cache.set_all([_make_plan("free")], fetched_at=1.0)

        assert result is False
        # Rejected list write short-circuits — no individual plan writes
        assert mock_client.eval.await_count == 1

    async def test_invalidate_bumps_all_plans_invalidation_stamp(self) -> None:
        """invalidate('pro') must also stamp the all-plans invalidation key."""
        cache, mock_client = _make_cache()
        pipe = _install_pipeline(mock_client)

        before = time.time()
        await cache.invalidate("pro")
        after = time.time()

        setex_keys = [call[0][0] for call in pipe.setex.call_args_list]
        assert cache._make_invalidation_key("pro") in setex_keys
        assert cache._make_invalidation_key(ALL_PLANS_KEY) in setex_keys

        # Stamps are wall-clock (comparable across hosts), not monotonic
        for call in pipe.setex.call_args_list:
            stamp = float(call[0][2])
            assert before <= stamp <= after


class TestClockSourceMatchesBackend:
    """Redis backends use wall clock; in-memory backends use monotonic."""

    async def test_redis_caches_use_wall_clock(self) -> None:
        plan_cache = RedisPlanCache(ttl_seconds=300)
        user_plan_cache = RedisUserPlanCache(ttl_seconds=300)

        for cache in (plan_cache, user_plan_cache):
            ts = cache.get_fetch_timestamp()
            assert abs(ts - time.time()) < 5.0

    async def test_in_memory_caches_use_monotonic(self) -> None:
        plan_cache = InMemoryPlanCache(ttl_seconds=300)
        user_plan_cache = InMemoryUserPlanCache(ttl_seconds=300)

        for cache in (plan_cache, user_plan_cache):
            ts = cache.get_fetch_timestamp()
            assert abs(ts - time.monotonic()) < 5.0

    async def test_facade_delegates_clock_to_backend(self) -> None:
        redis_facade = PlanCache(ttl_seconds=300, redis_url="redis://localhost:6379/0")
        assert abs(redis_facade.get_fetch_timestamp() - time.time()) < 5.0

        memory_facade = PlanCache(ttl_seconds=300)
        assert abs(memory_facade.get_fetch_timestamp() - time.monotonic()) < 5.0

        redis_up_facade = UserPlanCache(ttl_seconds=300, redis_url="redis://localhost:6379/0")
        assert abs(redis_up_facade.get_fetch_timestamp() - time.time()) < 5.0

        memory_up_facade = UserPlanCache(ttl_seconds=300)
        assert abs(memory_up_facade.get_fetch_timestamp() - time.monotonic()) < 5.0


class TestResponseErrorGracefulDegradation:
    """redis.ResponseError must not propagate out of RedisPlanCache."""

    async def test_response_error_returns_none_and_records_one_failure(self) -> None:
        cache, _mock_client = _make_cache()

        async def _oom() -> None:
            raise redis.ResponseError("OOM command not allowed")

        result = await cache._execute_with_retry("get", _oom)

        assert result is None
        assert cache._circuit_failures == 1

    async def test_get_returns_none_on_response_error(self) -> None:
        cache, mock_client = _make_cache()
        mock_client.get = AsyncMock(side_effect=redis.ResponseError("OOM"))

        result = await cache.get("pro")

        assert result is None


class TestRecordSuccessResetsFailuresWhileClosed:
    """A success in CLOSED state must reset the failure counter so the
    Nth failure ever (accumulated over days) cannot spuriously open the
    circuit. Mirrors the RedisPermissionCache fix."""

    async def test_plan_cache_reset(self) -> None:
        cache, _ = _make_cache()
        cache._circuit_failures = cache.CIRCUIT_FAILURE_THRESHOLD - 1

        await cache._record_success()

        assert cache._circuit_failures == 0

    async def test_user_plan_cache_reset(self) -> None:
        cache = RedisUserPlanCache(ttl_seconds=300)
        cache._client = AsyncMock()  # type: ignore[assignment]
        cache._circuit_failures = cache.CIRCUIT_FAILURE_THRESHOLD - 1

        await cache._record_success()

        assert cache._circuit_failures == 0


class TestInMemoryPlanCacheBounded:
    """InMemoryPlanCache must evict oldest entries past max_entries."""

    async def test_lru_eviction_bounds_cache(self) -> None:
        cache = InMemoryPlanCache(ttl_seconds=300, max_entries=3)

        for i in range(5):
            await cache.set(f"plan_{i}", _make_plan(f"plan_{i}"))

        assert cache.size == 3
        # Oldest entries evicted
        assert await cache.get("plan_0") is None
        assert await cache.get("plan_1") is None
        # Newest survive
        assert await cache.get("plan_2") is not None
        assert await cache.get("plan_4") is not None
