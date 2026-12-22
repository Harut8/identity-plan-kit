"""What users see while Redis or Postgres is away, and after it comes back.

A TCP proxy stands between the kit and the server, so the outage is a real one: refused
connections, dropped sockets, and pooled connections that died unnoticed.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

import pytest
from sqlalchemy import text

from identity_plan_kit import IdentityPlanKit
from identity_plan_kit.auth.uow import AuthUnitOfWork
from identity_plan_kit.shared import constants
from identity_plan_kit.shared.rate_limiter import get_rate_limiter

from .conftest import KitFactory
from .support import (
    FEATURE,
    FREE_LIMIT,
    TcpProxy,
    World,
    bearer,
    browser,
    build_app,
    days,
    google_account,
    seed,
    today,
)


async def _proxy(url: str) -> TcpProxy:
    parts = urlsplit(url)
    assert parts.hostname
    assert parts.port
    return TcpProxy(parts.hostname, parts.port)


def _through(proxy: TcpProxy, url: str) -> str:
    parts = urlsplit(url)
    credentials = f"{parts.username}:{parts.password}@" if parts.username else ""
    return parts._replace(netloc=f"{credentials}127.0.0.1:{proxy.port}").geturl()


@pytest.fixture
async def redis_link(redis_url: str) -> AsyncIterator[TcpProxy]:
    async with await _proxy(redis_url) as proxy:
        yield proxy


@pytest.fixture
async def postgres_link(db_url: str) -> AsyncIterator[TcpProxy]:
    async with await _proxy(db_url) as proxy:
        yield proxy


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same retries and circuit breaker, without the seconds of backoff."""
    for module in (
        "auth.cache.auth_cache",
        "rbac.cache.permission_cache",
        "plans.cache.plan_cache",
        "plans.cache.user_plan_cache",
        "shared.state_store",
    ):
        monkeypatch.setattr(f"identity_plan_kit.{module}.REDIS_RETRY_BASE_DELAY", 0.01)
    assert constants.REDIS_RETRY_ATTEMPTS == 3


async def _refresh_token(kit: IdentityPlanKit, monkeypatch: pytest.MonkeyPatch) -> str:
    async def _authenticate(_code: str) -> object:
        return google_account("outage@example.com")

    monkeypatch.setattr(kit.auth_service.google_oauth, "authenticate", _authenticate)
    _, _, refresh = await kit.auth_service.authenticate_google("code")
    return refresh


