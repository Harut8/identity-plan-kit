"""RBAC guards and the admin panel, over HTTP, with every cache on.

The point of most tests: a change made by an operator applies to the user's very next
request, although the user's previous request filled the caches.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import pytest
from httpx2 import AsyncClient, Response
from sqlalchemy import select, update

from identity_plan_kit import IdentityPlanKit
from identity_plan_kit.admin.views import (
    BaseAdminView,
    FeatureUsageAdmin,
    PlanAdmin,
    PlanLimitAdmin,
    RoleAdmin,
    RolePermissionAdmin,
    UserAdmin,
    UserPlanAdmin,
    get_all_admin_views,
)
from identity_plan_kit.auth.models.user import UserModel
from identity_plan_kit.plans.models.feature_usage import FeatureUsageModel
from identity_plan_kit.plans.models.plan_limit import PlanLimitModel

from .conftest import KitFactory
from .support import (
    FEATURE,
    SUPERADMIN_EMAIL,
    SUPERADMIN_PASSWORD,
    World,
    admin_login,
    bearer,
    browser,
    build_app,
    days,
    seed,
    today,
)

ADMIN_PASSWORD = "Viewer-password-1!"  # noqa: S105
SAVED = (302, 303)


async def save(
    client: AsyncClient, view: type[BaseAdminView], pk: Any, fields: dict[str, Any]
) -> Response:
    """Submit the panel's create form (``pk=None``) or edit form."""
    path = "create" if pk is None else f"edit/{pk}"
    return await client.post(
        f"/admin/{view.identity}/{path}", data={**fields, "save": "Save"}, follow_redirects=False
    )


async def user_form(world: World, user_id: UUID, **changes: Any) -> dict[str, Any]:
    row = await world.scalar(select(UserModel).where(UserModel.id == user_id))
    fields = {"email": row.email, "role": str(row.role_id), "is_active": "y", "is_verified": "y"}
    fields |= changes
    return {name: value for name, value in fields.items() if value is not None}


