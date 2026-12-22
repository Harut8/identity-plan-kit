"""A cancelled half-open probe must free its slot, or the circuit never closes again."""

import asyncio
import contextlib
import importlib
from typing import Any

import pytest

from identity_plan_kit.shared.circuit_breaker import CircuitBreaker, CircuitState

REDIS_CLIENTS = [
    ("shared.state_store", "RedisStateStore", "RedisCircuitState"),
    ("auth.cache.auth_cache", "RedisAuthCache", "CacheCircuitState"),
    ("plans.cache.plan_cache", "RedisPlanCache", "CacheCircuitState"),
    ("plans.cache.user_plan_cache", "RedisUserPlanCache", "CacheCircuitState"),
    ("rbac.cache.permission_cache", "RedisPermissionCache", "CacheCircuitState"),
]


async def _cancel_probe(call: Any) -> None:
    probe = asyncio.create_task(call)
    await asyncio.sleep(0.01)
    probe.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await probe


@pytest.mark.parametrize(("module", "client", "states"), REDIS_CLIENTS)
async def test_redis_circuit_recovers(module: str, client: str, states: str) -> None:
    mod = importlib.import_module(f"identity_plan_kit.{module}")
    half_open, closed = getattr(mod, states).HALF_OPEN, getattr(mod, states).CLOSED
    redis = getattr(mod, client)()
    redis._circuit_state = half_open

    async def ok() -> str:
        return "ok"

    for _ in range(10):
        await _cancel_probe(redis._execute_with_retry("get", asyncio.sleep, 60))
    for _ in range(5):
        assert await redis._execute_with_retry("get", ok) == "ok"
    assert redis._circuit_state == closed


async def test_circuit_breaker_recovers() -> None:
    breaker = CircuitBreaker(name="t", failure_threshold=1, recovery_timeout=0.0)

    @breaker.call
    async def run(outcome: str) -> str:
        if outcome == "fail":
            raise RuntimeError
        if outcome == "hang":
            await asyncio.sleep(60)
        return outcome

    with pytest.raises(RuntimeError):
        await run("fail")
    for _ in range(10):
        await _cancel_probe(run("hang"))
    for _ in range(5):
        assert await run("ok") == "ok"
    assert breaker.state == CircuitState.CLOSED