class TestRedisOutage:
    @pytest.fixture
    async def linked(
        self, start_kit: KitFactory, redis_url: str, redis_link: TcpProxy
    ) -> tuple[IdentityPlanKit, World]:
        kit = await start_kit(redis_url=_through(redis_link, redis_url), require_redis=False)
        return kit, await seed(kit)

    async def test_guards_and_quotas_keep_working(
        self, linked: tuple[IdentityPlanKit, World], redis_link: TcpProxy
    ) -> None:
        kit, world = linked
        await world.grant("user", await world.permission("reports:read"))
        user_id = await world.user("free")
        headers = bearer(user_id)
        async with browser(build_app(kit)) as client:
            assert (await client.get("/reports", headers=headers)).status_code == 200
            await redis_link.cut()

            assert (await client.get("/reports", headers=headers)).status_code == 200
            assert (await client.get("/admins", headers=headers)).status_code == 403
            keyed = headers | {"X-Idempotency-Key": "outage"}
            statuses = [
                (await client.post("/generate", headers=keyed)).status_code
                for _ in range(FREE_LIMIT + 1)
            ]
            # Without Redis a key cannot be remembered, but the limit still holds.
            assert statuses == [200] * FREE_LIMIT + [429]

            await redis_link.restore()
            assert (await client.get("/reports", headers=headers)).status_code == 200
        assert await world.total_usage(user_id) == FREE_LIMIT

    @pytest.mark.parametrize("path", ["/auth/me", "/auth/profile", "/plans", "/plans/features"])
    async def test_the_kits_own_endpoints_keep_working(
        self, linked: tuple[IdentityPlanKit, World], redis_link: TcpProxy, path: str
    ) -> None:
        kit, world = linked
        headers = bearer(await world.user("free"))
        async with browser(build_app(kit)) as client:
            assert (await client.get(path, headers=headers)).status_code == 200
            await redis_link.cut()
            assert (await client.get(path, headers=headers)).status_code == 200

    async def test_a_required_redis_makes_limited_routes_answer_503(
        self, start_kit: KitFactory, redis_url: str, redis_link: TcpProxy
    ) -> None:
        """Counting per process instead would multiply the limits by the number of instances."""
        kit = await start_kit(redis_url=_through(redis_link, redis_url), require_redis=True)
        async with browser(build_app(kit)) as client:
            assert (await client.get("/plans")).status_code == 200
            await redis_link.cut()
            for _ in range(2):
                response = await client.get("/plans")
                assert response.status_code == 503
                assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
                assert int(response.headers["Retry-After"]) > 0
            await redis_link.restore()
            get_rate_limiter()._retry_at = 0.0  # type: ignore[attr-defined]
            assert (await client.get("/plans")).status_code == 200

    async def test_a_restarted_redis_costs_no_request(
        self, start_kit: KitFactory, redis_url: str, redis_link: TcpProxy
    ) -> None:
        """The pooled connection is dead, Redis itself is back."""
        kit = await start_kit(redis_url=_through(redis_link, redis_url), require_redis=True)
        async with browser(build_app(kit)) as client:
            assert (await client.get("/plans")).status_code == 200
            await redis_link.cut()
            await redis_link.restore()
            assert (await client.get("/plans")).status_code == 200

    async def test_the_in_memory_limit_still_limits(
        self, start_kit: KitFactory, redis_url: str, redis_link: TcpProxy
    ) -> None:
        kit = await start_kit(
            redis_url=_through(redis_link, redis_url), require_redis=False, rate_limit_plans="2/minute"
        )
        async with browser(build_app(kit)) as client:
            await redis_link.cut()
            statuses = [(await client.get("/plans")).status_code for _ in range(3)]
        assert statuses == [200, 200, 429]

    async def test_a_slow_redis_does_not_freeze_the_other_requests(
        self, linked: tuple[IdentityPlanKit, World], redis_link: TcpProxy
    ) -> None:
        """One instance serves all its requests from one event loop."""
        kit, _ = linked
        async with browser(build_app(kit)) as client:
            await client.get("/plans")
            redis_link.stall_for(2)
            await asyncio.sleep(0.1)
            waiting = asyncio.create_task(client.get("/plans"))
            longest = 0.0
            loop = asyncio.get_running_loop()
            while not waiting.done():
                before = loop.time()
                await asyncio.sleep(0.01)
                longest = max(longest, loop.time() - before)
            assert (await waiting).status_code == 200
        assert longest < 0.5

    async def test_a_session_survives_the_outage(
        self,
        linked: tuple[IdentityPlanKit, World],
        redis_link: TcpProxy,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The refresh may fail while Redis is away, but must not end the session."""
        kit, _ = linked
        refresh = await _refresh_token(kit, monkeypatch)
        async with browser(build_app(kit)) as client:
            client.cookies.set("refresh_token", refresh)
            await redis_link.cut()
            for _ in range(3):
                response = await client.post("/auth/refresh")
                assert response.status_code != 401
                if response.status_code == 200:
                    client.cookies.clear()
                    client.cookies.set("refresh_token", response.cookies["refresh_token"])
            await redis_link.restore()
            assert (await client.post("/auth/refresh")).status_code == 200

    async def test_health_reports_an_optional_redis_as_degraded(
        self, linked: tuple[IdentityPlanKit, World], redis_link: TcpProxy
    ) -> None:
        kit, _ = linked
        async with browser(build_app(kit)) as client:
            await redis_link.cut()
            assert (await client.get("/health/live")).status_code == 200
            assert (await client.get("/health/ready")).status_code == 200
            body = (await client.get("/health")).json()
            assert "degraded" in str(body).lower()

    async def test_health_takes_an_instance_without_its_required_redis_out(
        self, start_kit: KitFactory, redis_url: str, redis_link: TcpProxy
    ) -> None:
        kit = await start_kit(redis_url=_through(redis_link, redis_url), require_redis=True)
        async with browser(build_app(kit)) as client:
            assert (await client.get("/health/ready")).status_code == 200
            await redis_link.cut()
            assert (await client.get("/health/ready")).status_code == 503
            assert (await client.get("/health/live")).status_code == 200

    async def test_a_required_redis_stops_the_start(
        self, start_kit: KitFactory, redis_url: str, redis_link: TcpProxy
    ) -> None:
        url = _through(redis_link, redis_url)
        await redis_link.cut()
        with pytest.raises(Exception, match=r"(?i)connect"):
            await start_kit(redis_url=url, require_redis=True)

    async def test_an_optional_redis_does_not_stop_the_start(
        self, start_kit: KitFactory, redis_url: str, redis_link: TcpProxy
    ) -> None:
        """config.require_redis: "Set explicitly to False to allow in-memory fallback"."""
        url = _through(redis_link, redis_url)
        await redis_link.cut()
        kit = await start_kit(redis_url=url, require_redis=False)
        world = await seed(kit)
        assert await kit.plan_service.check_feature_access(await world.user("free"), FEATURE)

    async def test_a_plan_cancelled_during_the_outage_stays_cancelled(
        self, linked: tuple[IdentityPlanKit, World], redis_link: TcpProxy
    ) -> None:
        """Redis kept the cached plan; the invalidation never arrived."""
        kit, world = linked
        user_id = await world.user("free", ends_at=today() + days(30))
        assert await kit.plan_service.check_feature_access(user_id, FEATURE)
        await redis_link.cut()
        assert await kit.plan_service.cancel_plan(user_id, immediate=True)
        await redis_link.restore()
        assert not await kit.plan_service.check_feature_access(user_id, FEATURE)

    @pytest.mark.parametrize("scope", ["one", "all"])
    @pytest.mark.parametrize("cache", ["auth", "permission", "plan", "user_plan"])
    async def test_no_cache_serves_what_was_invalidated_during_the_outage(
        self, linked: tuple[IdentityPlanKit, World], redis_link: TcpProxy, cache: str, scope: str
    ) -> None:
        kit, world = linked
        user_id = await world.user("free")
        user_plan, plan = await kit.plan_service.get_user_plan_with_details(user_id)
        async with AuthUnitOfWork(kit.session_factory) as uow:
            user = await uow.users.get_by_id(user_id)
        backend, key, value = {
            "auth": (kit.auth_cache, user_id, (user,)),
            "permission": (kit.permission_cache, user_id, ({"reports:read"},)),
            "plan": (kit.plan_cache, "free", (plan,)),
            "user_plan": (kit.user_plan_cache, user_id, (user_plan, plan)),
        }[cache]
        assert backend is not None
        await backend.invalidate(key)
        assert await backend.set(key, *value)
        assert await backend.get(key) is not None
        await redis_link.cut()
        await (backend.invalidate(key) if scope == "one" else backend.invalidate_all())
        await redis_link.restore()

        assert await backend.get(key) is None
        # Once the missed invalidation is through, the cache works as usual.
        assert await backend.set(key, *value)
        assert await backend.get(key) is not None


class TestPostgresOutage:
    @pytest.fixture
    async def linked(
        self, start_kit: KitFactory, db_url: str, postgres_link: TcpProxy
    ) -> tuple[IdentityPlanKit, World]:
        kit = await start_kit(db_url=_through(postgres_link, db_url), environment="production")
        return kit, await seed(kit)

    async def test_an_outage_is_a_server_error_that_ends_by_itself(
        self, linked: tuple[IdentityPlanKit, World], postgres_link: TcpProxy
    ) -> None:
        kit, world = linked
        user_id = await world.user("free")
        headers = bearer(user_id) | {"X-Idempotency-Key": "during-outage"}
        async with browser(build_app(kit)) as client:
            await postgres_link.cut()
            for method, path in (("GET", "/auth/me"), ("GET", "/plans"), ("POST", "/generate")):
                response = await client.request(method, path, headers=headers)
                # 401 or 402 would sign the user out or tell them to pay.
                assert response.status_code >= 500, path
                body = response.text.lower()
                assert not [leak for leak in ("asyncpg", "127.0.0.1", "select") if leak in body]
            assert (await client.get("/health/live")).status_code == 200
            assert (await client.get("/health/ready")).status_code == 503

            await postgres_link.restore()
            assert (await client.get("/health/ready")).status_code == 200
            # The failed charge took nothing and left its key usable.
            assert (await client.post("/generate", headers=headers)).status_code == 200
        assert await world.total_usage(user_id) == 1

    async def test_a_refresh_that_failed_can_be_repeated(
        self,
        linked: tuple[IdentityPlanKit, World],
        postgres_link: TcpProxy,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        kit, _ = linked
        refresh = await _refresh_token(kit, monkeypatch)
        async with browser(build_app(kit)) as client:
            client.cookies.set("refresh_token", refresh)
            await postgres_link.cut()
            response = await client.post("/auth/refresh")
            assert response.status_code >= 500
            assert "set-cookie" not in response.headers
            await postgres_link.restore()
            assert (await client.post("/auth/refresh")).status_code == 200

    async def test_idle_connections_killed_by_a_restart_are_replaced(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id = await world.user("free")
        await asyncio.gather(*(kit.plan_service.get_user_plan(user_id) for _ in range(10)))
        async with kit.session_factory() as session:
            await session.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid()"
                )
            )
        await asyncio.sleep(0.3)  # the signal is asynchronous; let the sockets close
        plans = await asyncio.gather(*(kit.plan_service.get_user_plan(user_id) for _ in range(10)))
        assert {plan.plan_code for plan in plans} == {"free"}

    async def test_a_charge_lost_before_its_commit_is_not_remembered(
        self,
        linked: tuple[IdentityPlanKit, World],
        postgres_link: TcpProxy,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The connection drops between the counter update and the commit."""
        kit, world = linked
        user_id = await world.user("free")
        from identity_plan_kit.plans.uow import PlansUnitOfWork

        commit = PlansUnitOfWork.commit

        async def _drop_then_commit(self: PlansUnitOfWork) -> None:
            await postgres_link.cut()
            await commit(self)

        with monkeypatch.context() as patch:
            patch.setattr(PlansUnitOfWork, "commit", _drop_then_commit)
            with pytest.raises(Exception, match=r"(?i)connection"):
                await kit.plan_service.charge_quota(user_id, FEATURE, idempotency_key="k")

        await postgres_link.restore()
        _, charged = await kit.plan_service.charge_quota(user_id, FEATURE, idempotency_key="k")
        assert charged is True
        assert await world.total_usage(user_id) == 1
