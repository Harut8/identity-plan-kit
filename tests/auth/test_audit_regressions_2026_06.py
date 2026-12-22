"""
Regression tests for the auth-module audit fixes (2026-06-10).

Covers:
- F1: OAuth account takeover via unverified provider email
- F2: Concurrent duplicate refresh must not trip theft detection (grace window)
- F3: only a replayed ROTATED token escalates; logout / bulk-revoked tokens
      end the session instead (revoked_reason column)
- F4: refresh cookie path must reach both /refresh and /logout
- F5: refresh idempotency-hit path verifies the cached token's DB row;
      logout no longer deletes a never-populated idempotency key
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from identity_plan_kit.auth.domain.entities import RefreshToken, TokenRevokeReason, User
from identity_plan_kit.auth.domain.exceptions import OAuthError, TokenInvalidError
from identity_plan_kit.auth.handlers.oauth_routes import (
    _clear_auth_cookies,
    _set_auth_cookies,
)
from identity_plan_kit.auth.services.auth_service import AuthService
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
            revoked_reason=TokenRevokeReason.ROTATED,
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
            revoked_reason=TokenRevokeReason.ROTATED,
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

        # Legacy token (no family_id): every session of the user ends, but
        # the account is never deactivated.
        mock_uow.tokens.revoke_all_for_user.assert_called_once_with(
            mock_user.id, TokenRevokeReason.REUSE_DETECTED
        )
        mock_uow.users.deactivate.assert_not_called()


# =============================================================================
# F3 — only a replayed ROTATED token escalates to theft detection
# =============================================================================


class TestRevokedReasonGatesTheftDetection:
    """Tokens revoked on purpose end the session; they never deactivate the user."""

    async def test_logout_everywhere_records_reason(
        self,
        mock_config: IdentityPlanKitConfig,
        mock_user: User,
    ) -> None:
        mock_uow = _mock_uow()
        mock_uow.tokens.revoke_all_for_user = AsyncMock(return_value=3)
        service = AuthService(mock_config, MagicMock())

        with patch.object(service, "_create_uow", return_value=mock_uow):
            await service.logout(user_id=mock_user.id, everywhere=True)

        mock_uow.tokens.revoke_all_for_user.assert_called_once_with(
            mock_user.id, TokenRevokeReason.LOGOUT_ALL
        )

    @pytest.mark.parametrize(
        "reason",
        [
            TokenRevokeReason.LOGOUT,
            TokenRevokeReason.LOGOUT_ALL,
            # An idle device whose token was revoked by an earlier reuse
            # response must not deactivate the (reactivated) user again.
            TokenRevokeReason.REUSE_DETECTED,
            # Revoked before the column existed — reason unknown.
            None,
        ],
    )
    async def test_non_rotated_revoked_token_ends_session(
        self,
        mock_config: IdentityPlanKitConfig,
        mock_user: User,
        reason: TokenRevokeReason | None,
    ) -> None:
        refresh_tok, token_hash = _make_refresh_token(mock_config, mock_user)

        # Revoked days ago — far outside the concurrency grace window.
        revoked = RefreshToken(
            id=uuid4(),
            user_id=mock_user.id,
            token_hash=token_hash,
            expires_at=datetime.now(UTC) + timedelta(days=30),
            created_at=datetime.now(UTC) - timedelta(days=10),
            revoked_at=datetime.now(UTC) - timedelta(days=6),
            revoked_reason=reason,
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
            pytest.raises(TokenInvalidError, match="Session ended"),
        ):
            await service.refresh_tokens(refresh_tok)

        mock_uow.tokens.revoke_all_for_user.assert_not_called()
        mock_uow.users.deactivate.assert_not_called()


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
            family_id=uuid4(),
        )

        mock_uow = _mock_uow()
        mock_uow.tokens.get_by_hash_any = AsyncMock(return_value=stored_token)
        mock_uow.tokens.revoke_family = AsyncMock(return_value=1)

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

        mock_uow.tokens.revoke_family.assert_called_once_with(
            stored_token.family_id, TokenRevokeReason.LOGOUT
        )
        # No wrong-key delete.
        mock_state_store.delete.assert_not_called()
