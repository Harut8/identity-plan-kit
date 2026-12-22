"""Google sign-in, refresh rotation and logout against the migrated schema.

Only the call to Google is replaced; users, plans, tokens and lockouts are real.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from httpx2 import AsyncClient
from sqlalchemy import delete, func, select, update

from identity_plan_kit import IdentityPlanKit
from identity_plan_kit.auth.domain.exceptions import OAuthError, TokenInvalidError
from identity_plan_kit.auth.models.refresh_token import RefreshTokenModel
from identity_plan_kit.auth.models.user import UserModel
from identity_plan_kit.auth.models.user_provider import UserProviderModel
from identity_plan_kit.auth.services.oauth_service import GoogleUserInfo
from identity_plan_kit.shared.lockout import AccountLockedError
from identity_plan_kit.shared.security import hash_token
from identity_plan_kit.shared.state_store import get_state_store

from .conftest import KitFactory
from .support import FEATURE, World, browser, build_app, google_account, seed

SignIn = Callable[..., Any]


@pytest.fixture
def sign_in(kit: IdentityPlanKit, monkeypatch: pytest.MonkeyPatch) -> SignIn:
    """``await sign_in(account)`` finishes a Google sign-in; returns (user, access, refresh)."""
    accounts: dict[str, GoogleUserInfo] = {}

    async def _authenticate(code: str) -> GoogleUserInfo:
        if code not in accounts:
            raise OAuthError("Invalid authorization code", provider="google")
        await asyncio.sleep(0)
        return accounts[code]

    monkeypatch.setattr(kit.auth_service.google_oauth, "authenticate", _authenticate)

    async def _sign_in(account: GoogleUserInfo | None, **kwargs: Any) -> Any:
        code = "bad-code"
        if account is not None:
            code = f"code-{len(accounts)}"
            accounts[code] = account
        return await kit.auth_service.authenticate_google(code, **kwargs)

    return _sign_in


def use_session(client: AsyncClient, access: str, refresh: str) -> None:
    client.cookies.clear()
    client.cookies.set("access_token", access)
    client.cookies.set("refresh_token", refresh)


async def live_tokens(world: World, user_id: UUID) -> int:
    return await world.scalar(
        select(func.count())
        .select_from(RefreshTokenModel)
        .where(RefreshTokenModel.user_id == user_id, RefreshTokenModel.revoked_at.is_(None))
    )


class TestSignIn:
    async def test_first_sign_in_gives_a_working_account(
        self,
        kit: IdentityPlanKit,
        world: World,  # noqa: ARG002 - seeds the feature
        sign_in: SignIn,
    ) -> None:
        _, access, refresh = await sign_in(google_account("new@example.com"))
        async with browser(build_app(kit)) as client:
            use_session(client, access, refresh)
            profile = (await client.get("/auth/profile")).json()["data"]
            assert profile["email"] == "new@example.com"
            assert profile["roleCode"] == "user"
            assert profile["plan"]["code"] == "free"
            assert (await client.post("/generate")).status_code == 200

    async def test_signing_in_again_keeps_the_plan_and_the_usage(
        self, kit: IdentityPlanKit, world: World, sign_in: SignIn
    ) -> None:
        user, *_ = await sign_in(google_account("back@example.com", sub="g-1"))
        await kit.plan_service.assign_plan(user.id, "pro")
        await kit.plan_service.check_and_consume_quota(user.id, FEATURE, amount=9)

        # The person changed their address at Google: same account.
        again, *_ = await sign_in(google_account("moved@example.com", sub="g-1"))
        assert again.id == user.id
        usage = await kit.plan_service.get_usage_info(user.id, FEATURE)
        assert (usage.used, usage.limit) == (9, 100)
        assert len(await world.user_plans(user.id)) == 2  # free, then pro

    async def test_parallel_first_sign_ins_make_one_account(
        self, kit: IdentityPlanKit, world: World, sign_in: SignIn
    ) -> None:
        account = google_account("race@example.com")
        results = await asyncio.gather(*(sign_in(account) for _ in range(8)))
        assert len({user.id for user, _, _ in results}) == 1
        user_id = results[0][0].id
        assert len(await world.user_plans(user_id)) == 1
        assert await world.scalar(select(func.count()).select_from(UserProviderModel)) == 1
        for _, _, refresh in results:
            await kit.auth_service.refresh_tokens(refresh)

    async def test_an_unverified_email_cannot_take_over_an_account(
        self, world: World, sign_in: SignIn
    ) -> None:
        victim, *_ = await sign_in(google_account("victim@example.com", sub="victim"))
        attacker = google_account("victim@example.com", sub="attacker", verified=False)
        with pytest.raises(OAuthError):
            await sign_in(attacker)
        subs = await world.scalars(select(UserProviderModel.external_user_id))
        assert subs == ["victim"]
        assert await live_tokens(world, victim.id) == 1

    async def test_bad_codes_lock_the_address_out_and_nobody_else(
        self, start_kit: KitFactory, monkeypatch: pytest.MonkeyPatch, redis_url: str
    ) -> None:
        kit = await start_kit(redis_url=redis_url, lockout_max_attempts=3)
        calls = 0

        async def _authenticate(code: str) -> GoogleUserInfo:
            nonlocal calls
            calls += 1
            if code == "bad":
                raise OAuthError("Invalid authorization code", provider="google")
            return google_account("ok@example.com")

        monkeypatch.setattr(kit.auth_service.google_oauth, "authenticate", _authenticate)
        for _ in range(3):
            with pytest.raises((OAuthError, AccountLockedError)):
                await kit.auth_service.authenticate_google("bad", ip_address="10.0.0.1")
        with pytest.raises(AccountLockedError):
            await kit.auth_service.authenticate_google("good", ip_address="10.0.0.1")
        assert calls == 3  # Google is not called while locked

        await kit.auth_service.authenticate_google("good", ip_address="10.0.0.2")


class TestRefreshOverHttp:
    async def test_rotation_keeps_the_session_and_retires_the_old_cookie(
        self, kit: IdentityPlanKit, world: World, sign_in: SignIn
    ) -> None:
        user, access, refresh = await sign_in(google_account("rotate@example.com"))
        async with browser(build_app(kit)) as client:
            use_session(client, access, refresh)
            for _ in range(3):
                response = await client.post("/auth/refresh")
                assert response.status_code == 200
                rotated = response.cookies["refresh_token"]
                assert rotated != refresh
                use_session(client, response.cookies["access_token"], rotated)
                refresh = rotated
                assert (await client.get("/auth/me")).status_code == 200
        assert await live_tokens(world, user.id) == 1

    async def test_parallel_tabs_share_one_rotation(
        self, start_kit: KitFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Tabs of one browser land on different instances with the same cookie."""
        kits = [await start_kit(redis_url=redis_url) for _ in range(2)]
        world = await seed(kits[0])

        async def _authenticate(_code: str) -> GoogleUserInfo:
            return google_account("tabs@example.com")

        monkeypatch.setattr(kits[0].auth_service.google_oauth, "authenticate", _authenticate)
        user, _, refresh = await kits[0].auth_service.authenticate_google("code")

        results = await asyncio.gather(
            *(kits[i % 2].auth_service.refresh_tokens(refresh) for i in range(10))
        )
        assert len({new for _, _, new in results}) == 1
        assert await live_tokens(world, user.id) == 1

    async def test_an_expired_session_is_refused_and_its_cookies_cleared(
        self, kit: IdentityPlanKit, world: World, sign_in: SignIn
    ) -> None:
        user, access, refresh = await sign_in(google_account("expired@example.com"))
        await world.execute(
            update(RefreshTokenModel)
            .where(RefreshTokenModel.user_id == user.id)
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        async with browser(build_app(kit)) as client:
            use_session(client, access, refresh)
            response = await client.post("/auth/refresh")
        assert response.status_code == 401
        cleared = response.headers.get_list("set-cookie")
        assert any(c.startswith('refresh_token=""') for c in cleared), cleared

    async def test_a_deleted_user_has_no_session_left(
        self, kit: IdentityPlanKit, world: World, sign_in: SignIn
    ) -> None:
        user, access, refresh = await sign_in(google_account("gone@example.com"))
        await kit.plan_service.check_and_consume_quota(user.id, FEATURE)
        await world.execute(delete(UserModel).where(UserModel.id == user.id))
        async with browser(build_app(kit)) as client:
            use_session(client, access, refresh)
            assert (await client.get("/auth/me")).status_code == 401
            assert (await client.post("/auth/refresh")).status_code == 401
        assert await world.user_plans(user.id) == []


class TestLogout:
    async def test_logout_ends_one_device_and_everywhere_ends_all(
        self, kit: IdentityPlanKit, world: World, sign_in: SignIn
    ) -> None:
        account = google_account("devices@example.com")
        user, laptop_access, laptop = await sign_in(account)
        _, phone_access, phone = await sign_in(account)
        _, _, tablet = await sign_in(account)
        async with browser(build_app(kit)) as client:
            use_session(client, laptop_access, laptop)
            assert (await client.post("/auth/logout")).status_code == 204
            use_session(client, laptop_access, laptop)
            assert (await client.post("/auth/refresh")).status_code == 401

            use_session(client, phone_access, phone)
            refreshed = await client.post("/auth/refresh")
            assert refreshed.status_code == 200
            use_session(client, phone_access, refreshed.cookies["refresh_token"])
            everywhere = await client.post("/auth/logout", params={"everywhere": True})
            assert everywhere.status_code == 204
            use_session(client, phone_access, tablet)
            assert (await client.post("/auth/refresh")).status_code == 401
        assert await live_tokens(world, user.id) == 0

    @pytest.mark.parametrize("everywhere", [True, False])
    async def test_logout_during_a_refresh_still_ends_the_session(
        self,
        kit: IdentityPlanKit,
        world: World,
        sign_in: SignIn,
        monkeypatch: pytest.MonkeyPatch,
        everywhere: bool,
    ) -> None:
        """One tab refreshes while the user logs out in another."""
        user, _, refresh = await sign_in(google_account("logout-race@example.com"))
        rotated, commit = asyncio.Event(), asyncio.Event()
        store_tokens = kit.auth_service._create_and_store_tokens

        async def _paused(*args: Any, **kwargs: Any) -> tuple[str, str]:
            tokens = await store_tokens(*args, **kwargs)
            rotated.set()
            await commit.wait()
            return tokens

        monkeypatch.setattr(kit.auth_service, "_create_and_store_tokens", _paused)
        refreshing = asyncio.create_task(kit.auth_service.refresh_tokens(refresh))
        await rotated.wait()
        logging_out = asyncio.create_task(
            kit.auth_service.logout(user.id, refresh_token=refresh, everywhere=everywhere)
        )
        await asyncio.wait({logging_out}, timeout=0.5)  # waits on the row lock, or is done
        commit.set()
        await asyncio.gather(refreshing, logging_out)  # the race is real: both succeed

        assert await live_tokens(world, user.id) == 0


async def test_theft_response_catches_a_rotation_in_flight(
    kit: IdentityPlanKit, world: World, sign_in: SignIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The thief rotates the stolen session while the victim's replay revokes it."""
    user, _, first = await sign_in(google_account("theft@example.com"))
    _, _, stolen = await kit.auth_service.refresh_tokens(first)
    await world.execute(
        update(RefreshTokenModel)
        .where(RefreshTokenModel.user_id == user.id, RefreshTokenModel.revoked_at.is_not(None))
        .values(revoked_at=datetime.now(UTC) - timedelta(days=1))
    )
    await get_state_store().delete(f"token_refresh:{hash_token(first)}")

    rotated, commit = asyncio.Event(), asyncio.Event()
    store_tokens = kit.auth_service._create_and_store_tokens

    async def _paused(*args: Any, **kwargs: Any) -> tuple[str, str]:
        tokens = await store_tokens(*args, **kwargs)
        rotated.set()
        await commit.wait()
        return tokens

    monkeypatch.setattr(kit.auth_service, "_create_and_store_tokens", _paused)
    thief = asyncio.create_task(kit.auth_service.refresh_tokens(stolen))
    await rotated.wait()
    victim = asyncio.create_task(kit.auth_service.refresh_tokens(first))
    await asyncio.wait({victim}, timeout=0.5)
    commit.set()
    with pytest.raises(TokenInvalidError):
        await victim
    await thief  # the race is real: the rotation succeeded

    assert await live_tokens(world, user.id) == 0
