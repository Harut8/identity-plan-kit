"""Helpers shared by the flow tests."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, Self
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import func, select

from identity_plan_kit import IdentityPlanKit
from identity_plan_kit.admin.auth import AdminAuthBackend
from identity_plan_kit.admin.views import setup_admin
from identity_plan_kit.auth.dependencies import CurrentUser
from identity_plan_kit.auth.models.user import UserModel
from identity_plan_kit.auth.services.oauth_service import GoogleUserInfo
from identity_plan_kit.plans.dependencies import feature_usage, requires_plan
from identity_plan_kit.plans.models.feature import FeatureModel
from identity_plan_kit.plans.models.feature_usage import FeatureUsageModel
from identity_plan_kit.plans.models.plan import PlanModel
from identity_plan_kit.plans.models.plan_limit import PlanLimitModel
from identity_plan_kit.plans.models.user_plan import UserPlanModel
from identity_plan_kit.rbac.dependencies import (
    requires_any_permission,
    requires_permission,
    requires_role,
)
from identity_plan_kit.rbac.models.permission import PermissionModel
from identity_plan_kit.rbac.models.role import RoleModel
from identity_plan_kit.rbac.models.role_permission import RolePermissionModel
from identity_plan_kit.shared.security import create_access_token

SECRET = "flow-test-secret-key-that-is-at-least-32-characters"  # noqa: S105
SUPERADMIN_EMAIL = "root@example.com"
SUPERADMIN_PASSWORD = "Root-password-123!"  # noqa: S105
FEATURE = "api_calls"
FREE_LIMIT = 3
PRO_LIMIT = 100


def today() -> date:
    return datetime.now(UTC).date()


def days(count: int) -> timedelta:
    return timedelta(days=count)


# =============================================================================
# Clock
# =============================================================================


class Clock:
    """Moves the day the plan code sees. Token and cache expiry keep the real time."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = datetime.now(UTC)
        clock = self

        class _ClockDatetime(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
                return clock.now.astimezone(tz) if tz else clock.now.replace(tzinfo=None)

        for module in (
            "plans.domain.entities",
            "plans.repositories.plan_repo",
            "plans.repositories.usage_repo",
        ):
            monkeypatch.setattr(f"identity_plan_kit.{module}.datetime", _ClockDatetime)

    def set(self, value: str) -> None:
        self.now = datetime.fromisoformat(value).replace(tzinfo=UTC)

    @property
    def today(self) -> date:
        return self.now.date()


# =============================================================================
# Network faults
# =============================================================================


class TcpProxy:
    """Sits between the kit and a server so a test can take the server away and give it back.

    Runs in a thread of its own: the rate limiter talks to Redis synchronously, so a proxy on
    the test's event loop could never answer it.
    """

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._flowing: asyncio.Event | None = None
        self.port = 0

    async def __aenter__(self) -> Self:
        self._thread.start()
        await self.restore()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.cut()
        self._loop.call_soon_threadsafe(self._loop.stop)
        await asyncio.to_thread(self._thread.join, 5)

    async def cut(self) -> None:
        """Refuse new connections and drop the open ones."""
        await self._in_thread(self._cut())

    async def restore(self) -> None:
        await self._in_thread(self._restore())

    def stall_for(self, seconds: float) -> None:
        """Accept connections but forward nothing for a while: an overloaded server."""
        self._loop.call_soon_threadsafe(self._stall, seconds)

    async def _in_thread(self, work: Coroutine[Any, Any, None]) -> None:
        await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(work, self._loop))

    def _stall(self, seconds: float) -> None:
        assert self._flowing is not None
        self._flowing.clear()
        self._loop.call_later(seconds, self._flowing.set)

    async def _cut(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        for writer in list(self._writers):
            writer.transport.abort()
        await asyncio.sleep(0.05)

    async def _restore(self) -> None:
        self._flowing = asyncio.Event()
        self._flowing.set()
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        upstream: asyncio.StreamWriter | None = None
        with contextlib.suppress(OSError):
            upstream_reader, upstream = await asyncio.open_connection(*self._target)
            self._writers.add(upstream)
            await asyncio.gather(self._pump(reader, upstream), self._pump(upstream_reader, writer))
        for open_writer in (writer, upstream):
            if open_writer is not None:
                self._writers.discard(open_writer)
                open_writer.close()

    async def _pump(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        assert self._flowing is not None
        while data := await reader.read(65536):
            await self._flowing.wait()
            writer.write(data)
            await writer.drain()
        writer.close()


# =============================================================================
# Data
# =============================================================================


@dataclass
class World:
    """Seeded rows, plus the queries the assertions need."""

    kit: IdentityPlanKit
    roles: dict[str, UUID]
    plans: dict[str, UUID]
    limits: dict[str, UUID]
    feature_id: UUID

    async def add(self, *rows: Any) -> None:
        async with self.kit.session_factory() as session, session.begin():
            session.add_all(rows)

    async def scalar(self, stmt: Any) -> Any:
        async with self.kit.session_factory() as session:
            return await session.scalar(stmt)

    async def scalars(self, stmt: Any) -> list[Any]:
        async with self.kit.session_factory() as session:
            return list((await session.scalars(stmt)).all())

    async def execute(self, stmt: Any) -> None:
        async with self.kit.session_factory() as session, session.begin():
            await session.execute(stmt)

    async def user(
        self, plan: str | None = None, role: str = "user", ends_at: date | None = None
    ) -> UUID:
        model = UserModel(
            email=f"{uuid4().hex[:12]}@example.com",
            role_id=self.roles[role],
            display_name="Flow User",
            is_active=True,
            is_verified=True,
        )
        await self.add(model)
        if plan:
            await self.kit.plan_service.assign_plan(model.id, plan, ends_at=ends_at)
        return model.id

    async def permission(self, code: str) -> UUID:
        model = PermissionModel(code=code, type="role")
        await self.add(model)
        return model.id

    async def grant(self, role: str, permission_id: UUID) -> UUID:
        model = RolePermissionModel(role_id=self.roles[role], permission_id=permission_id)
        await self.add(model)
        return model.id

    async def user_plans(self, user_id: UUID) -> list[UserPlanModel]:
        return await self.scalars(
            select(UserPlanModel).where(UserPlanModel.user_id == user_id).order_by(UserPlanModel.id)
        )

    async def total_usage(self, user_id: UUID) -> int:
        """Everything ever charged to the user, over all plans and periods."""
        stmt = (
            select(func.coalesce(func.sum(FeatureUsageModel.feature_usage), 0))
            .join(UserPlanModel, UserPlanModel.id == FeatureUsageModel.user_plan_id)
            .where(UserPlanModel.user_id == user_id)
        )
        return int(await self.scalar(stmt))


async def seed(kit: IdentityPlanKit) -> World:
    """Free (3/day) and pro (100/month) plans on one feature, next to the seeded roles."""
    async with kit.session_factory() as session, session.begin():
        roles = {row.code: row.id for row in (await session.scalars(select(RoleModel))).all()}
        plans = {row.code: row.id for row in (await session.scalars(select(PlanModel))).all()}
        feature = FeatureModel(code=FEATURE, name="API calls")
        session.add(feature)
        await session.flush()
        free = PlanLimitModel(
            plan_id=plans["free"], feature_id=feature.id, feature_limit=FREE_LIMIT, period="daily"
        )
        pro = PlanLimitModel(
            plan_id=plans["pro"], feature_id=feature.id, feature_limit=PRO_LIMIT, period="monthly"
        )
        session.add_all([free, pro])
        await session.flush()
        limits = {"free": free.id, "pro": pro.id}
        feature_id = feature.id
    return World(kit=kit, roles=roles, plans=plans, limits=limits, feature_id=feature_id)


def google_account(email: str, sub: str | None = None, verified: bool = True) -> GoogleUserInfo:
    return GoogleUserInfo(
        id=sub or f"google-{email}",
        email=email,
        email_verified=verified,
        name="Flow User",
        given_name=None,
        family_name=None,
        picture=None,
    )


# =============================================================================
# HTTP
# =============================================================================


def build_app(kit: IdentityPlanKit) -> FastAPI:
    """A host app: the kit's routes, guarded endpoints of its own, and the admin panel."""
    app = FastAPI()
    kit.setup(app)

    @app.get("/reports")
    async def reports(_: Any = requires_permission("reports:read")) -> dict[str, bool]:
        return {"ok": True}

    @app.get("/any-report")
    async def any_report(
        _: Any = requires_any_permission("reports:read", "reports:admin"),
    ) -> dict[str, bool]:
        return {"ok": True}

    @app.get("/admins")
    async def admins(_: Any = requires_role("admin")) -> dict[str, bool]:
        return {"ok": True}

    @app.get("/subscribers")
    async def subscribers(_: Any = requires_plan()) -> dict[str, bool]:
        return {"ok": True}

    @app.get("/pro")
    async def pro(_: Any = requires_plan("pro")) -> dict[str, bool]:
        return {"ok": True}

    @app.post("/generate")
    async def generate(
        user: CurrentUser,  # noqa: ARG001
        usage: feature_usage(FEATURE, consume=1, refund_on_error=True),  # type: ignore[valid-type]
        fail: bool = False,
    ) -> dict[str, int]:
        if fail:
            raise HTTPException(status_code=502, detail="provider timeout")
        return {"used": usage.used}

    if kit.db_manager is not None:
        setup_admin(
            app,
            kit.db_manager.engine,
            authentication_backend=AdminAuthBackend(
                secret_key=SECRET,
                admin_email=SUPERADMIN_EMAIL,
                admin_password=SUPERADMIN_PASSWORD,
                session_factory=kit.session_factory,
            ),
            auth_cache=kit.auth_cache,
            permission_cache=kit.permission_cache,
            plan_cache=kit.plan_cache,
            user_plan_cache=kit.user_plan_cache,
        )
    return app


@asynccontextmanager
async def browser(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """One browser: its own cookie jar. Server errors come back as responses, as in production."""
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


def bearer(user_id: UUID) -> dict[str, str]:
    token = create_access_token(
        data={"sub": str(user_id)},
        secret_key=SECRET,
        algorithm="HS256",
        expires_delta=timedelta(minutes=15),
    )
    return {"Authorization": f"Bearer {token}"}


async def admin_login(client: AsyncClient, email: str, password: str) -> bool:
    """Sign in to the panel; True when the panel opens."""
    await client.post("/admin/login", data={"username": email, "password": password})
    return (await client.get("/admin/")).status_code == 200
