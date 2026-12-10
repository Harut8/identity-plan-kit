"""End-to-end refresh-token reuse detection against a real database.

Drives the real ``AuthService`` (real UoW, repositories, Postgres) through
every way a refresh token gets revoked, then replays it, and checks which
sessions end. Reuse detection never deactivates the account: it revokes the
replayed token's family (one sign-in's session), or every session for a token
issued before ``family_id`` existed.

Regression for the prod incident (2026-11-29 → 2026-12-05): a theft response
revoked every session of a user; days later an idle phone refreshed with its
bulk-revoked token, which looked like a replayed rotated token, and the
(reactivated) user was deactivated again. Only a replayed ROTATED token may
escalate; every other revoked token must end the session quietly — without
relying on Redis state.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from identity_plan_kit.auth.domain.entities import TokenRevokeReason
from identity_plan_kit.auth.domain.exceptions import TokenInvalidError, UserInactiveError
from identity_plan_kit.auth.models.refresh_token import RefreshTokenModel
from identity_plan_kit.auth.models.user import UserModel
from identity_plan_kit.auth.services.auth_service import AuthService
from identity_plan_kit.config import IdentityPlanKitConfig
from identity_plan_kit.rbac.models.role import RoleModel
from identity_plan_kit.shared.security import hash_token
from identity_plan_kit.shared.state_store import InMemoryStateStore

pytest.importorskip("testcontainers")

AUTH_SERVICE = "identity_plan_kit.auth.services.auth_service"


class _Env:
    """Real service + user + a swappable state store (simulates TTL expiry)."""

    def __init__(
        self,
        service: AuthService,
        session_factory: async_sessionmaker[AsyncSession],
        user_id: UUID,
    ) -> None:
        self.service = service
        self.session_factory = session_factory
        self.user_id = user_id
        self.store = InMemoryStateStore()

    def forget_cache(self) -> None:
        """Drop all state-store entries (idempotency cache expired / Redis lost)."""
        self.store = InMemoryStateStore()

    async def login(self, device: str) -> str:
        """Issue a fresh session for a device; returns its refresh token."""
        async with self.service._create_uow() as uow:
            user = await uow.users.get_by_id(self.user_id)
            assert user is not None
            _, refresh = await self.service._create_and_store_tokens(
                user=user, token_repo=uow.tokens, user_agent=device
            )
        return refresh

    async def refresh(self, token: str) -> str:
        _, _, new_refresh = await self.service.refresh_tokens(token)
        return new_refresh

    async def age_revocation(self, token: str, days: int = 6) -> None:
        """Move a token's revocation into the past, beyond the grace window."""
        async with self.session_factory() as session, session.begin():
            await session.execute(
                update(RefreshTokenModel)
                .where(RefreshTokenModel.token_hash == hash_token(token))
                .values(revoked_at=datetime.now(UTC) - timedelta(days=days))
            )

    async def token_row(self, token: str) -> RefreshTokenModel:
        async with self.session_factory() as session:
            row = await session.scalar(
                select(RefreshTokenModel).where(RefreshTokenModel.token_hash == hash_token(token))
            )
            assert row is not None
            return row

    async def family_of(self, token: str) -> UUID | None:
        return (await self.token_row(token)).family_id

    async def make_legacy(self, token: str) -> None:
        """Strip the family, as for a token issued before migration 009."""
        async with self.session_factory() as session, session.begin():
            await session.execute(
                update(RefreshTokenModel)
                .where(RefreshTokenModel.token_hash == hash_token(token))
                .values(family_id=None)
            )

    async def is_active(self) -> bool:
        async with self.session_factory() as session:
            return bool(
                await session.scalar(
                    select(UserModel.is_active).where(UserModel.id == self.user_id)
                )
            )


