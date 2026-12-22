"""SQLAdmin role gating against a real admin app.

Superadmin (env credentials) gets create/edit/delete; DB admins are view-only.
Button visibility and the write routes both come from
``BaseAdminView.has_permission`` — no template overrides involved.
"""

from collections.abc import AsyncGenerator
from http import HTTPStatus
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from identity_plan_kit.admin.auth import AdminAuthBackend
from identity_plan_kit.admin.views import RoleAdmin, setup_admin
from identity_plan_kit.auth.models.user import UserModel
from identity_plan_kit.rbac.models.role import RoleModel
from identity_plan_kit.shared.security import hash_password

SUPERADMIN_EMAIL = "root@example.com"
SUPERADMIN_PASSWORD = "root-password-123"  # noqa: S105
DB_ADMIN_EMAIL = "viewer@example.com"
DB_ADMIN_PASSWORD = "viewer-password-123"  # noqa: S105


@pytest.fixture
async def role(session_factory: async_sessionmaker[AsyncSession]) -> RoleModel:
    async with session_factory() as session:
        role = RoleModel(code=f"perm_test_{uuid4().hex[:8]}", name="Admin Perm Test")
        session.add(role)
        await session.commit()
        return role


@pytest.fixture
def role_id(role: RoleModel) -> str:
    return str(role.id)


@pytest.fixture
async def admin_client(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncClient, None]:
    backend = AdminAuthBackend(
        secret_key="s" * 32,
        admin_email=SUPERADMIN_EMAIL,
        admin_password=SUPERADMIN_PASSWORD,
        session_factory=session_factory,
    )

    async with session_factory() as session:
        admin_role_id = await session.scalar(select(RoleModel.id).where(RoleModel.code == "admin"))
        if admin_role_id is None:
            admin_role = RoleModel(code="admin", name="Admin")
            session.add(admin_role)
            await session.flush()
            admin_role_id = admin_role.id
        session.add(
            UserModel(
                email=DB_ADMIN_EMAIL,
                role_id=admin_role_id,
                display_name="Viewer",
                password_hash=hash_password(DB_ADMIN_PASSWORD),
                is_active=True,
                is_verified=True,
            )
        )
        await session.commit()

    app = FastAPI()
    setup_admin(app, db_engine, authentication_backend=backend)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    async with session_factory() as session:
        await session.execute(delete(UserModel).where(UserModel.email == DB_ADMIN_EMAIL))
        await session.commit()


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/admin/login", data={"username": email, "password": password})
    assert resp.status_code in (302, 303), resp.text


IDENTITY = RoleAdmin.identity


class TestSuperadmin:
    async def test_sees_and_reaches_write_actions(
        self, admin_client: AsyncClient, role_id: str
    ) -> None:
        await _login(admin_client, SUPERADMIN_EMAIL, SUPERADMIN_PASSWORD)

        listing = await admin_client.get(f"/admin/{IDENTITY}/list")
        assert listing.status_code == HTTPStatus.OK
        assert f"/admin/{IDENTITY}/create" in listing.text
        assert f"/admin/{IDENTITY}/edit/{role_id}" in listing.text
        assert f"/admin/{IDENTITY}/delete" in listing.text

        assert (await admin_client.get(f"/admin/{IDENTITY}/create")).status_code == HTTPStatus.OK
        assert (
            await admin_client.get(f"/admin/{IDENTITY}/edit/{role_id}")
        ).status_code == HTTPStatus.OK


class TestDbAdminIsViewOnly:
    async def test_can_list_and_view_details(
        self, admin_client: AsyncClient, role: RoleModel, role_id: str
    ) -> None:
        await _login(admin_client, DB_ADMIN_EMAIL, DB_ADMIN_PASSWORD)

        listing = await admin_client.get(f"/admin/{IDENTITY}/list")
        assert listing.status_code == HTTPStatus.OK
        assert role.code in listing.text

        details = await admin_client.get(f"/admin/{IDENTITY}/details/{role_id}")
        assert details.status_code == HTTPStatus.OK
        assert f"/admin/{IDENTITY}/edit/{role_id}" not in details.text

    async def test_write_buttons_hidden(self, admin_client: AsyncClient, role_id: str) -> None:
        await _login(admin_client, DB_ADMIN_EMAIL, DB_ADMIN_PASSWORD)

        listing = await admin_client.get(f"/admin/{IDENTITY}/list")
        assert f"/admin/{IDENTITY}/create" not in listing.text
        assert f"/admin/{IDENTITY}/edit/{role_id}" not in listing.text
        assert f"/admin/{IDENTITY}/delete" not in listing.text

    async def test_write_routes_forbidden(self, admin_client: AsyncClient, role_id: str) -> None:
        await _login(admin_client, DB_ADMIN_EMAIL, DB_ADMIN_PASSWORD)

        assert (
            await admin_client.get(f"/admin/{IDENTITY}/create")
        ).status_code == HTTPStatus.FORBIDDEN
        assert (
            await admin_client.get(f"/admin/{IDENTITY}/edit/{role_id}")
        ).status_code == HTTPStatus.FORBIDDEN
        delete = await admin_client.delete(f"/admin/{IDENTITY}/delete", params={"pks": role_id})
        assert delete.status_code == HTTPStatus.FORBIDDEN
