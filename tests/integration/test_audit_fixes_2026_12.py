"""Regressions for the December 2026 audit, against real Postgres, HTTP and admin forms."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import httpx2
import pytest
from fastapi import FastAPI, HTTPException
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

pytest.importorskip("testcontainers")

from testcontainers.postgres import PostgresContainer

from identity_plan_kit import IdentityPlanKit
from identity_plan_kit.admin.auth import AdminAuthBackend
from identity_plan_kit.admin.views import setup_admin
from identity_plan_kit.auth.dependencies import CurrentUser
from identity_plan_kit.auth.domain.entities import TokenRevokeReason
from identity_plan_kit.auth.domain.exceptions import (
    AmbiguousEmailError,
    OAuthError,
    TokenInvalidError,
)
from identity_plan_kit.auth.models.refresh_token import RefreshTokenModel
from identity_plan_kit.auth.models.user import UserModel
from identity_plan_kit.auth.models.user_provider import UserProviderModel
from identity_plan_kit.auth.services.oauth_service import GoogleUserInfo
from identity_plan_kit.auth.uow import AuthUnitOfWork
from identity_plan_kit.config import IdentityPlanKitConfig
from identity_plan_kit.plans.dependencies import FeatureUsage
from identity_plan_kit.plans.domain.entities import PeriodType
from identity_plan_kit.plans.domain.exceptions import InvalidCustomLimitsError
from identity_plan_kit.plans.models.feature import FeatureModel
from identity_plan_kit.plans.models.feature_usage import FeatureUsageModel
from identity_plan_kit.plans.models.plan import PlanModel
from identity_plan_kit.plans.models.plan_limit import PlanLimitModel
from identity_plan_kit.plans.models.user_plan import UserPlanModel
from identity_plan_kit.plans.uow import PlansUnitOfWork
from identity_plan_kit.rbac.models.role import RoleModel
from identity_plan_kit.shared.circuit_breaker import CircuitState
from identity_plan_kit.shared.database import Base
from identity_plan_kit.shared.graceful_shutdown import ServiceMode, get_shutdown_state
from identity_plan_kit.shared.lockout import LockoutConfig
from identity_plan_kit.shared.security import create_access_token, hash_password, hash_token
from identity_plan_kit.shared.state_store import RedisCircuitState, RedisStateStore

SECRET = "audit-test-secret-key-at-least-32-characters"  # noqa: S105
ROOT = ("root@example.com", "Root-password-123!")
VIEWER = ("viewer@example.com", "Viewer-password-123!")
FEATURE = "api_calls"
LIFETIME = date(2100, 12, 31)


def today() -> date:
    return datetime.now(UTC).date()


def days(count: int) -> timedelta:
    return timedelta(days=count)


@pytest.fixture(scope="module")
def database_url() -> Generator[str, None, None]:
    with PostgresContainer("postgres:17-alpine") as container:
        yield container.get_connection_url().replace("psycopg2", "asyncpg")


@pytest.fixture
async def db_engine(database_url: str) -> AsyncGenerator[AsyncEngine, None]:
    engine = create_async_engine(database_url, pool_size=10, max_overflow=20)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


class World:
    """A running kit with two plans (free: 3/day, pro: 100/month) and helpers around it."""

    def __init__(self, kit: IdentityPlanKit, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.kit = kit
        self.auth = kit.auth_service
        self.plans = kit.plan_service
        self.sessions = sessions
        self.ids: dict[str, UUID] = {}

    async def seed(self) -> None:
        rows: dict[str, Any] = {
            "user_role": RoleModel(code="user", name="User"),
            "admin_role": RoleModel(code="admin", name="Admin"),
            "free": PlanModel(code="free", name="Free"),
            "pro": PlanModel(code="pro", name="Pro"),
            "feature": FeatureModel(code=FEATURE, name="API calls"),
        }
        await self.add(*rows.values())
        self.ids = {name: row.id for name, row in rows.items()}
        for plan, limit, period in (("free", 3, "daily"), ("pro", 100, "monthly")):
            row = PlanLimitModel(
                plan_id=self.ids[plan],
                feature_id=self.ids["feature"],
                feature_limit=limit,
                period=period,
            )
            await self.add(row)
            self.ids[f"{plan}_limit"] = row.id

    async def add(self, *rows: Any) -> None:
        async with self.sessions() as session, session.begin():
            session.add_all(rows)

    async def scalar(self, stmt: Any) -> Any:
        async with self.sessions() as session:
            return await session.scalar(stmt)

    async def execute(self, stmt: Any) -> None:
        async with self.sessions() as session, session.begin():
            await session.execute(stmt)

    async def user(self, plan: str | None = None, **fields: Any) -> UUID:
        values: dict[str, Any] = {
            "email": f"{uuid4().hex[:12]}@example.com",
            "role_id": self.ids["user_role"],
            "display_name": "Audit",
            "is_active": True,
            "is_verified": True,
        }
        model = UserModel(**(values | fields))
        await self.add(model)
        if plan:
            await self.plans.assign_plan(model.id, plan)
        return model.id

    async def viewer(self) -> UUID:
        """A database admin who can sign in to the panel."""
        return await self.user(
            email=VIEWER[0],
            role_id=self.ids["admin_role"],
            password_hash=hash_password(VIEWER[1]),
        )

    async def login(self, user_id: UUID) -> str:
        async with AuthUnitOfWork(self.sessions) as uow:
            user = await uow.users.get_by_id(user_id)
            assert user is not None
            _, refresh = await self.auth._create_and_store_tokens(user=user, token_repo=uow.tokens)
        return refresh

    async def refresh(self, token: str) -> str:
        return (await self.auth.refresh_tokens(token))[2]

    async def set_token(self, token: str, **values: Any) -> None:
        await self.execute(
            update(RefreshTokenModel)
            .where(RefreshTokenModel.token_hash == hash_token(token))
            .values(**values)
        )

    async def is_live(self, token: str) -> bool:
        return (
            await self.scalar(
                select(RefreshTokenModel.revoked_at).where(
                    RefreshTokenModel.token_hash == hash_token(token)
                )
            )
        ) is None

    async def live_tokens(self, user_id: UUID) -> int:
        return await self.scalar(
            select(func.count())
            .select_from(RefreshTokenModel)
            .where(RefreshTokenModel.user_id == user_id, RefreshTokenModel.revoked_at.is_(None))
        )

    async def usage_rows(self, user_id: UUID) -> list[int]:
        async with self.sessions() as session:
            return list(
                await session.scalars(
                    select(FeatureUsageModel.feature_usage)
                    .join(UserPlanModel, UserPlanModel.id == FeatureUsageModel.user_plan_id)
                    .where(UserPlanModel.user_id == user_id)
                    .order_by(FeatureUsageModel.id)
                )
            )

    async def set_free_limit(self, **values: Any) -> None:
        await self.execute(
            update(PlanLimitModel)
            .where(PlanLimitModel.id == self.ids["free_limit"])
            .values(**values)
        )
        await self.kit.plan_cache.invalidate_all()
        await self.kit.user_plan_cache.invalidate_all()


def make_config(database_url: str, **overrides: Any) -> IdentityPlanKitConfig:
    settings: dict[str, Any] = {
        "database_url": database_url,
        "secret_key": SECRET,
        "google_client_id": "test-client-id",
        "google_client_secret": "test-client-secret",
        "google_redirect_uri": "http://test/auth/google/callback",
        "cookie_secure": False,
        "seed_required_defaults": False,
        "configure_logging": False,
    }
    return IdentityPlanKitConfig(**(settings | overrides))


@pytest.fixture
async def world(database_url: str, db_engine: AsyncEngine) -> AsyncGenerator[World, None]:
    state = get_shutdown_state()
    state.mode = ServiceMode.NORMAL
    state.shutdown_started_at = None
    sessions = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    kit = IdentityPlanKit(make_config(database_url), session_factory=sessions)
    await kit.startup()
    world = World(kit, sessions)
    await world.seed()
    yield world
    await kit.shutdown()


@pytest.fixture
def backend(world: World) -> AdminAuthBackend:
    return AdminAuthBackend(
        secret_key=SECRET,
        admin_email=ROOT[0],
        admin_password=ROOT[1],
        session_factory=world.sessions,
    )


@pytest.fixture
def app(world: World, db_engine: AsyncEngine, backend: AdminAuthBackend) -> FastAPI:
    app = FastAPI()
    world.kit.setup(app)

    @app.post("/generate")
    async def generate(
        user: CurrentUser,  # noqa: ARG001
        usage: FeatureUsage(FEATURE, consume=1, refund_on_error=True),  # type: ignore[valid-type]
        fail: bool = False,
    ) -> dict[str, int]:
        if fail:
            raise HTTPException(status_code=502, detail="provider timeout")
        return {"used": usage.used}

    setup_admin(
        app,
        db_engine,
        authentication_backend=backend,
        auth_cache=world.kit.auth_cache,
        plan_cache=world.kit.plan_cache,
        user_plan_cache=world.kit.user_plan_cache,
    )
    return app


@pytest.fixture
async def client(app: FastAPI) -> AsyncGenerator[AsyncClient, None]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def admin_login(client: AsyncClient, who: tuple[str, str] = ROOT) -> bool:
    await client.post("/admin/login", data={"username": who[0], "password": who[1]})
    return (await client.get("/admin/")).status_code == 200


async def submit(client: AsyncClient, path: str, **data: str) -> httpx2.Response:
    """Submit an admin form as the browser does, with the token the page carries, if any."""
    page = await client.get(path)
    assert page.status_code == 200, page.text
    token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page.text)
    extra = {"csrf_token": token.group(1)} if token else {}
    return await client.post(path, data={"save": "Save", **extra, **data})


def google_user(email: str, sub: str) -> GoogleUserInfo:
    return GoogleUserInfo(
        id=sub,
        email=email,
        email_verified=True,
        name="Audit",
        given_name=None,
        family_name=None,
        picture=None,
    )


# =============================================================================
# Sessions
# =============================================================================


class TestLogoutEndsTheWholeSession:
    async def test_with_a_token_that_was_already_rotated(self, world: World) -> None:
        user_id = await world.user()
        old, other_device = await world.login(user_id), await world.login(user_id)
        new = await world.refresh(old)

        await world.auth.logout(user_id, refresh_token=old)

        assert not await world.is_live(new)
        assert await world.is_live(other_device)

    async def test_over_http_with_only_a_rotated_cookie(
        self, world: World, client: AsyncClient
    ) -> None:
        old = await world.login(await world.user())
        new = await world.refresh(old)
        response = await client.post("/auth/logout", headers={"Cookie": f"refresh_token={old}"})
        assert response.status_code == 204
        assert not await world.is_live(new)

    async def test_a_logged_out_token_cannot_log_out_again(
        self, world: World, client: AsyncClient
    ) -> None:
        token = await world.login(user_id := await world.user())
        await world.auth.logout(user_id, refresh_token=token)
        response = await client.post("/auth/logout", headers={"Cookie": f"refresh_token={token}"})
        assert response.status_code == 401

    @pytest.mark.parametrize("rotations", [0, 1, 2])
    async def test_for_a_session_older_than_families(self, world: World, rotations: int) -> None:
        user_id = await world.user()
        first = await world.login(user_id)
        await world.set_token(first, family_id=None)
        latest = first
        for _ in range(rotations):
            latest = await world.refresh(latest)

        await world.auth.logout(user_id, refresh_token=first)
        assert not await world.is_live(latest)

    async def test_a_replay_after_logout_is_not_reported_as_theft(self, world: World) -> None:
        user_id = await world.user()
        old = await world.login(user_id)
        new = await world.refresh(old)
        await world.auth.logout(user_id, refresh_token=new)
        await world.set_token(old, revoked_at=datetime.now(UTC) - days(1))

        with (
            patch(
                "identity_plan_kit.auth.services.auth_service.audit_token_reuse_detected"
            ) as audit,
            patch("identity_plan_kit.auth.services.auth_service.get_state_store") as store,
        ):
            store.return_value = AsyncMock(get=AsyncMock(return_value=None))
            with pytest.raises(TokenInvalidError):
                await world.refresh(old)
        audit.assert_not_called()

    async def test_a_replay_in_a_live_session_still_is(self, world: World) -> None:
        old = await world.login(await world.user())
        new = await world.refresh(old)
        await world.set_token(old, revoked_at=datetime.now(UTC) - days(1))
        with (
            patch(
                "identity_plan_kit.auth.services.auth_service.audit_token_reuse_detected"
            ) as audit,
            patch("identity_plan_kit.auth.services.auth_service.get_state_store") as store,
        ):
            store.return_value = AsyncMock(get=AsyncMock(return_value=None))
            with pytest.raises(TokenInvalidError):
                await world.refresh(old)
        audit.assert_called_once()
        assert not await world.is_live(new)


class TestLogoutRacingARefresh:
    @pytest.mark.parametrize("everywhere", [True, False])
    async def test_the_token_being_issued_is_revoked_too(
        self, world: World, everywhere: bool
    ) -> None:
        user_id = await world.user()
        token = await world.login(user_id)
        inserted, commit = asyncio.Event(), asyncio.Event()
        issue = world.auth._create_and_store_tokens

        async def slow_issue(*args: Any, **kwargs: Any) -> Any:
            result = await issue(*args, **kwargs)
            inserted.set()
            await commit.wait()
            return result

        with patch.object(world.auth, "_create_and_store_tokens", slow_issue):
            refresh = asyncio.create_task(world.refresh(token))
            await inserted.wait()
            logout = asyncio.create_task(
                world.auth.logout(user_id, refresh_token=token, everywhere=everywhere)
            )
            await asyncio.sleep(0.3)  # the logout reaches the lock while the refresh is open
            commit.set()
            await asyncio.wait_for(asyncio.gather(refresh, logout), 10)

        assert await world.live_tokens(user_id) == 0

    async def test_many_at_once_do_not_deadlock(self, world: World) -> None:
        user_id = await world.user()
        for _ in range(5):
            tokens = [await world.login(user_id) for _ in range(6)]
            results = await asyncio.wait_for(
                asyncio.gather(
                    *(world.refresh(token) for token in tokens),
                    *(world.auth.logout(user_id, refresh_token=token) for token in tokens[:3]),
                    world.auth.logout(user_id, everywhere=True),
                    world.refresh(tokens[0]),
                    return_exceptions=True,
                ),
                30,
            )
            errors = [r for r in results if isinstance(r, Exception)]
            assert all(isinstance(e, TokenInvalidError) for e in errors), errors
            await world.auth.logout(user_id, everywhere=True)
            assert await world.live_tokens(user_id) == 0


class TestLogoutCookies:
    async def test_cookies_are_deleted_with_the_attributes_they_were_set_with(
        self, world: World, database_url: str
    ) -> None:
        kit = IdentityPlanKit(
            make_config(database_url, cookie_secure=True, cookie_samesite="none"),
            session_factory=world.sessions,
        )
        await kit.startup()
        app = FastAPI()
        kit.setup(app)
        token = await world.login(await world.user())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
            response = await client.post(
                "/auth/logout", headers={"Cookie": f"refresh_token={token}"}
            )
        await kit.shutdown()
        cookies = [c.lower() for c in response.headers.get_list("set-cookie")]
        assert len(cookies) == 2
        for cookie in cookies:
            assert "secure" in cookie
            assert "httponly" in cookie
            assert "samesite=none" in cookie


# =============================================================================
# Google sign-in
# =============================================================================


class TestGoogleIdentity:
    async def _sign_in(self, world: World, email: str, sub: str) -> UUID:
        with patch.object(
            world.auth._google_oauth, "authenticate", AsyncMock(return_value=google_user(email, sub))
        ):
            return (await world.auth.authenticate_google("code"))[0].id

    async def test_another_google_account_with_the_same_email_is_refused(
        self, world: World
    ) -> None:
        user_id = await self._sign_in(world, "reused@example.com", "sub-1")
        with pytest.raises(OAuthError):
            await self._sign_in(world, "reused@example.com", "sub-2")
        subs = await world.scalar(
            select(func.array_agg(UserProviderModel.external_user_id)).where(
                UserProviderModel.user_id == user_id
            )
        )
        assert subs == ["sub-1"]
        assert await self._sign_in(world, "reused@example.com", "sub-1") == user_id

    async def test_a_user_without_a_google_identity_is_still_linked(self, world: World) -> None:
        user_id = await world.user(email="invited@example.com")
        assert await self._sign_in(world, "invited@example.com", "sub-1") == user_id

    async def test_parallel_first_sign_ins_of_an_invited_user_all_succeed(
        self, world: World
    ) -> None:
        for i in range(10):
            email = f"invited{i}@example.com"
            user_id = await world.user(email=email)
            assert await self._race(world, email, [f"i{i}"] * 3) == [user_id] * 3

    async def test_the_other_tab_committing_between_the_lookups(self, world: World) -> None:
        """Deterministic version of the race: the same sign-in lands in the gap."""
        async with AuthUnitOfWork(world.sessions) as uow:
            lookup = uow.users.get_by_provider

            async def late_lookup(code: str, sub: str) -> Any:
                found = await lookup(code, sub)
                if found is None:
                    await self._race(world, "gap@example.com", ["gap"])
                return found

            with patch.object(uow.users, "get_by_provider", late_lookup):
                user, created = await uow.users.get_or_create_with_provider(
                    email="gap@example.com",
                    role_id=world.ids["user_role"],
                    provider_code="google",
                    external_user_id="gap",
                )
        assert (user.email, created) == ("gap@example.com", False)

    @pytest.mark.parametrize(
        ("stored", "google"),
        [("ops@example.com", "Ops@Example.com"), ("Ops@example.com", "ops@example.com")],
    )
    async def test_casing_does_not_make_a_second_account(
        self, world: World, stored: str, google: str
    ) -> None:
        user_id = await world.user(email=stored)
        assert await self._sign_in(world, google, "ops-sub") == user_id

    async def test_new_accounts_are_stored_in_lowercase(self, world: World) -> None:
        user_id = await self._sign_in(world, "New.User@Example.com", "new-sub")
        assert (
            await world.scalar(select(UserModel.email).where(UserModel.id == user_id))
            == "new.user@example.com"
        )

    async def test_accounts_that_differ_only_in_casing_are_not_picked_at_random(
        self, world: World
    ) -> None:
        exact = await world.user(email="Dup@example.com")
        await world.user(email="dup@example.com")
        with pytest.raises(AmbiguousEmailError):
            await self._sign_in(world, "DUP@example.com", "dup-3")
        assert await self._sign_in(world, "Dup@example.com", "dup-1") == exact

    async def _race(self, world: World, email: str, subs: list[str]) -> list[Any]:
        async def create(sub: str) -> UUID:
            async with AuthUnitOfWork(world.sessions) as uow:
                user, _ = await uow.users.get_or_create_with_provider(
                    email=email,
                    role_id=world.ids["user_role"],
                    provider_code="google",
                    external_user_id=sub,
                    is_verified=True,
                )
                return user.id

        return await asyncio.gather(*(create(sub) for sub in subs), return_exceptions=True)

    async def test_racing_first_sign_ins_of_two_accounts_keep_one(self, world: World) -> None:
        for i in range(10):
            results = await self._race(world, f"race{i}@example.com", ["a", "b"])
            results = [r if isinstance(r, Exception) else "ok" for r in results]
            assert sorted(type(r).__name__ for r in results) == ["OAuthError", "str"], results
            await world.execute(UserModel.__table__.delete())

    async def test_racing_first_sign_ins_of_one_account_all_succeed(self, world: World) -> None:
        for i in range(10):
            results = await self._race(world, f"same{i}@example.com", [f"s{i}"] * 3)
            assert len(set(results)) == 1, results
            assert isinstance(results[0], UUID)


class _GoogleDown(httpx2.AsyncBaseTransport):
    def __init__(self, outcome: Exception | int) -> None:
        self.outcome, self.calls = outcome, 0

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return httpx2.Response(self.outcome, json={"error": "invalid_grant"}, request=request)


class TestGoogleOutage:
    @pytest.fixture
    def google(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        def install(outcome: Exception | int) -> _GoogleDown:
            fake = _GoogleDown(outcome)

            async def handle(_: Any, request: httpx2.Request) -> httpx2.Response:
                return await fake.handle_async_request(request)

            monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", handle)
            return fake

        return install

    @pytest.mark.parametrize(
        "outcome", [httpx2.ConnectError("refused"), httpx2.ReadTimeout("slow"), 503]
    )
    async def test_is_retried_counted_and_never_locks_the_client_out(
        self, world: World, google: Any, outcome: Any
    ) -> None:
        fake = google(outcome)
        oauth = world.auth._google_oauth
        for _ in range(12):  # past both the breaker's and the lockout's threshold
            with pytest.raises(OAuthError) as error:
                await world.auth.authenticate_google("code", ip_address="203.0.113.9")
            assert error.value.status_code == 503
        # Network errors are retried inside one counted call; a 5xx answer is not.
        retried = isinstance(outcome, Exception)
        assert fake.calls == oauth._circuit_breaker.failure_threshold * (3 if retried else 1)
        assert oauth._circuit_breaker.state == CircuitState.OPEN
        await world.auth._get_lockout_manager().check_lockout("ip:203.0.113.9", "203.0.113.9")

    async def test_a_rejected_code_still_counts_as_a_failure(
        self, world: World, google: Any
    ) -> None:
        google(400)
        with pytest.raises(OAuthError) as error:
            await world.auth.authenticate_google("bad", ip_address="203.0.113.8")
        assert error.value.status_code == 401
        manager = world.auth._get_lockout_manager()
        assert await manager.get_failure_count("ip:203.0.113.8", "203.0.113.8") == 1

    async def test_the_callback_answers_503(
        self, client: AsyncClient, google: Any
    ) -> None:
        google(httpx2.ConnectError("refused"))
        start = await client.get("/auth/google/start", follow_redirects=False)
        state = httpx2.URL(start.headers["location"]).params["state"]
        response = await client.get(
            "/auth/google/callback", params={"code": "4/0AbCdEfGhIjKlMn", "state": state}, follow_redirects=False
        )
        assert response.status_code == 503

    async def test_the_users_email_is_masked_in_the_log(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def handle(_: Any, request: httpx2.Request) -> httpx2.Response:
            body = {"sub": "1", "email": "jane.doe@example.com", "email_verified": True}
            return httpx2.Response(200, json=body, request=request)

        monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", handle)
        with patch("identity_plan_kit.auth.services.oauth_service.logger") as logger:
            await world.auth._google_oauth.get_user_info("token")
        assert logger.info.called or logger.debug.called
        assert "jane.doe" not in str(logger.mock_calls)


# =============================================================================
# Admin sign-in
# =============================================================================


class TestAdminLogin:
    async def test_failures_do_not_lock_google_sign_in(
        self, world: World, client: AsyncClient
    ) -> None:
        for _ in range(LockoutConfig().max_attempts + 1):
            assert not await admin_login(client, (VIEWER[0], "wrong"))
        await world.auth._get_lockout_manager().check_lockout(VIEWER[0], "127.0.0.1")

    async def test_the_admin_lockout_itself_works(self, world: World, client: AsyncClient) -> None:
        await world.viewer()
        for _ in range(LockoutConfig().max_attempts):
            assert not await admin_login(client, (VIEWER[0], "wrong"))
        assert not await admin_login(client, VIEWER)

    async def test_is_denied_while_the_lockout_store_is_down(
        self, client: AsyncClient
    ) -> None:
        store = RedisStateStore()
        store._client = MagicMock()
        store._circuit_state = RedisCircuitState.OPEN
        store._circuit_opened_at = datetime.now(UTC)
        with patch("identity_plan_kit.admin.auth.get_state_store", return_value=store):
            assert not await admin_login(client)

    @pytest.mark.parametrize("change", ["deactivated", "demoted"])
    async def test_a_removed_admin_loses_the_open_session(
        self, world: World, client: AsyncClient, change: str
    ) -> None:
        user_id = await world.viewer()
        assert await admin_login(client, VIEWER)
        values = {"is_active": False} if change == "deactivated" else {
            "role_id": world.ids["user_role"]
        }
        await world.execute(update(UserModel).where(UserModel.id == user_id).values(**values))
        assert (await client.get("/admin/")).status_code == 302

    @pytest.mark.parametrize("scheme", ["http", "https"])
    async def test_session_cookie_is_hardened(self, app: FastAPI, scheme: str) -> None:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url=f"{scheme}://test"
        ) as client:
            response = await client.post(
                "/admin/login", data={"username": ROOT[0], "password": ROOT[1]}
            )
            cookie = response.headers["set-cookie"].lower()
            assert (await client.get("/admin/")).status_code == 200
        assert "samesite=strict" in cookie
        assert "httponly" in cookie
        assert "path=/admin" in cookie
        assert ("secure" in cookie) is (scheme == "https")

    async def test_an_app_can_bring_its_own_session_middleware(
        self, db_engine: AsyncEngine, backend: AdminAuthBackend, world: World  # noqa: ARG002
    ) -> None:
        from starlette.middleware.sessions import SessionMiddleware

        backend.middlewares = []
        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key=SECRET, session_cookie="mine")
        setup_admin(app, db_engine, authentication_backend=backend)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert await admin_login(client)
            assert set(client.cookies.keys()) == {"mine"}


class TestAdminSessionsEndOnTheServer:
    """The cookie is only signed, so each test replays a copy of it."""

    async def _open_with(self, app: FastAPI, cookies: dict[str, str]) -> int:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", cookies=cookies
        ) as thief:
            return (await thief.get("/admin/")).status_code

    @pytest.mark.parametrize("who", [ROOT, VIEWER])
    async def test_a_copied_cookie_dies_on_sign_out(
        self, world: World, app: FastAPI, client: AsyncClient, who: tuple[str, str]
    ) -> None:
        await world.viewer()
        assert await admin_login(client, who)
        copy = dict(client.cookies)
        assert await self._open_with(app, copy) == 200
        await client.get("/admin/logout")
        assert await self._open_with(app, copy) == 302

    async def test_signing_out_leaves_other_sessions_alone(
        self, app: FastAPI, client: AsyncClient
    ) -> None:
        assert await admin_login(client)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as other:
            assert await admin_login(other)
            await client.get("/admin/logout")
            assert (await other.get("/admin/")).status_code == 200

    async def test_a_new_superadmin_password_ends_the_session(
        self, app: FastAPI, client: AsyncClient, backend: AdminAuthBackend
    ) -> None:
        from pydantic import SecretStr

        assert await admin_login(client)
        backend._admin_password = SecretStr("Changed-password-456!")
        assert await self._open_with(app, dict(client.cookies)) == 302

    @pytest.mark.parametrize("new_password", ["Changed-password-456!", None])
    async def test_a_changed_or_removed_database_password_ends_the_session(
        self, world: World, client: AsyncClient, new_password: str | None
    ) -> None:
        user_id = await world.viewer()
        assert await admin_login(client, VIEWER)
        if new_password:
            await world.auth.set_user_password(user_id, new_password)
        else:
            await world.auth.clear_user_password(user_id)
        assert (await client.get("/admin/")).status_code == 302

    async def test_a_store_outage_denies_but_keeps_the_session(self, client: AsyncClient) -> None:
        assert await admin_login(client)
        store = RedisStateStore()
        store._client = MagicMock()
        store._circuit_state = RedisCircuitState.OPEN
        store._circuit_opened_at = datetime.now(UTC)
        with patch("identity_plan_kit.admin.auth.get_state_store", return_value=store):
            assert (await client.get("/admin/")).status_code == 302
        assert (await client.get("/admin/")).status_code == 200


class TestPasswordHashingLeavesTheEventLoopFree:
    async def test_other_work_runs_during_a_sign_in(
        self, world: World, client: AsyncClient
    ) -> None:
        import threading

        from identity_plan_kit.shared import security

        await world.viewer()
        threads: list[bool] = []
        real = security.verify_password

        def spy(plain: str, hashed: str) -> bool:
            threads.append(threading.current_thread() is threading.main_thread())
            return real(plain, hashed)

        with patch("identity_plan_kit.shared.security.verify_password", spy):
            assert await admin_login(client, VIEWER)
            await admin_login(client, ("nobody@example.com", "wrong"))
        assert threads == [False, False]


class TestAdminExport:
    async def test_a_formula_in_an_email_is_exported_as_text(
        self, world: World, client: AsyncClient
    ) -> None:
        await world.user(email="=1+1@example.com")
        await world.user(email="plain@example.com")
        assert await admin_login(client)
        csv_text = (await client.get("/admin/user-model/export/csv")).text
        assert "'=1+1@example.com" in csv_text
        assert "plain@example.com" in csv_text
        assert "'plain" not in csv_text

    @pytest.mark.parametrize(
        ("cell", "expected"),
        [("=1", "'=1"), ("@x", "'@x"), ("\t=1", "'\t=1"), ("-1", "-1"), ("a=1", "a=1"), ("", "")],
    )
    def test_numbers_and_plain_text_stay_as_they_are(self, cell: str, expected: str) -> None:
        from identity_plan_kit.admin.csv_export import as_text

        assert as_text(cell) == expected


class TestSecretsStayPrivate:
    async def test_token_and_profile_responses_are_not_cached(
        self, world: World, client: AsyncClient
    ) -> None:
        refresh = await world.login(await world.user())
        response = await client.post("/auth/refresh", cookies={"refresh_token": refresh})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        token = response.json()["data"]["accessToken"]
        me = await client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me.status_code == 200
        assert me.headers["cache-control"] == "no-store"

    @pytest.mark.parametrize(
        "bad", [{"secret_key": "short-hunter2"}, {"admin_password": "long-hunter2-password"}]
    )
    def test_a_bad_setting_does_not_print_secrets(self, bad: dict[str, str]) -> None:
        with pytest.raises(ValueError) as error:  # noqa: PT011
            make_config("postgresql+asyncpg://u:db-hunter2@h/d", **bad)
        assert "hunter2" not in str(error.value)

    def test_repr_hides_connection_passwords(self) -> None:
        config = make_config(
            "postgresql+asyncpg://u:db-hunter2@h/d", redis_url="redis://:redis-hunter2@h/0"
        )
        assert "hunter2" not in repr(config)

    def test_weak_production_settings_are_named_without_values(self) -> None:
        weak = {"admin_email": "a@example.com", "admin_password": "hunter2-x", "secret_key": "a" * 32}
        problems = make_config("postgresql+asyncpg://h/d", environment="production", **weak)
        text = " ".join(problems.weak_production_settings())
        assert all(name in text for name in ("cookie_secure", "secret_key", "admin_password"))
        assert "hunter2" not in text
        assert make_config("postgresql+asyncpg://h/d", **weak).weak_production_settings() == []


# =============================================================================
# Admin forms
# =============================================================================


class TestAdminForms:
    async def test_deactivating_a_user_ends_their_sessions(
        self, world: World, client: AsyncClient
    ) -> None:
        user_id = await world.user(email="leaver@example.com")
        token = await world.login(user_id)
        assert await admin_login(client)
        path = f"/admin/user-model/edit/{user_id}"
        role = str(world.ids["user_role"])

        kept = await submit(
            client, path, email="leaver@example.com", role=role, is_active="y", is_verified="y"
        )
        assert kept.status_code == 302, kept.text
        assert await world.is_live(token)

        saved = await submit(client, path, email="leaver@example.com", role=role, is_verified="y")
        assert saved.status_code == 302, saved.text
        reason = await world.scalar(
            select(RefreshTokenModel.revoked_reason).where(
                RefreshTokenModel.token_hash == hash_token(token)
            )
        )
        assert reason == TokenRevokeReason.DEACTIVATED

    async def _create_plan(
        self, world: World, client: AsyncClient, user_id: UUID, limits: str = "{}", start: int = 0
    ) -> httpx2.Response:
        return await submit(
            client,
            "/admin/user-plan-model/create",
            user_id=str(user_id),
            plan=str(world.ids["pro"]),
            started_at=str(today() + days(start)),
            ends_at=str(today() + days(start + 30)),
            custom_limits=limits,
        )

    async def test_an_added_plan_replaces_the_lifetime_one(
        self, world: World, client: AsyncClient
    ) -> None:
        user_id = await world.user("free")
        assert (await world.plans.get_user_plan(user_id)).plan_code == "free"
        assert await admin_login(client)
        response = await self._create_plan(world, client, user_id)
        assert response.status_code == 302, response.text
        assert (await world.plans.get_user_plan(user_id)).plan_code == "pro"

    async def test_a_plan_added_for_later_keeps_the_current_one_until_then(
        self, world: World, client: AsyncClient
    ) -> None:
        user_id = await world.user("free")
        assert await admin_login(client)
        assert (await self._create_plan(world, client, user_id, start=5)).status_code == 302
        current = await world.plans.get_user_plan(user_id)
        assert (current.plan_code, current.ends_at) == ("free", today() + days(4))

    async def test_a_paid_until_date_can_be_set_and_left_empty(
        self, world: World, client: AsyncClient
    ) -> None:
        user_id = await world.user("free")
        plan = await world.plans.get_user_plan(user_id)
        assert await admin_login(client)
        form = {
            "user_id": str(user_id),
            "plan": str(world.ids["pro"]),
            "started_at": str(today()),
            "ends_at": str(today() + days(33)),
            "custom_limits": "{}",
        }
        path = f"/admin/user-plan-model/edit/{plan.id}"

        for typed, stored in ((str(today() + days(30)), today() + days(30)), ("", None)):
            response = await submit(client, path, paid_until=typed, **form)
            assert response.status_code == 302, response.text
            await world.plans.invalidate_user_plan_cache(user_id)
            assert (await world.plans.get_user_plan(user_id)).paid_until == stored

    @pytest.mark.parametrize("action", ["create", "edit"])
    async def test_a_paid_until_after_ends_at_is_refused(
        self, world: World, client: AsyncClient, action: str
    ) -> None:
        user_id = await world.user("free")
        plan = await world.plans.get_user_plan(user_id)
        assert await admin_login(client)
        path = "/admin/user-plan-model/create"
        if action == "edit":
            path = f"/admin/user-plan-model/edit/{plan.id}"

        response = await submit(
            client,
            path,
            user_id=str(user_id),
            plan=str(world.ids["pro"]),
            started_at=str(today()),
            ends_at=str(today() + days(30)),
            paid_until=str(today() + days(31)),
            custom_limits="{}",
        )

        assert response.status_code == 400, response.text
        assert "can&#39;t be after ends_at" in response.text
        await world.plans.invalidate_user_plan_cache(user_id)
        stored = await world.plans.get_user_plan(user_id)
        assert (stored.id, stored.plan_code, stored.paid_until) == (plan.id, "free", None)

    async def test_editing_a_plan_keeps_its_owner(self, world: World, client: AsyncClient) -> None:
        user_id = await world.user("free")
        plan = await world.plans.get_user_plan(user_id)
        assert await admin_login(client)
        response = await submit(
            client,
            f"/admin/user-plan-model/edit/{plan.id}",
            user_id=str(user_id),
            plan=str(world.ids["pro"]),
            started_at=str(today()),
            ends_at=str(today() + days(30)),
            custom_limits='{"api_calls": 0}',
        )
        assert response.status_code == 302, response.text
        edited = await world.plans.get_user_plan(user_id)
        assert (edited.id, edited.plan_code) == (plan.id, "pro")
        assert edited.custom_limits == {"api_calls": 0}

    async def test_usage_can_be_added(self, world: World, client: AsyncClient) -> None:
        user_id = await world.user("free")
        plan = await world.plans.get_user_plan(user_id)
        assert await admin_login(client)
        response = await submit(
            client,
            "/admin/feature-usage-model/create",
            user_plan_id=str(plan.id),
            feature=str(world.ids["feature"]),
            feature_usage="2",
            start_period=str(today()),
            end_period=str(today()),
        )
        assert response.status_code == 302, response.text
        assert (await world.plans.get_usage_info(user_id, FEATURE)).used == 2

    @pytest.mark.parametrize(
        "limits", ['{"api_calls": "many"}', '{"api_calls": true}', '{"api_calls": -2}', "[1]"]
    )
    async def test_unusable_custom_limits_are_refused(
        self, world: World, client: AsyncClient, limits: str
    ) -> None:
        user_id = await world.user()
        assert await admin_login(client)
        response = await self._create_plan(world, client, user_id, limits)
        assert response.status_code == 400
        assert "ustom limits must be" in response.text
        assert await world.scalar(select(func.count()).select_from(UserPlanModel)) == 0

    async def test_limits_and_usage_accept_zero(self, world: World, client: AsyncClient) -> None:
        user_id = await world.user("free")
        await world.plans.check_and_consume_quota(user_id, FEATURE)
        assert await admin_login(client)
        response = await submit(
            client,
            f"/admin/plan-limit-model/edit/{world.ids['free_limit']}",
            plan=str(world.ids["free"]),
            feature=str(world.ids["feature"]),
            feature_limit="0",
            period="daily",
        )
        assert response.status_code == 302, response.text
        assert (await world.plans.get_usage_info(user_id, FEATURE)).limit == 0

        usage = await world.scalar(select(FeatureUsageModel))
        response = await submit(
            client,
            f"/admin/feature-usage-model/edit/{usage.id}",
            user_plan_id=str(usage.user_plan_id),
            feature=str(usage.feature_id),
            feature_usage="0",
            start_period=str(usage.start_period),
            end_period=str(usage.end_period),
        )
        assert response.status_code == 302, response.text
        assert await world.usage_rows(user_id) == [0]


# =============================================================================
# Plans and quota
# =============================================================================


def bearer(user_id: UUID) -> dict[str, str]:
    token = create_access_token(
        data={"sub": str(user_id)}, secret_key=SECRET, expires_delta=timedelta(minutes=5)
    )
    return {"Authorization": f"Bearer {token}"}


class TestProfileValues:
    @pytest.mark.parametrize(
        "body",
        [
            '{"displayName": "a\\u0000b"}',
            '{"metadata": {"note": "a\\u0000b"}}',
            '{"metadata": {"list": [{"a\\u0000": 1}]}}',
            '{"metadata": {"note": "\\ud800"}}',
            '{"metadata": {"score": NaN}}',
        ],
    )
    async def test_what_postgres_cannot_store_is_a_422(
        self, world: World, client: AsyncClient, body: str
    ) -> None:
        headers = bearer(await world.user()) | {"Content-Type": "application/json"}
        response = await client.patch("/auth/profile", headers=headers, content=body)
        assert response.status_code == 422, response.text

    async def test_other_text_is_stored(self, world: World, client: AsyncClient) -> None:
        body = {"displayName": "Zoë 🚀\n", "metadata": {"a": [1, 2.5, None, {"b": "ß"}]}}
        response = await client.patch("/auth/profile", headers=bearer(await world.user()), json=body)
        assert response.status_code == 200, response.text


class TestIdempotencyKeys:
    @pytest.mark.parametrize(
        "key", ["aGVsbG8+d29ybGQ/IQ==", "order 42, item #3", "k" * 300], ids=["b64", "text", "long"]
    )
    async def test_any_header_value_charges_once(
        self, world: World, client: AsyncClient, key: str
    ) -> None:
        user_id = await world.user("free")
        headers = bearer(user_id) | {"X-Idempotency-Key": key}
        assert (await client.post("/generate", headers=headers)).json() == {"used": 1}
        assert (await client.post("/generate", headers=headers)).status_code == 409
        assert await world.usage_rows(user_id) == [1]

    async def test_long_keys_that_differ_at_the_end_are_different(
        self, world: World, client: AsyncClient
    ) -> None:
        user_id = await world.user("free")
        for suffix in "ab":
            headers = bearer(user_id) | {"X-Idempotency-Key": "k" * 200 + suffix}
            assert (await client.post("/generate", headers=headers)).status_code == 200
        assert await world.usage_rows(user_id) == [2]


class TestRefunds:
    async def test_go_to_the_plan_that_was_charged(self, world: World) -> None:
        user_id = await world.user("free")
        usage, _ = await world.plans.charge_quota(user_id, FEATURE)
        await world.plans.assign_plan(user_id, "pro")
        await world.plans.check_and_consume_quota(user_id, FEATURE)

        await world.plans.release_quota(user_id, FEATURE, charge=usage)
        assert await world.usage_rows(user_id) == [0, 1]

    async def test_work_after_a_cancelled_plan(self, world: World) -> None:
        user_id = await world.user("free")
        usage, _ = await world.plans.charge_quota(user_id, FEATURE)
        await world.plans.cancel_plan(user_id, immediate=True)
        await world.plans.release_quota(user_id, FEATURE, charge=usage)
        assert await world.usage_rows(user_id) == [0]

    async def test_go_to_the_day_that_was_charged(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user_id = await world.user("free")
        set_day(monkeypatch, datetime(2030, 3, 9, 23, 59, tzinfo=UTC))
        usage, _ = await world.plans.charge_quota(user_id, FEATURE)
        set_day(monkeypatch, datetime(2030, 3, 10, 0, 1, tzinfo=UTC))
        await world.plans.check_and_consume_quota(user_id, FEATURE)

        await world.plans.release_quota(user_id, FEATURE, charge=usage)
        assert await world.usage_rows(user_id) == [0, 1]

    async def test_without_a_charge_work_as_before(self, world: World) -> None:
        user_id = await world.user("free")
        await world.plans.charge_quota(user_id, FEATURE)
        assert (await world.plans.release_quota(user_id, FEATURE)).used == 0

    async def test_of_a_failed_request_survive_a_plan_change(
        self, world: World, client: AsyncClient, app: FastAPI
    ) -> None:
        user_id = await world.user("free")

        @app.post("/upgrade-then-fail")
        async def upgrade_then_fail(
            usage: FeatureUsage(FEATURE, consume=1, refund_on_error=True),  # type: ignore[valid-type]  # noqa: ARG001
        ) -> None:
            await world.plans.assign_plan(user_id, "pro")
            raise HTTPException(status_code=502)

        response = await client.post("/upgrade-then-fail", headers=bearer(user_id))
        assert response.status_code == 502
        assert await world.usage_rows(user_id) == [0]


def set_day(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    class _Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return now.astimezone(tz)

    monkeypatch.setattr("identity_plan_kit.plans.repositories.usage_repo.datetime", _Clock)


class TestPeriodChangeOnTheResetDay:
    @pytest.mark.parametrize("limited", [True, False])
    async def test_starts_a_fresh_counter_that_reads_and_refunds_see(
        self, world: World, monkeypatch: pytest.MonkeyPatch, limited: bool
    ) -> None:
        set_day(monkeypatch, datetime(2030, 3, 1, 12, tzinfo=UTC))
        user_id = await world.user()
        # Started on a 1st, so a monthly window starts on the patched day too.
        await world.plans.assign_plan(user_id, "free", started_at=date(2026, 3, 1))
        await world.set_free_limit(feature_limit=3 if limited else -1)
        await world.plans.check_and_consume_quota(user_id, FEATURE, amount=3)
        await world.set_free_limit(period=PeriodType.MONTHLY.value)

        assert (await world.plans.check_and_consume_quota(user_id, FEATURE)).used == 1
        assert (await world.plans.get_usage_info(user_id, FEATURE)).used == 1
        assert (await world.plans.check_and_consume_quota(user_id, FEATURE)).used == 2
        assert (await world.plans.release_quota(user_id, FEATURE)).used == 1


class TestPlanAssignment:
    async def test_a_future_start_keeps_the_current_plan_until_then(self, world: World) -> None:
        user_id = await world.user("free")
        start = today() + days(10)
        await world.plans.assign_plan(user_id, "pro", started_at=start, ends_at=LIFETIME)
        current = await world.plans.get_user_plan(user_id)
        assert (current.plan_code, current.ends_at) == ("free", start - days(1))

    async def test_a_future_start_does_not_extend_the_current_plan(self, world: World) -> None:
        user_id = await world.user()
        await world.plans.assign_plan(user_id, "free", ends_at=today() + days(2))
        await world.plans.assign_plan(
            user_id, "pro", started_at=today() + days(10), ends_at=LIFETIME
        )
        assert (await world.plans.get_user_plan(user_id)).ends_at == today() + days(2)

    async def test_every_active_plan_is_replaced(self, world: World) -> None:
        user_id = await world.user("free")
        await world.plans.assign_plan(
            user_id, "free", ends_at=today() + days(90), expire_current=False
        )
        await world.plans.assign_plan(user_id, "pro", ends_at=today() + days(30))
        assert (await world.plans.get_user_plan(user_id)).plan_code == "pro"

    async def test_unknown_ids_are_recognised_by_their_foreign_key(self, world: World) -> None:
        from identity_plan_kit.plans.domain.exceptions import ForeignKeyViolationError

        user_id = await world.user()
        for user, plan, constraint in (
            (uuid4(), world.ids["free"], "user_id"),
            (user_id, uuid4(), "plan_id"),
        ):
            async with PlansUnitOfWork(world.sessions) as uow:
                with pytest.raises(ForeignKeyViolationError) as error:
                    await uow.plans.create_user_plan(user_id=user, plan_id=plan)
            assert error.value.constraint_name == constraint

    async def test_booleans_are_not_limits(self, world: World) -> None:
        with pytest.raises(InvalidCustomLimitsError):
            await world.plans.update_plan_limits(await world.user("free"), {FEATURE: True})


class TestRemaining:
    async def test_never_goes_below_zero(self, world: World) -> None:
        user_id = await world.user("free")
        await world.plans.check_and_consume_quota(user_id, FEATURE, amount=3)
        await world.plans.update_plan_limits(user_id, {FEATURE: 1})
        assert (await world.plans.get_usage_info(user_id, FEATURE)).remaining == 0
        assert (await world.plans.release_quota(user_id, FEATURE)).remaining == 0

        await world.plans.update_plan_limits(user_id, {FEATURE: -1})
        assert (await world.plans.get_usage_info(user_id, FEATURE)).remaining == -1


class TestCacheWritesHoldNoConnection:
    async def test_reads_release_the_connection_first(
        self, world: World, db_engine: AsyncEngine
    ) -> None:
        user_id = await world.user("free")
        plan_cache, user_plan_cache = world.kit.plan_cache, world.kit.user_plan_cache
        held: dict[str, int] = {}

        for name, read in {
            "get_plan": lambda: world.plans.get_plan("free"),
            "get_all_plans": lambda: world.plans.get_all_plans(),
            "check_feature_access": lambda: world.plans.check_feature_access(user_id, FEATURE),
            "get_user_plan_with_details": lambda: world.plans.get_user_plan_with_details(user_id),
        }.items():
            await plan_cache.invalidate_all()
            await user_plan_cache.invalidate_all()

            async def record(*_: Any, _name: str = name, **__: Any) -> None:
                held[_name] = db_engine.pool.checkedout()  # type: ignore[attr-defined]

            with (
                patch.object(world.plans._plan_cache, "set", record),
                patch.object(world.plans._plan_cache, "set_all", record),
                patch.object(world.plans._user_plan_cache, "set", record),
            ):
                await read()

        assert held == dict.fromkeys(
            ["get_plan", "get_all_plans", "check_feature_access", "get_user_plan_with_details"], 0
        )