@pytest.fixture
async def env(
    session_factory: async_sessionmaker[AsyncSession],
    database_url: str,
) -> AsyncGenerator[_Env, None]:
    suffix = uuid4().hex[:10]
    async with session_factory() as session, session.begin():
        role = RoleModel(code=f"reuse_{suffix}", name="Reuse Test")
        session.add(role)
        await session.flush()
        user = UserModel(
            email=f"reuse_{suffix}@example.com",
            role_id=role.id,
            display_name="Reuse Test",
            is_active=True,
            is_verified=True,
        )
        session.add(user)
        await session.flush()
        user_id, role_id = user.id, role.id

    config = IdentityPlanKitConfig(
        database_url=database_url,
        secret_key="test-secret-key-that-is-at-least-32-characters-long",
        google_client_id="test-client-id",
        google_client_secret="test-client-secret",
        google_redirect_uri="http://localhost/callback",
    )
    environment = _Env(AuthService(config, session_factory), session_factory, user_id)

    with patch(
        "identity_plan_kit.auth.services.auth_service.get_state_store",
        side_effect=lambda: environment.store,
    ):
        yield environment

    async with session_factory() as session, session.begin():
        await session.execute(text("DELETE FROM users WHERE id = :id").bindparams(id=user_id))
        await session.execute(text("DELETE FROM roles WHERE id = :id").bindparams(id=role_id))


class TestRotationRecordsReason:
    async def test_rotation_marks_old_token_rotated(self, env: _Env) -> None:
        old = await env.login("mac")
        new = await env.refresh(old)

        old_row = await env.token_row(old)
        assert old_row.revoked_at is not None
        assert old_row.revoked_reason == TokenRevokeReason.ROTATED
        assert (await env.token_row(new)).revoked_at is None

    async def test_logout_marks_token_logout(self, env: _Env) -> None:
        token = await env.login("mac")
        await env.service.logout(env.user_id, refresh_token=token)

        assert (await env.token_row(token)).revoked_reason == TokenRevokeReason.LOGOUT

    async def test_logout_everywhere_marks_all_tokens(self, env: _Env) -> None:
        mac = await env.login("mac")
        phone = await env.login("phone")
        await env.service.logout(env.user_id, everywhere=True)

        for token in (mac, phone):
            assert (await env.token_row(token)).revoked_reason == TokenRevokeReason.LOGOUT_ALL


class TestTokenFamilies:
    async def test_login_starts_a_family_and_rotation_keeps_it(self, env: _Env) -> None:
        first = await env.login("mac")
        family = await env.family_of(first)
        assert family is not None

        second = await env.refresh(first)
        third = await env.refresh(second)

        assert await env.family_of(second) == family
        assert await env.family_of(third) == family

    async def test_each_sign_in_gets_its_own_family(self, env: _Env) -> None:
        mac = await env.login("mac")
        phone = await env.login("phone")

        assert await env.family_of(mac) != await env.family_of(phone)

    async def test_rotating_a_legacy_token_roots_a_family_at_its_id(self, env: _Env) -> None:
        legacy = await env.login("phone")
        await env.make_legacy(legacy)

        child = await env.refresh(legacy)

        assert await env.family_of(child) == (await env.token_row(legacy)).id


