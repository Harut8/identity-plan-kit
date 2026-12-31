"""Editing a feature's credit cost in the admin panel."""

from collections.abc import AsyncGenerator
from http import HTTPStatus
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from identity_plan_kit.admin.auth import AdminAuthBackend
from identity_plan_kit.admin.views import FeatureAdmin, setup_admin
from identity_plan_kit.plans.models.feature import FeatureModel
from tests.integration.conftest import (  # noqa: F401 - fixtures
    database_url,
    db_engine,
    postgres_container,
    session_factory,
)

EMAIL = "root@example.com"
PASSWORD = "root-password-123"  # noqa: S105
URL = f"/admin/{FeatureAdmin.identity}"


@pytest.fixture
def plan_cache() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def user_plan_cache() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
async def client(
    db_engine: AsyncEngine,  # noqa: F811
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
    plan_cache: AsyncMock,
    user_plan_cache: AsyncMock,
) -> AsyncGenerator[AsyncClient, None]:
    backend = AdminAuthBackend(
        secret_key="s" * 32,
        admin_email=EMAIL,
        admin_password=PASSWORD,
        session_factory=session_factory,
    )
    app = FastAPI()
    setup_admin(
        app,
        db_engine,
        authentication_backend=backend,
        plan_cache=plan_cache,
        user_plan_cache=user_plan_cache,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/admin/login", data={"username": EMAIL, "password": PASSWORD})
        assert response.status_code in (302, 303), response.text
        yield client
    async with session_factory() as session:
        await session.execute(delete(FeatureModel))
        await session.commit()


async def _feature(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
    code: str,
) -> FeatureModel | None:
    async with session_factory() as session:
        return await session.scalar(select(FeatureModel).where(FeatureModel.code == code))


def _form(code: str, credit_cost: str) -> dict[str, str]:
    return {"code": code, "name": "Exports", "credit_cost": credit_cost}


class TestFeatureCreditCost:
    async def test_is_saved_shown_and_cleared(
        self,
        client: AsyncClient,
        session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
        plan_cache: AsyncMock,
        user_plan_cache: AsyncMock,
    ) -> None:
        code = f"exports_{uuid4().hex[:8]}"

        created = await client.post(f"{URL}/create", data=_form(code, "16"))

        assert created.status_code == HTTPStatus.FOUND, created.text
        feature = await _feature(session_factory, code)
        assert feature is not None
        assert feature.credit_cost == 16
        plan_cache.invalidate_all.assert_awaited_once()
        user_plan_cache.invalidate_all.assert_awaited_once()
        for page in (f"{URL}/list", f"{URL}/details/{feature.id}"):
            assert "credit_cost" in (await client.get(page)).text

        edited = await client.post(f"{URL}/edit/{feature.id}", data=_form(code, ""))

        assert edited.status_code == HTTPStatus.FOUND, edited.text
        cleared = await _feature(session_factory, code)
        assert cleared is not None
        assert cleared.credit_cost is None
        assert plan_cache.invalidate_all.await_count == 2

    @pytest.mark.parametrize("cost", ["0", "-1", "1.5", "2147483648"])
    async def test_must_be_a_positive_whole_number(
        self,
        client: AsyncClient,
        session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
        cost: str,
    ) -> None:
        response = await client.post(f"{URL}/create", data=_form("bad_cost", cost))

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert await _feature(session_factory, "bad_cost") is None

    async def test_the_credits_feature_cannot_have_one(
        self,
        client: AsyncClient,
        session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
    ) -> None:
        response = await client.post(f"{URL}/create", data=_form("credits", "5"))

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert "cannot have a credit cost" in response.text
        assert await _feature(session_factory, "credits") is None

        created = await client.post(f"{URL}/create", data=_form("credits", ""))
        assert created.status_code == HTTPStatus.FOUND, created.text

    async def test_a_feature_with_a_cost_cannot_become_credits(
        self,
        client: AsyncClient,
        session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
    ) -> None:
        await client.post(f"{URL}/create", data=_form("renders", "5"))
        feature = await _feature(session_factory, "renders")
        assert feature is not None

        response = await client.post(f"{URL}/edit/{feature.id}", data=_form("credits", "5"))

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert "cannot have a credit cost" in response.text
        assert await _feature(session_factory, "credits") is None
