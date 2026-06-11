"""
Regression tests for the auth-module audit fixes (2026-06-10).

Covers:
- F1: OAuth account takeover via unverified provider email
- F2: Concurrent duplicate refresh must not trip theft detection (grace window)
- F3: logout(everywhere=True) writes a per-user tombstone consulted on refresh
- F4: refresh cookie path must reach both /refresh and /logout
- F5: refresh idempotency-hit path verifies the cached token's DB row;
      logout no longer deletes a never-populated idempotency key
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from identity_plan_kit.auth.domain.entities import RefreshToken, User
from identity_plan_kit.auth.domain.exceptions import OAuthError, TokenInvalidError
from identity_plan_kit.auth.handlers.oauth_routes import (
    _clear_auth_cookies,
    _set_auth_cookies,
)
from identity_plan_kit.auth.services.auth_service import (
    LOGOUT_TOMBSTONE_PREFIX,
    LOGOUT_TOMBSTONE_USER_PREFIX,
    AuthService,
)
from identity_plan_kit.config import IdentityPlanKitConfig
from identity_plan_kit.shared.security import create_refresh_token, encrypt_for_cache

pytestmark = pytest.mark.anyio


def _make_refresh_token(config: IdentityPlanKitConfig, user: User) -> tuple[str, str]:
    secret = config.secret_key.get_secret_value()
    return create_refresh_token(
        data={"sub": str(user.id)},
        secret_key=secret,
        algorithm=config.algorithm,
        expires_delta=timedelta(days=30),
    )


def _mock_uow() -> AsyncMock:
    uow = AsyncMock()
    uow.__aenter__ = AsyncMock(return_value=uow)
    uow.__aexit__ = AsyncMock(return_value=None)
    return uow


# =============================================================================
# F1 — Unverified provider email must not link/create by email match
# =============================================================================


class TestUnverifiedEmailGate:
    """`email_verified=False` blocks email-based linking AND account creation."""

    def _google_user(self, email_verified: bool) -> MagicMock:
        gu = MagicMock()
        gu.id = "google_sub_123"
        gu.email = "victim@example.com"
        gu.name = "Some Name"
        gu.picture = None
        gu.email_verified = email_verified
        return gu

    async def test_unverified_email_without_existing_link_raises(
        self,
        mock_config: IdentityPlanKitConfig,
    ) -> None:
        """No existing provider link + unverified email -> OAuthError, no link/create."""
        mock_uow = _mock_uow()
        mock_uow.users.get_by_provider = AsyncMock(return_value=None)
        mock_uow.users.get_or_create_with_provider = AsyncMock()

        mock_lockout = AsyncMock()
        service = AuthService(mock_config, MagicMock())

        with (
            patch.object(service, "_create_uow", return_value=mock_uow),
            patch.object(service, "_get_lockout_manager", return_value=mock_lockout),
            patch.object(
                service._google_oauth,
                "authenticate",
                return_value=self._google_user(email_verified=False),
            ),
            pytest.raises(OAuthError, match="Email not verified"),
        ):
            await service.authenticate_google(code="auth_code_123")

        # The email-keyed link/create path was never reached.
        mock_uow.users.get_or_create_with_provider.assert_not_called()

    async def test_unverified_email_with_existing_provider_link_succeeds(
        self,
        mock_config: IdentityPlanKitConfig,
        mock_user: User,
    ) -> None:
        """Provider-identity match (sub already linked) keeps working."""
        mock_role = MagicMock()
        mock_role.id = uuid4()
        mock_plan = MagicMock()
        mock_plan.id = uuid4()

        mock_uow = _mock_uow()
        # The exact Google sub is already linked to this user.
        mock_uow.users.get_by_provider = AsyncMock(return_value=mock_user)
        mock_uow.users.get_or_create_with_provider = AsyncMock(
            return_value=(mock_user, False)
        )
        mock_uow.rbac.get_role_by_code = AsyncMock(return_value=mock_role)
        mock_uow.plans.get_plan_by_code = AsyncMock(return_value=mock_plan)
        mock_uow.tokens.create = AsyncMock()

        mock_lockout = AsyncMock()
        service = AuthService(mock_config, MagicMock())

        with (
            patch.object(service, "_create_uow", return_value=mock_uow),
            patch.object(service, "_get_lockout_manager", return_value=mock_lockout),
            patch.object(
                service._google_oauth,
                "authenticate",
                return_value=self._google_user(email_verified=False),
            ),
        ):
            user, access_token, refresh_token = await service.authenticate_google(
                code="auth_code_123"
            )

        assert user.id == mock_user.id
        assert access_token
        assert refresh_token

    async def test_verified_email_does_not_query_provider_link(
        self,
        mock_config: IdentityPlanKitConfig,
        mock_user: User,
    ) -> None:
        """Verified email follows the normal path with no extra gate query."""
        mock_role = MagicMock()
        mock_role.id = uuid4()
        mock_plan = MagicMock()
        mock_plan.id = uuid4()

        mock_uow = _mock_uow()
        mock_uow.users.get_by_provider = AsyncMock()
        mock_uow.users.get_or_create_with_provider = AsyncMock(
            return_value=(mock_user, False)
        )
        mock_uow.rbac.get_role_by_code = AsyncMock(return_value=mock_role)
        mock_uow.plans.get_plan_by_code = AsyncMock(return_value=mock_plan)
        mock_uow.tokens.create = AsyncMock()

        mock_lockout = AsyncMock()
        service = AuthService(mock_config, MagicMock())

        with (
            patch.object(service, "_create_uow", return_value=mock_uow),
            patch.object(service, "_get_lockout_manager", return_value=mock_lockout),
            patch.object(
                service._google_oauth,
                "authenticate",
                return_value=self._google_user(email_verified=True),
            ),
        ):
            user, _, _ = await service.authenticate_google(code="auth_code_123")

        assert user.id == mock_user.id
        mock_uow.users.get_by_provider.assert_not_called()


# =============================================================================
# F2 — Concurrent duplicate refresh: grace window instead of theft escalation
# =============================================================================


class TestConcurrentRefreshGraceWindow:
    """A token revoked within the idempotency TTL is a benign concurrent retry."""

    async def test_recently_revoked_token_does_not_deactivate(
        self,
        mock_config: IdentityPlanKitConfig,
        mock_user: User,
    ) -> None:
        refresh_tok, token_hash = _make_refresh_token(mock_config, mock_user)

        # Revoked 5s ago — within the idempotency TTL (default 30s).
        revoked = RefreshToken(
            id=uuid4(),
            user_id=mock_user.id,
            token_hash=token_hash,
            expires_at=datetime.now(UTC) + timedelta(days=30),
            created_at=datetime.now(UTC) - timedelta(hours=1),
            revoked_at=datetime.now(UTC) - timedelta(seconds=5),
        )

        mock_uow = _mock_uow()
        mock_uow.tokens.get_by_hash_any = AsyncMock(return_value=revoked)
        mock_uow.tokens.revoke_all_for_user = AsyncMock()
        mock_uow.users.deactivate = AsyncMock()

        mock_state_store = AsyncMock()
        mock_state_store.get = AsyncMock(return_value=None)

        service = AuthService(mock_config, MagicMock())

        with (
            patch.object(service, "_create_uow", return_value=mock_uow),
            patch(
                "identity_plan_kit.auth.services.auth_service.get_state_store",
                return_value=mock_state_store,
            ),
            pytest.raises(TokenInvalidError),
        ):
            await service.refresh_tokens(refresh_tok)

        # No security escalation against the legitimate retrying client.
        mock_uow.tokens.revoke_all_for_user.assert_not_called()
        mock_uow.users.deactivate.assert_not_called()

    async def test_old_revoked_token_still_escalates(
        self,
        mock_config: IdentityPlanKitConfig,
        mock_user: User,
    ) -> None:
        refresh_tok, token_hash = _make_refresh_token(mock_config, mock_user)

        revoked = RefreshToken(
            id=uuid4(),
            user_id=mock_user.id,
            token_hash=token_hash,
            expires_at=datetime.now(UTC) + timedelta(days=30),
            created_at=datetime.now(UTC) - timedelta(hours=1),
            revoked_at=datetime.now(UTC) - timedelta(minutes=30),
        )

        mock_uow = _mock_uow()
        mock_uow.tokens.get_by_hash_any = AsyncMock(return_value=revoked)
        mock_uow.tokens.revoke_all_for_user = AsyncMock()
        mock_uow.users.get_by_id = AsyncMock(return_value=mock_user)
        mock_uow.users.deactivate = AsyncMock()

        mock_state_store = AsyncMock()
        mock_state_store.get = AsyncMock(return_value=None)

        service = AuthService(mock_config, MagicMock())

        with (
            patch.object(service, "_create_uow", return_value=mock_uow),
            patch(
                "identity_plan_kit.auth.services.auth_service.get_state_store",
                return_value=mock_state_store,
            ),
            pytest.raises(TokenInvalidError),
        ):
            await service.refresh_tokens(refresh_tok)

        mock_uow.tokens.revoke_all_for_user.assert_called_once_with(mock_user.id)
        mock_uow.users.deactivate.assert_called_once()


# =============================================================================
# F3 — logout(everywhere=True) tombstone prevents post-logout theft escalation
# =============================================================================


class TestLogoutEverywhereTombstone:
    """Stale-tab refresh after 'log out everywhere' must not deactivate the user."""

    async def test_logout_everywhere_writes_user_tombstone(
        self,
        mock_config: IdentityPlanKitConfig,
        mock_user: User,
    ) -> None:
        mock_uow = _mock_uow()
        mock_uow.tokens.revoke_all_for_user = AsyncMock(return_value=3)

        mock_state_store = AsyncMock()
        service = AuthService(mock_config, MagicMock())

        with (
            patch.object(service, "_create_uow", return_value=mock_uow),
            patch(
                "identity_plan_kit.auth.services.auth_service.get_state_store",
                return_value=mock_state_store,
            ),
        ):
            await service.logout(user_id=mock_user.id, everywhere=True)

        mock_state_store.set.assert_called_once()
        call = mock_state_store.set.call_args
        key, value = call.args[0], call.args[1]
        assert key == f"{LOGOUT_TOMBSTONE_USER_PREFIX}{mock_user.id}"
        assert "logged_out_at" in value
        # TTL bounded by the refresh token's natural lifetime (config-driven).
        assert call.kwargs["ttl_seconds"] == mock_config.refresh_token_expire_days * 86400
        # The logout timestamp must NOT be after the tokens' revoked_at —
        # it is captured before revoke_all so revoked_at >= logged_out_at.
        logged_out_at = datetime.fromisoformat(value["logged_out_at"])
        assert logged_out_at <= datetime.now(UTC)

    async def test_logout_everywhere_is_best_effort_on_store_failure(
        self,
        mock_config: IdentityPlanKitConfig,
        mock_user: User,
    ) -> None:
        mock_uow = _mock_uow()
        mock_uow.tokens.revoke_all_for_user = AsyncMock(return_value=1)

        mock_state_store = AsyncMock()
        mock_state_store.set = AsyncMock(side_effect=RuntimeError("redis down"))

        service = AuthService(mock_config, MagicMock())

        with (
            patch.object(service, "_create_uow", return_value=mock_uow),
            patch(
                "identity_plan_kit.auth.services.auth_service.get_state_store",
                return_value=mock_state_store,
            ),
        ):
            # Must not propagate the state-store failure.
            await service.logout(user_id=mock_user.id, everywhere=True)

        mock_uow.tokens.revoke_all_for_user.assert_called_once_with(mock_user.id)

    async def test_refresh_after_logout_everywhere_raises_session_ended(
        self,
        mock_config: IdentityPlanKitConfig,
        mock_user: User,
    ) -> None:
        refresh_tok, token_hash = _make_refresh_token(mock_config, mock_user)

        logged_out_at = datetime.now(UTC) - timedelta(minutes=10)
        # Token revoked BY that logout (revoked_at >= logged_out_at).
        revoked = RefreshToken(
            id=uuid4(),
            user_id=mock_user.id,
            token_hash=token_hash,
            expires_at=datetime.now(UTC) + timedelta(days=30),
            created_at=datetime.now(UTC) - timedelta(hours=1),
            revoked_at=logged_out_at + timedelta(seconds=1),
        )

        mock_uow = _mock_uow()
        mock_uow.tokens.get_by_hash_any = AsyncMock(return_value=revoked)
        mock_uow.tokens.revoke_all_for_user = AsyncMock()
        mock_uow.users.deactivate = AsyncMock()

        async def get_side_effect(key: str):
            if key.startswith(LOGOUT_TOMBSTONE_USER_PREFIX):
                return {"logged_out_at": logged_out_at.isoformat()}
            return None

        mock_state_store = AsyncMock()
        mock_state_store.get = AsyncMock(side_effect=get_side_effect)

        service = AuthService(mock_config, MagicMock())

        with (
            patch.object(service, "_create_uow", return_value=mock_uow),
            patch(
                "identity_plan_kit.auth.services.auth_service.get_state_store",
                return_value=mock_state_store,
            ),
            pytest.raises(TokenInvalidError, match="Session ended"),
        ):
            await service.refresh_tokens(refresh_tok)

        # No theft escalation: account stays active, other tokens untouched.
        mock_uow.tokens.revoke_all_for_user.assert_not_called()
        mock_uow.users.deactivate.assert_not_called()

    async def test_token_revoked_before_logout_still_escalates(
        self,
        mock_config: IdentityPlanKitConfig,
        mock_user: User,
    ) -> None:
        """A token rotated away BEFORE the logout and replayed after is theft."""
        refresh_tok, token_hash = _make_refresh_token(mock_config, mock_user)

        logged_out_at = datetime.now(UTC) - timedelta(minutes=5)
        revoked = RefreshToken(
            id=uuid4(),
            user_id=mock_user.id,
            token_hash=token_hash,
            expires_at=datetime.now(UTC) + timedelta(days=30),
            created_at=datetime.now(UTC) - timedelta(hours=1),
            revoked_at=logged_out_at - timedelta(minutes=15),
        )

        mock_uow = _mock_uow()
        mock_uow.tokens.get_by_hash_any = AsyncMock(return_value=revoked)
        mock_uow.tokens.revoke_all_for_user = AsyncMock()
        mock_uow.users.get_by_id = AsyncMock(return_value=mock_user)
        mock_uow.users.deactivate = AsyncMock()

        async def get_side_effect(key: str):
            if key.startswith(LOGOUT_TOMBSTONE_USER_PREFIX):
                return {"logged_out_at": logged_out_at.isoformat()}
            return None

        mock_state_store = AsyncMock()
        mock_state_store.get = AsyncMock(side_effect=get_side_effect)

        service = AuthService(mock_config, MagicMock())

        with (
            patch.object(service, "_create_uow", return_value=mock_uow),
            patch(
                "identity_plan_kit.auth.services.auth_service.get_state_store",
                return_value=mock_state_store,
            ),
            pytest.raises(TokenInvalidError),
        ):
            await service.refresh_tokens(refresh_tok)

        mock_uow.tokens.revoke_all_for_user.assert_called_once_with(mock_user.id)
        mock_uow.users.deactivate.assert_called_once()


# =============================================================================
# F4 — Refresh cookie path must cover both /refresh and /logout
# =============================================================================


class TestRefreshCookiePath:
    """The cookie is scoped to the auth prefix, not the /refresh endpoint."""

    @pytest.fixture
    def cfg(self) -> IdentityPlanKitConfig:
        return IdentityPlanKitConfig(
            database_url="postgresql+asyncpg://test:test@localhost:5432/test",
            secret_key="test-secret-key-that-is-at-least-32-chars",
            google_client_id="x",
            google_client_secret="y",
            google_redirect_uri="http://localhost/cb",
            api_prefix="/api/v1",
            auth_prefix="/auth",
        )

    def _cookie_call(self, mock_calls, key: str):
        for call in mock_calls:
            if call.kwargs.get("key") == key:
                return call
        raise AssertionError(f"no cookie call for key={key}")

    def test_set_refresh_cookie_path_is_auth_prefix(
        self, cfg: IdentityPlanKitConfig
    ) -> None:
        response = MagicMock()
        _set_auth_cookies(response, "access", "refresh", cfg)

        call = self._cookie_call(response.set_cookie.call_args_list, "refresh_token")
        path = call.kwargs["path"]
        assert path == "/api/v1/auth"
        # The whole point: the browser sends the cookie to BOTH endpoints.
        assert f"{path}/refresh".startswith(path)
        assert f"{path}/logout".startswith(path)
        # And it is no longer scoped to the refresh endpoint only.
        assert not path.endswith("/refresh")

    def test_clear_refresh_cookie_path_matches_set(
        self, cfg: IdentityPlanKitConfig
    ) -> None:
        set_response = MagicMock()
        _set_auth_cookies(set_response, "access", "refresh", cfg)
        set_path = self._cookie_call(
            set_response.set_cookie.call_args_list, "refresh_token"
        ).kwargs["path"]

        clear_response = MagicMock()
        _clear_auth_cookies(clear_response, cfg)
        clear_path = self._cookie_call(
            clear_response.delete_cookie.call_args_list, "refresh_token"
        ).kwargs["path"]

        assert clear_path == set_path

    def test_empty_prefixes_fall_back_to_root(self) -> None:
        cfg = IdentityPlanKitConfig(
            database_url="postgresql+asyncpg://test:test@localhost:5432/test",
            secret_key="test-secret-key-that-is-at-least-32-chars",
            google_client_id="x",
            google_client_secret="y",
            google_redirect_uri="http://localhost/cb",
            api_prefix="",
            auth_prefix="",
        )
        response = MagicMock()
        _set_auth_cookies(response, "access", "refresh", cfg)
        call = self._cookie_call(response.set_cookie.call_args_list, "refresh_token")
        assert call.kwargs["path"] == "/"


# =============================================================================
# F5 — Idempotency-hit path verifies the cached token row; logout doesn't
#      delete the (never-populated) idempotency key
# =============================================================================


class TestIdempotencyHitVerifiesDbRow:
    """Cached tokens are only returned if the cached refresh row is still live."""

    async def test_idempotency_hit_with_revoked_cached_token_raises(
        self,
        mock_config: IdentityPlanKitConfig,
        mock_user: User,
    ) -> None:
        secret = mock_config.secret_key.get_secret_value()
        presented_token, _ = _make_refresh_token(mock_config, mock_user)

        cached_entry = {
            "user_id": str(mock_user.id),
            "access_token_enc": encrypt_for_cache("cached-access", secret),
            "refresh_token_enc": encrypt_for_cache("cached-refresh", secret),
        }

        mock_uow = _mock_uow()
        mock_uow.users.get_by_id = AsyncMock(return_value=mock_user)
        # The cached refresh token's row is gone/revoked (e.g. logout).
        mock_uow.tokens.get_by_hash = AsyncMock(return_value=None)

        mock_state_store = AsyncMock()
        mock_state_store.get = AsyncMock(return_value=cached_entry)
        mock_state_store.delete = AsyncMock()

        service = AuthService(mock_config, MagicMock())

        with (
            patch.object(service, "_create_uow", return_value=mock_uow),
            patch(
                "identity_plan_kit.auth.services.auth_service.get_state_store",
                return_value=mock_state_store,
            ),
            pytest.raises(TokenInvalidError),
        ):
            await service.refresh_tokens(presented_token)

        # Stale idempotency entry is removed so it cannot be replayed again.
        mock_state_store.delete.assert_called_once()

    async def test_idempotency_hit_with_live_cached_token_returns_pair(
        self,
        mock_config: IdentityPlanKitConfig,
        mock_user: User,
    ) -> None:
        secret = mock_config.secret_key.get_secret_value()
        presented_token, _ = _make_refresh_token(mock_config, mock_user)

        cached_entry = {
            "user_id": str(mock_user.id),
            "access_token_enc": encrypt_for_cache("cached-access", secret),
            "refresh_token_enc": encrypt_for_cache("cached-refresh", secret),
        }

        live_row = RefreshToken(
            id=uuid4(),
            user_id=mock_user.id,
            token_hash="whatever",
            expires_at=datetime.now(UTC) + timedelta(days=30),
            created_at=datetime.now(UTC),
        )

        mock_uow = _mock_uow()
        mock_uow.users.get_by_id = AsyncMock(return_value=mock_user)
        mock_uow.tokens.get_by_hash = AsyncMock(return_value=live_row)

        mock_state_store = AsyncMock()
        mock_state_store.get = AsyncMock(return_value=cached_entry)

        service = AuthService(mock_config, MagicMock())

        with (
            patch.object(service, "_create_uow", return_value=mock_uow),
            patch(
                "identity_plan_kit.auth.services.auth_service.get_state_store",
                return_value=mock_state_store,
            ),
        ):
            user, access, refresh = await service.refresh_tokens(presented_token)

        assert user.id == mock_user.id
        assert access == "cached-access"
        assert refresh == "cached-refresh"

    async def test_logout_does_not_delete_idempotency_key(
        self,
        mock_config: IdentityPlanKitConfig,
        mock_user: User,
    ) -> None:
        """The old delete targeted hash(presented B) but entries are keyed by hash(A)."""
        refresh_tok, token_hash = _make_refresh_token(mock_config, mock_user)

        stored_token = RefreshToken(
            id=uuid4(),
            user_id=mock_user.id,
            token_hash=token_hash,
            expires_at=datetime.now(UTC) + timedelta(days=30),
            created_at=datetime.now(UTC),
        )

        mock_uow = _mock_uow()
        mock_uow.tokens.get_by_hash = AsyncMock(return_value=stored_token)
        mock_uow.tokens.revoke = AsyncMock()

        mock_state_store = AsyncMock()

        service = AuthService(mock_config, MagicMock())

        with (
            patch.object(service, "_create_uow", return_value=mock_uow),
            patch(
                "identity_plan_kit.auth.services.auth_service.get_state_store",
                return_value=mock_state_store,
            ),
        ):
            await service.logout(mock_user.id, refresh_token=refresh_tok)

        mock_uow.tokens.revoke.assert_called_once_with(stored_token.id)
        # No wrong-key delete...
        mock_state_store.delete.assert_not_called()
        # ...but the per-token logout tombstone is still written.
        tombstone_call = mock_state_store.set.call_args
        assert tombstone_call.args[0] == f"{LOGOUT_TOMBSTONE_PREFIX}{token_hash}"