class TestReuseEndsOnlyThatSession:
    async def test_replayed_rotated_token_revokes_its_family_only(self, env: _Env) -> None:
        phone = await env.login("phone")
        stolen = await env.login("mac")
        legit = await env.refresh(stolen)  # real client rotates; attacker keeps the old one
        await env.age_revocation(stolen, days=1)
        env.forget_cache()

        with pytest.raises(TokenInvalidError, match="session secured"):
            await env.refresh(stolen)

        assert await env.is_active() is True
        legit_row = await env.token_row(legit)
        assert legit_row.revoked_reason == TokenRevokeReason.REUSE_DETECTED
        assert (await env.token_row(phone)).revoked_at is None
        assert await env.refresh(phone)  # other device keeps working

    async def test_lost_refresh_response_signs_out_that_browser_only(self, env: _Env) -> None:
        """The server rotated, the Set-Cookie never arrived, the browser replays later."""
        laptop = await env.login("laptop")
        browser_cookie = await env.login("mobile-browser")
        await env.refresh(browser_cookie)  # response lost: cookie still holds the old token
        await env.age_revocation(browser_cookie, days=2)
        env.forget_cache()

        with pytest.raises(TokenInvalidError):
            await env.refresh(browser_cookie)

        assert await env.is_active() is True
        assert await env.refresh(laptop)
        assert await env.login("mobile-browser")  # signing in again works

    async def test_thief_cannot_use_the_rotated_successor_after_detection(self, env: _Env) -> None:
        """Whichever side held the newest token loses it once reuse is seen."""
        stolen = await env.login("mac")
        successor = await env.refresh(stolen)
        await env.age_revocation(stolen, days=1)
        env.forget_cache()

        with pytest.raises(TokenInvalidError):
            await env.refresh(stolen)
        with pytest.raises(TokenInvalidError, match="Session ended"):
            await env.refresh(successor)

        assert await env.is_active() is True

    async def test_repeated_replays_stay_harmless(self, env: _Env) -> None:
        phone = await env.login("phone")
        stolen = await env.login("mac")
        await env.refresh(stolen)
        await env.age_revocation(stolen, days=1)
        env.forget_cache()

        for _ in range(3):
            with pytest.raises(TokenInvalidError):
                await env.refresh(stolen)
            env.forget_cache()

        assert await env.is_active() is True
        assert (await env.token_row(phone)).revoked_at is None

    async def test_reuse_deep_in_a_rotation_chain_revokes_the_whole_chain(self, env: _Env) -> None:
        t1 = await env.login("mac")
        t2 = await env.refresh(t1)
        t3 = await env.refresh(t2)
        t4 = await env.refresh(t3)
        await env.age_revocation(t2, days=1)
        env.forget_cache()

        with pytest.raises(TokenInvalidError, match="session secured"):
            await env.refresh(t2)

        assert (await env.token_row(t4)).revoked_reason == TokenRevokeReason.REUSE_DETECTED
        # Rows already revoked keep their original reason.
        assert (await env.token_row(t1)).revoked_reason == TokenRevokeReason.ROTATED
        assert await env.is_active() is True

    async def test_retry_within_grace_window_is_not_theft(self, env: _Env) -> None:
        token = await env.login("mac")
        await env.refresh(token)
        env.forget_cache()  # idempotency entry missing, revocation still recent

        with (
            patch(f"{AUTH_SERVICE}.REFRESH_CONCURRENT_WAIT_SECONDS", 0.2),
            pytest.raises(TokenInvalidError, match="already been used"),
        ):
            await env.refresh(token)

        assert await env.is_active() is True


class TestLegacyTokensWithoutFamily:
    async def test_replayed_legacy_token_ends_every_session(self, env: _Env) -> None:
        phone = await env.login("phone")
        legacy = await env.login("mac")
        await env.make_legacy(legacy)
        await env.refresh(legacy)
        await env.age_revocation(legacy, days=1)
        env.forget_cache()

        with pytest.raises(TokenInvalidError, match="session secured"):
            await env.refresh(legacy)

        assert await env.is_active() is True
        assert (await env.token_row(phone)).revoked_reason == TokenRevokeReason.REUSE_DETECTED

    async def test_replayed_child_of_legacy_token_revokes_its_family_only(self, env: _Env) -> None:
        phone = await env.login("phone")
        legacy = await env.login("mac")
        await env.make_legacy(legacy)
        child = await env.refresh(legacy)
        grandchild = await env.refresh(child)
        await env.age_revocation(child, days=1)
        env.forget_cache()

        with pytest.raises(TokenInvalidError, match="session secured"):
            await env.refresh(child)

        assert (await env.token_row(grandchild)).revoked_reason == TokenRevokeReason.REUSE_DETECTED
        assert (await env.token_row(phone)).revoked_at is None
        assert await env.is_active() is True