class TestGuards:
    async def test_permission_and_role_guards(self, kit: IdentityPlanKit, world: World) -> None:
        await world.grant("admin", await world.permission("reports:read"))
        user, admin = bearer(await world.user()), bearer(await world.user(role="admin"))
        async with browser(build_app(kit)) as client:
            for path in ("/reports", "/any-report", "/admins"):
                assert (await client.get(path)).status_code == 401
                assert (await client.get(path, headers=user)).status_code == 403
                assert (await client.get(path, headers=admin)).status_code == 200

    async def test_granting_a_permission_reaches_every_instance_at_once(
        self, start_kit: KitFactory, redis_url: str
    ) -> None:
        kits = [await start_kit(redis_url=redis_url) for _ in range(2)]
        world = await seed(kits[0])
        permission_id = await world.permission("reports:read")
        user_id = await world.user()
        role_id = world.roles["user"]
        for kit in kits:
            assert not await kit.rbac_service.check_permission(user_id, role_id, "reports:read")

        await kits[0].rbac_service.assign_permission_to_role(role_id, permission_id)
        for kit in kits:
            assert await kit.rbac_service.check_permission(user_id, role_id, "reports:read")

    async def test_a_new_role_is_not_served_the_old_roles_permissions(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        await world.grant("admin", await world.permission("reports:read"))
        user_id = await world.user(role="admin")
        assert await kit.rbac_service.check_permission(
            user_id, world.roles["admin"], "reports:read"
        )
        # Demoted; nobody cleared the permission cache.
        assert not await kit.rbac_service.check_permission(
            user_id, world.roles["user"], "reports:read"
        )


class TestAdminSignIn:
    async def admin_user(self, kit: IdentityPlanKit, world: World) -> tuple[UUID, str]:
        user_id = await world.user(role="admin")
        await kit.auth_service.set_user_password(user_id, ADMIN_PASSWORD)
        email = await world.scalar(select(UserModel.email).where(UserModel.id == user_id))
        return user_id, email

    async def test_a_database_admin_can_look_but_not_change(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id, email = await self.admin_user(kit, world)
        async with browser(build_app(kit)) as client:
            assert not await admin_login(client, email, "Wrong-password-1!")
            assert await admin_login(client, email.upper(), ADMIN_PASSWORD)
            assert (await client.get(f"/admin/{UserAdmin.identity}/list")).status_code == 200
            response = await save(
                client, UserAdmin, user_id, await user_form(world, user_id, email="x@example.com")
            )
            assert response.status_code == 403
        assert email == await world.scalar(select(UserModel.email).where(UserModel.id == user_id))

    async def test_who_may_not_sign_in(self, kit: IdentityPlanKit, world: World) -> None:
        inactive_id, inactive = await self.admin_user(kit, world)
        await world.execute(
            update(UserModel).where(UserModel.id == inactive_id).values(is_active=False)
        )
        demoted_id, demoted = await self.admin_user(kit, world)
        await world.execute(
            update(UserModel).where(UserModel.id == demoted_id).values(role_id=world.roles["user"])
        )
        no_password_id = await world.user(role="admin")
        no_password = await world.scalar(
            select(UserModel.email).where(UserModel.id == no_password_id)
        )
        app = build_app(kit)
        for email in (inactive, demoted, no_password, "nobody@example.com"):
            async with browser(app) as client:
                assert not await admin_login(client, email, ADMIN_PASSWORD), email

    async def test_repeated_failures_lock_one_account_only(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        _, email = await self.admin_user(kit, world)
        app = build_app(kit)
        async with browser(app) as client:
            for _ in range(5):
                assert not await admin_login(client, email, "Wrong-password-1!")
            assert not await admin_login(client, email, ADMIN_PASSWORD)
        async with browser(app) as client:
            assert await admin_login(client, SUPERADMIN_EMAIL, SUPERADMIN_PASSWORD)

    @pytest.mark.parametrize("change", ["deactivated", "demoted"])
    async def test_an_open_panel_closes_when_the_admin_loses_access(
        self, kit: IdentityPlanKit, world: World, change: str
    ) -> None:
        user_id, email = await self.admin_user(kit, world)
        values: dict[str, Any] = (
            {"is_active": False} if change == "deactivated" else {"role_id": world.roles["user"]}
        )
        async with browser(build_app(kit)) as client:
            assert await admin_login(client, email, ADMIN_PASSWORD)
            await world.execute(update(UserModel).where(UserModel.id == user_id).values(**values))
            listing = await client.get(f"/admin/{UserAdmin.identity}/list")
            assert listing.status_code == 302

    async def test_nothing_opens_without_a_session(
        self, kit: IdentityPlanKit, world: World
    ) -> None:
        user_id = await world.user()
        async with browser(build_app(kit)) as client:
            for view in get_all_admin_views():
                for path in ("list", "create", f"edit/{user_id}", f"details/{user_id}"):
                    response = await client.get(f"/admin/{view.identity}/{path}")
                    assert response.status_code == 302, (view, path)
                    assert response.headers["location"].endswith("/admin/login")
                deleted = await client.delete(
                    f"/admin/{view.identity}/delete", params={"pks": str(user_id)}
                )
                assert deleted.status_code == 302
        assert await world.scalar(select(UserModel.id).where(UserModel.id == user_id))


class TestOperatorChanges:
    """What a superadmin saves in the panel applies to the user's next request."""

    @pytest.fixture
    async def client(self, kit: IdentityPlanKit, world: World) -> Any:  # noqa: ARG002
        async with browser(build_app(kit)) as client:
            assert await admin_login(client, SUPERADMIN_EMAIL, SUPERADMIN_PASSWORD)
            yield client

    async def test_every_page_of_the_panel_renders(
        self, kit: IdentityPlanKit, world: World, client: AsyncClient
    ) -> None:
        await world.grant("user", await world.permission("reports:read"))
        user_id = await world.user("free")
        await kit.plan_service.check_and_consume_quota(user_id, FEATURE)
        for view in get_all_admin_views():
            base = f"/admin/{view.identity}"
            assert (await client.get(f"{base}/list")).status_code == 200, view
            assert (await client.get(f"{base}/create")).status_code == 200, view
            pk = await world.scalar(select(view.model.id))
            if pk is not None:
                assert (await client.get(f"{base}/details/{pk}")).status_code == 200, view
                assert (await client.get(f"{base}/edit/{pk}")).status_code == 200, view

    async def test_a_ban_applies_to_the_next_request(
        self, world: World, client: AsyncClient
    ) -> None:
        user_id = await world.user("free")
        assert (await client.get("/auth/me", headers=bearer(user_id))).status_code == 200
        response = await save(
            client, UserAdmin, user_id, await user_form(world, user_id, is_active=None)
        )
        assert response.status_code in SAVED, response.text[-2000:]
        assert (await client.get("/auth/me", headers=bearer(user_id))).status_code == 403
        assert (await client.post("/generate", headers=bearer(user_id))).status_code == 403

        await save(client, UserAdmin, user_id, await user_form(world, user_id))
        assert (await client.get("/auth/me", headers=bearer(user_id))).status_code == 200

    async def test_a_role_change_applies_to_the_next_request(
        self, world: World, client: AsyncClient
    ) -> None:
        await world.grant("admin", await world.permission("reports:read"))
        user_id = await world.user()
        headers = bearer(user_id)
        assert (await client.get("/reports", headers=headers)).status_code == 403
        for role, status in (("admin", 200), ("user", 403)):
            fields = await user_form(world, user_id, role=str(world.roles[role]))
            assert (await save(client, UserAdmin, user_id, fields)).status_code in SAVED
            for path in ("/reports", "/admins"):
                assert (await client.get(path, headers=headers)).status_code == status

    async def test_granting_and_revoking_a_permission(
        self, world: World, client: AsyncClient
    ) -> None:
        permission_id = await world.permission("reports:read")
        headers = bearer(await world.user())
        assert (await client.get("/reports", headers=headers)).status_code == 403
        fields = {"role": str(world.roles["user"]), "permission": str(permission_id)}
        assert (await save(client, RolePermissionAdmin, None, fields)).status_code in SAVED
        assert (await client.get("/reports", headers=headers)).status_code == 200

        link_id = await world.scalar(select(RolePermissionAdmin.model.id))
        deleted = await client.delete(
            f"/admin/{RolePermissionAdmin.identity}/delete", params={"pks": str(link_id)}
        )
        assert deleted.status_code == 200
        assert (await client.get("/reports", headers=headers)).status_code == 403

    async def save_limit(
        self, world: World, client: AsyncClient, limit: int, period: str
    ) -> Response:
        fields = {
            "plan": str(world.plans["free"]),
            "feature": str(world.feature_id),
            "feature_limit": str(limit),
            "period": period,
        }
        return await save(client, PlanLimitAdmin, world.limits["free"], fields)

    async def test_a_plan_limit_applies_to_current_subscribers(
        self, kit: IdentityPlanKit, world: World, client: AsyncClient
    ) -> None:
        user_id = await world.user("free")
        await kit.plan_service.check_and_consume_quota(user_id, FEATURE)
        assert (await self.save_limit(world, client, 50, "")).status_code in SAVED
        usage = await kit.plan_service.get_usage_info(user_id, FEATURE)
        assert (usage.limit, usage.period) == (50, None)
        plans = (await client.get("/plans")).json()["data"]
        assert plans

    async def test_a_plan_limit_can_be_zero(self, world: World, client: AsyncClient) -> None:
        """Zero switches a feature off for a plan; the service supports it."""
        response = await self.save_limit(world, client, 0, "daily")
        assert response.status_code in SAVED
        stmt = select(PlanLimitModel.feature_limit).where(PlanLimitModel.id == world.limits["free"])
        assert await world.scalar(stmt) == 0

    async def test_a_usage_counter_can_be_set_to_zero(
        self, kit: IdentityPlanKit, world: World, client: AsyncClient
    ) -> None:
        """Support gives a customer their quota back."""
        user_id = await world.user("free")
        await kit.plan_service.check_and_consume_quota(user_id, FEATURE, amount=3)
        row = await world.scalar(select(FeatureUsageModel))
        fields = {
            "user_plan_id": str(row.user_plan_id),
            "feature": str(row.feature_id),
            "feature_usage": "0",
            "start_period": row.start_period.isoformat(),
            "end_period": row.end_period.isoformat(),
        }
        assert (await save(client, FeatureUsageAdmin, row.id, fields)).status_code in SAVED
        assert (await kit.plan_service.get_usage_info(user_id, FEATURE)).used == 0

    async def subscription_form(self, world: World, user_id: UUID, **changes: Any) -> dict:
        return {
            "user_id": str(user_id),
            "plan": str(world.plans["free"]),
            "started_at": today().isoformat(),
            "ends_at": (today() + days(30)).isoformat(),
            "custom_limits": "{}",
        } | changes

    async def test_ending_a_subscription_applies_to_the_next_request(
        self, world: World, client: AsyncClient
    ) -> None:
        user_id = await world.user("free")
        headers = bearer(user_id)
        assert (await client.get("/subscribers", headers=headers)).status_code == 200
        pk = (await world.user_plans(user_id))[0].id
        fields = await self.subscription_form(
            world,
            user_id,
            started_at=(today() - days(9)).isoformat(),
            ends_at=(today() - days(1)).isoformat(),
        )
        assert (await save(client, UserPlanAdmin, pk, fields)).status_code in SAVED
        assert (await client.get("/subscribers", headers=headers)).status_code != 200

    async def test_a_subscription_can_be_given_to_a_user(
        self, world: World, client: AsyncClient
    ) -> None:
        """Support comps a plan; the panel offers "New User Plan"."""
        user_id = await world.user()
        fields = await self.subscription_form(world, user_id)
        assert (await save(client, UserPlanAdmin, None, fields)).status_code in SAVED
        assert (await client.get("/subscribers", headers=bearer(user_id))).status_code == 200

    @pytest.mark.parametrize("value", [f'{{"{FEATURE}": "100"}}', f'["{FEATURE}"]'])
    async def test_unusable_custom_limits_are_refused_or_harmless(
        self, world: World, client: AsyncClient, value: str
    ) -> None:
        """A quoted number is an easy slip in a JSON field."""
        user_id = await world.user("free")
        pk = (await world.user_plans(user_id))[0].id
        fields = await self.subscription_form(world, user_id, custom_limits=value)
        await save(client, UserPlanAdmin, pk, fields)
        assert (await client.post("/generate", headers=bearer(user_id))).status_code == 200

    async def test_conflicts_are_explained_not_crashes(
        self, world: World, client: AsyncClient
    ) -> None:
        one, two = await world.user("free"), await world.user()
        taken = await world.scalar(select(UserModel.email).where(UserModel.id == two))
        duplicate = await save(client, UserAdmin, one, await user_form(world, one, email=taken))
        assert duplicate.status_code < 500
        assert "already in use" in duplicate.text
        role = await save(client, RoleAdmin, None, {"code": "user", "name": "Again"})
        assert role.status_code < 500
        assert "already in use" in role.text

        # Plans with subscribers are protected by the database.
        in_use = await client.delete(
            f"/admin/{PlanAdmin.identity}/delete", params={"pks": str(world.plans["free"])}
        )
        assert in_use.status_code < 500
        assert await world.scalar(
            select(PlanAdmin.model.id).where(PlanAdmin.model.id == world.plans["free"])
        )

    async def test_password_hashes_never_reach_the_panel(
        self, kit: IdentityPlanKit, world: World, client: AsyncClient
    ) -> None:
        user_id = await world.user(role="admin")
        await kit.auth_service.set_user_password(user_id, ADMIN_PASSWORD)
        base = f"/admin/{UserAdmin.identity}"
        for path in ("list", f"details/{user_id}", f"edit/{user_id}", "export/csv", "export/json"):
            response = await client.get(f"{base}/{path}")
            assert response.status_code == 200, path
            assert "$2b$" not in response.text, path

    async def test_unknown_ids_are_not_server_errors(self, client: AsyncClient) -> None:
        for action in ("details", "edit"):
            response = await client.get(f"/admin/{UserAdmin.identity}/{action}/{uuid4()}")
            assert response.status_code < 500, action