class TestConcurrentTabs:
    async def test_tabs_refreshing_at_once_all_get_the_winners_tokens(self, env: _Env) -> None:
        """The winner commits, then writes the cache: losers in that gap must not get a 401."""
        token = await env.login("mac")
        real_set = env.store.set

        async def slow_set(*args: object, **kwargs: object) -> None:
            await asyncio.sleep(0.3)  # widen the commit → cache-write gap
            await real_set(*args, **kwargs)  # type: ignore[arg-type]

        with patch.object(env.store, "set", slow_set):
            results = await asyncio.gather(*(env.refresh(token) for _ in range(5)), return_exceptions=True)

        assert all(isinstance(r, str) for r in results), results
        assert len(set(results)) == 1  # one rotation, shared by every tab
        assert await env.is_active() is True
        assert (await env.token_row(results[0])).revoked_at is None


class TestIntentionalRevocationEndsSession:
    async def test_incident_idle_device_after_theft_response(self, env: _Env) -> None:
        """11-29 theft response on the mac → 12-05 idle phone refresh keeps working."""
        phone = await env.login("phone")
        mac = await env.login("mac")
        await env.refresh(mac)
        await env.age_revocation(mac, days=1)
        env.forget_cache()
        with pytest.raises(TokenInvalidError):
            await env.refresh(mac)  # (false-positive) theft response
        assert await env.is_active() is True

        env.forget_cache()  # phone idles for 6 days

        assert await env.refresh(phone)
        assert await env.is_active() is True

    async def test_idle_device_after_legacy_theft_response(self, env: _Env) -> None:
        """Legacy reuse revoked every session; the idle phone then just ends quietly."""
        phone = await env.login("phone")
        mac = await env.login("mac")
        await env.make_legacy(mac)
        await env.refresh(mac)
        await env.age_revocation(mac, days=1)
        env.forget_cache()
        with pytest.raises(TokenInvalidError):
            await env.refresh(mac)

        await env.age_revocation(phone, days=6)
        env.forget_cache()

        with pytest.raises(TokenInvalidError, match="Session ended"):
            await env.refresh(phone)

        assert await env.is_active() is True

    async def test_stale_tab_after_logout(self, env: _Env) -> None:
        token = await env.login("mac")
        await env.service.logout(env.user_id, refresh_token=token)
        await env.age_revocation(token)
        env.forget_cache()

        with pytest.raises(TokenInvalidError, match="Session ended"):
            await env.refresh(token)

        assert await env.is_active() is True

    async def test_other_device_after_logout_everywhere_without_redis(self, env: _Env) -> None:
        """No state-store data at all (Redis flushed/evicted) — DB alone decides."""
        await env.login("mac")
        phone = await env.login("phone")
        await env.service.logout(env.user_id, everywhere=True)
        await env.age_revocation(phone)
        env.forget_cache()

        with pytest.raises(TokenInvalidError, match="Session ended"):
            await env.refresh(phone)

        assert await env.is_active() is True

    async def test_legacy_row_without_reason(self, env: _Env) -> None:
        """Rows revoked before the migration have NULL reason → ended session."""
        token = await env.login("phone")
        async with env.session_factory() as session, session.begin():
            await session.execute(
                update(RefreshTokenModel)
                .where(RefreshTokenModel.token_hash == hash_token(token))
                .values(
                    revoked_at=datetime.now(UTC) - timedelta(days=6),
                    revoked_reason=None,
                )
            )

        with pytest.raises(TokenInvalidError, match="Session ended"):
            await env.refresh(token)

        assert await env.is_active() is True

    async def test_session_ended_does_not_touch_other_live_sessions(self, env: _Env) -> None:
        stale = await env.login("old-tab")
        live = await env.login("mac")
        await env.service.logout(env.user_id, refresh_token=stale)
        await env.age_revocation(stale)
        env.forget_cache()

        with pytest.raises(TokenInvalidError, match="Session ended"):
            await env.refresh(stale)

        # The live session keeps working.
        assert await env.refresh(live)


class TestInactiveUser:
    async def test_deactivated_user_cannot_rotate(self, env: _Env) -> None:
        token = await env.login("mac")
        async with env.session_factory() as session, session.begin():
            await session.execute(
                update(UserModel).where(UserModel.id == env.user_id).values(is_active=False)
            )

        with pytest.raises(UserInactiveError):
            await env.refresh(token)
