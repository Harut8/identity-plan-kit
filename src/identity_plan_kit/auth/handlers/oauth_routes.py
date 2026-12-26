"""OAuth authentication routes."""

import hashlib
import re
import secrets
from typing import Annotated
from urllib.parse import urlencode, urlparse
from uuid import UUID

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse

from identity_plan_kit.auth.dependencies import CurrentUser, get_logout_user_id
from identity_plan_kit.auth.dto.requests import UpdateProfileRequest
from identity_plan_kit.auth.dto.responses import (
    AuthURLResponse,
    PlanInfoResponse,
    ProfileResponse,
    TokenResponse,
    UserResponse,
)
from identity_plan_kit.config import IdentityPlanKitConfig
from identity_plan_kit.shared.constants import UNSET
from identity_plan_kit.shared.http_utils import get_client_ip, get_user_agent
from identity_plan_kit.shared.logging import get_logger
from identity_plan_kit.shared.rate_limiter import get_rate_limiter
from identity_plan_kit.shared.schemas import ResponseModel
from identity_plan_kit.shared.state_store import get_state_store

logger = get_logger(__name__)

# OAuth authorization code format validation.
# Real Google authorization codes are URL-safe base64 with padding and may contain
# `=`, `+`, `/`, `_`, `-`. Length is not formally bounded by the spec; observed
# values reach several hundred characters. We enforce a wide but bounded charset
# and reject control characters / null bytes.
OAUTH_CODE_PATTERN = re.compile(r"^[a-zA-Z0-9_\-./=+%]{10,512}$")

# Ties a sign-in to the browser that started it: /google/start sets it, the
# callback requires it. Another browser can't complete the flow (login CSRF).
OAUTH_BROWSER_COOKIE = "oauth_browser"

# Standard OAuth 2.0 error codes (RFC 6749 §4.1.2.1) plus widely-used providers.
# Anything outside this set is normalized to "unknown_error" before being shown.
_KNOWN_OAUTH_ERRORS: frozenset[str] = frozenset(
    {
        "access_denied",
        "invalid_request",
        "invalid_scope",
        "server_error",
        "temporarily_unavailable",
        "unauthorized_client",
        "unsupported_response_type",
        "interaction_required",
        "login_required",
        "consent_required",
    }
)


def _no_store(response: Response) -> None:
    """Tokens and profiles must not stay in a browser, proxy or CDN cache (RFC 6749 §5.1)."""
    response.headers["Cache-Control"] = "no-store"


def create_auth_router(config: IdentityPlanKitConfig) -> APIRouter:
    """
    Create authentication router with all OAuth endpoints.

    Args:
        config: IdentityPlanKit configuration

    Returns:
        FastAPI router with auth endpoints
    """
    router = APIRouter(tags=["auth"], dependencies=[Depends(_no_store)])

    rate_limiter = get_rate_limiter()
    # NOTE: Don't capture state_store here - get it lazily inside each endpoint
    # This ensures Redis is connected before the store is used
    # (setup() runs before startup() which connects to Redis)

    @router.get(
        "/google/login",
        response_model=ResponseModel[AuthURLResponse],
        summary="Get Google OAuth URL",
        description="Get the URL to navigate the browser to for Google authentication",
    )
    @rate_limiter.limit(config.rate_limit_login, methods=["GET"])
    async def google_login(
        request: Request,
        redirect_url: Annotated[
            str | None,
            Query(description="URL to redirect to after successful authentication"),
        ] = None,
    ) -> ResponseModel[AuthURLResponse]:
        """Get the URL that starts Google sign-in."""
        validated_redirect_url = _require_valid_redirect_url(redirect_url, config)

        if config.oauth_bind_state_to_browser:
            # This response is read by fetch, often cross-origin, where a cookie
            # may be dropped. Hand out a link to our own /google/start instead:
            # the browser navigates to it, so the cookie it sets is first-party.
            # The real state is created there and never returned here; a state
            # known to the caller could be planted in someone else's browser.
            return ResponseModel.ok(
                data=AuthURLResponse(
                    url=_google_start_url(request, validated_redirect_url, config),
                    state=secrets.token_urlsafe(32),
                )
            )

        url, state = await _create_google_authorization(request, validated_redirect_url, config)
        return ResponseModel.ok(data=AuthURLResponse(url=url, state=state))

    @router.get(
        "/google/start",
        status_code=status.HTTP_302_FOUND,
        response_class=RedirectResponse,
        summary="Start Google sign-in",
        description="Navigate the browser here (not fetch): sets a short-lived cookie "
        "and redirects to Google",
    )
    @rate_limiter.limit(config.rate_limit_login, methods=["GET"])
    async def google_start(
        request: Request,
        redirect_url: Annotated[
            str | None,
            Query(description="URL to redirect to after successful authentication"),
        ] = None,
        browser_token: Annotated[
            str | None,
            Cookie(alias=OAUTH_BROWSER_COOKIE, include_in_schema=False),
        ] = None,
    ) -> RedirectResponse:
        """Bind the sign-in to this browser and redirect to Google."""
        validated_redirect_url = _require_valid_redirect_url(redirect_url, config)

        # Reuse the browser's token so sign-ins started in two tabs both work.
        browser_token = browser_token or secrets.token_urlsafe(32)
        url, _state = await _create_google_authorization(
            request, validated_redirect_url, config, browser_token=browser_token
        )

        response = RedirectResponse(url=url, status_code=status.HTTP_302_FOUND)
        response.set_cookie(
            key=OAUTH_BROWSER_COOKIE,
            value=browser_token,
            max_age=config.oauth_state_ttl_seconds,
            httponly=True,
            secure=config.cookie_secure,
            # Never "strict": the callback is a navigation coming from Google.
            samesite="none" if config.cookie_samesite == "none" else "lax",
            path="/",
        )
        return response

    @router.get(
        "/google/callback",
        response_model=ResponseModel[TokenResponse],
        summary="Google OAuth callback",
        description="Handle Google OAuth callback and authenticate user",
    )
    @rate_limiter.limit(config.rate_limit_callback)
    async def google_callback(
        request: Request,
        response: Response,
        code: Annotated[str, Query(description="Authorization code")],
        state: Annotated[str | None, Query(description="State parameter")] = None,
        error: Annotated[str | None, Query(description="Error code")] = None,
        browser_token: Annotated[
            str | None,
            Cookie(alias=OAUTH_BROWSER_COOKIE, include_in_schema=False),
        ] = None,
    ) -> ResponseModel[TokenResponse] | RedirectResponse:
        """Handle Google OAuth callback."""
        if error:
            # Log the raw provider value internally; never reflect it back to the
            # client (XSS / phishing risk). The user-facing detail is generic.
            logger.warning("google_oauth_error", error=error)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Authentication was cancelled or failed. Please try again.",
            )

        # Validate authorization code format (defense in depth)
        if not OAUTH_CODE_PATTERN.match(code):
            logger.warning(
                "oauth_callback_invalid_code_format",
                code_length=len(code),
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid authorization code format",
            )

        # Validate CSRF state (P0 security fix)
        if not state:
            logger.warning("oauth_callback_missing_state")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Missing state parameter",
            )

        # Atomically get and delete state (one-time use)
        # Get state store lazily to ensure Redis is connected after startup()
        state_store = get_state_store()
        stored_state = await state_store.get_and_delete(f"oauth_state:{state}")
        # A missing entry and a malformed (non-dict) entry are both treated as
        # an invalid state: the payload is written by login() as a dict.
        if not isinstance(stored_state, dict):
            # SECURITY FIX: Add diagnostic info for multi-instance deployments
            from identity_plan_kit.shared.state_store import get_state_store_manager

            manager = get_state_store_manager()
            backend_type = manager.backend_type if manager.is_initialized else "unknown"
            logger.warning(
                "oauth_callback_invalid_state",
                backend_type=backend_type,
                hint="If running multiple instances, ensure Redis is configured (IPK_REDIS_URL)"
                if backend_type == "memory"
                else None,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired state parameter",
            )

        # The browser finishing the sign-in must be the one that started it.
        # Otherwise an attacker can send a victim their own callback URL and
        # sign the victim in to the attacker's account.
        browser_hash = stored_state.get("browser_hash")
        if browser_hash is None:
            is_same_browser = not config.oauth_bind_state_to_browser
        else:
            is_same_browser = browser_token is not None and secrets.compare_digest(
                str(browser_hash), _hash_browser_token(browser_token)
            )
        if not is_same_browser:
            logger.warning(
                "oauth_callback_browser_mismatch",
                has_cookie=browser_token is not None,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired state parameter",
            )

        # SECURITY FIX: Validate additional entropy (defense-in-depth)
        # Verify user agent matches to detect potential state theft
        current_user_agent = get_user_agent(request) or ""
        current_ua_hash = hashlib.sha256(current_user_agent.encode()).hexdigest()[:16]
        stored_ua_hash = stored_state.get("ua_hash")

        if stored_ua_hash and stored_ua_hash != current_ua_hash:
            # SECURITY FIX: Configurable user-agent mismatch handling
            logger.warning(
                "oauth_callback_user_agent_mismatch",
                stored_ua_hash=stored_ua_hash,
                current_ua_hash=current_ua_hash,
                strict_mode=config.oauth_strict_ua_verification,
            )
            if config.oauth_strict_ua_verification:
                # In strict mode, block the request for high-security environments
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Security verification failed. Please try logging in again.",
                )

        kit = request.app.state.identity_plan_kit
        auth_service = kit.auth_service

        # Let OAuthError / UserInactiveError propagate to the registered
        # global exception handlers (error-handling.md): they produce the
        # canonical error codes (OAUTH_ERROR, USER_INACTIVE) instead of
        # generic HTTP ones.
        _user, access_token, refresh_token = await auth_service.authenticate_google(
            code=code,
            user_agent=get_user_agent(request),
            ip_address=get_client_ip(request, trust_proxy=config.trust_proxy_headers),
        )

        # Check if we need to redirect to frontend
        redirect_url = stored_state.get("redirect_url")
        if isinstance(redirect_url, str) and redirect_url:
            # Create redirect response and set cookies on it
            redirect_response = RedirectResponse(
                url=redirect_url,
                status_code=status.HTTP_302_FOUND,
            )
            _set_auth_cookies(redirect_response, access_token, refresh_token, config)
            return redirect_response

        # Set tokens in cookies
        _set_auth_cookies(response, access_token, refresh_token, config)

        return ResponseModel.ok(
            data=TokenResponse(
                access_token=access_token,
                token_type="bearer",  # noqa: S106
                expires_in=config.access_token_expire_minutes * 60,
            )
        )

    @router.post(
        "/refresh",
        response_model=ResponseModel[TokenResponse],
        summary="Refresh tokens",
        description="Get new access token using refresh token",
    )
    @rate_limiter.limit(config.rate_limit_refresh)
    async def refresh_tokens(
        request: Request,
        response: Response,
        refresh_token: Annotated[
            str | None,
            Cookie(alias="refresh_token", description="Refresh token"),
        ] = None,
    ) -> ResponseModel[TokenResponse]:
        """Refresh access token."""
        if not refresh_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Refresh token not provided",
            )

        kit = request.app.state.identity_plan_kit
        auth_service = kit.auth_service

        # Let TokenExpiredError / TokenInvalidError / UserInactiveError
        # propagate to the registered global exception handlers
        # (error-handling.md): they produce the canonical error codes and
        # clear the auth cookies for failed refresh requests (the cookie
        # clearing previously done here lives in exception_handlers now).
        _user, access_token, new_refresh_token = await auth_service.refresh_tokens(
            refresh_token=refresh_token,
            user_agent=get_user_agent(request),
            ip_address=get_client_ip(request, trust_proxy=config.trust_proxy_headers),
        )

        # Update cookies with new tokens
        _set_auth_cookies(response, access_token, new_refresh_token, config)

        return ResponseModel.ok(
            data=TokenResponse(
                access_token=access_token,
                token_type="bearer",  # noqa: S106
                expires_in=config.access_token_expire_minutes * 60,
            )
        )

    @router.post(
        "/logout",
        status_code=status.HTTP_204_NO_CONTENT,
        summary="Logout",
        description="Logout current session or all sessions",
    )
    @rate_limiter.limit(config.rate_limit_logout)
    async def logout(
        request: Request,
        response: Response,
        user_id: Annotated[UUID, Depends(get_logout_user_id)],
        everywhere: bool = False,
        refresh_token: Annotated[
            str | None,
            Cookie(alias="refresh_token"),
        ] = None,
    ) -> None:
        """Logout user (works with only the refresh cookie once the access token expired)."""
        kit = request.app.state.identity_plan_kit
        auth_service = kit.auth_service

        await auth_service.logout(
            user_id=user_id,
            refresh_token=refresh_token,
            everywhere=everywhere,
        )

        _clear_auth_cookies(response, config)

    @router.get(
        "/me",
        response_model=ResponseModel[UserResponse],
        summary="Get current user",
        description="Get information about the authenticated user",
    )
    @rate_limiter.limit(config.rate_limit_profile)
    async def get_me(request: Request, user: CurrentUser) -> ResponseModel[UserResponse]:  # noqa: ARG001
        """Get current authenticated user."""
        return ResponseModel.ok(
            data=UserResponse(
                id=user.id,
                email=user.email,
                display_name=user.display_name,
                picture_url=user.picture_url,
                metadata=user.metadata,
                role_code=user.role_code,
                is_active=user.is_active,
                is_verified=user.is_verified,
                created_at=user.created_at,
            )
        )

    @router.get(
        "/profile",
        response_model=ResponseModel[ProfileResponse],
        summary="Get user profile",
        description="Get complete user profile including role, permissions, and current plan",
    )
    @rate_limiter.limit(config.rate_limit_profile)
    async def get_profile(request: Request, user: CurrentUser) -> ResponseModel[ProfileResponse]:
        """Get complete user profile with permissions and plan."""
        kit = request.app.state.identity_plan_kit

        # Get user role-based permissions
        user_permissions = await kit.rbac_service.get_user_permissions(
            user_id=user.id,
            role_id=user.role_id,
        )

        # Get user plan with full details in a single optimized query
        plan_info = None
        result = await kit.plan_service.get_user_plan_with_details(user.id)
        if result:
            user_plan, plan = result
            plan_info = PlanInfoResponse(
                code=plan.code,
                name=plan.name,
                started_at=user_plan.started_at,
                ends_at=user_plan.ends_at,
                is_active=user_plan.is_active,
                permissions=sorted(plan.permissions),
            )

        return ResponseModel.ok(
            data=ProfileResponse(
                id=user.id,
                email=user.email,
                display_name=user.display_name,
                picture_url=user.picture_url,
                metadata=user.metadata,
                role_code=user.role_code,
                is_active=user.is_active,
                is_verified=user.is_verified,
                created_at=user.created_at,
                user_permissions=sorted(user_permissions),
                plan=plan_info,
            )
        )

    @router.patch(
        "/profile",
        response_model=ResponseModel[UserResponse],
        summary="Update user profile",
        description="Update current user's display name and/or profile picture",
    )
    @rate_limiter.limit(config.rate_limit_profile)
    async def update_profile(
        request: Request,  # Required for rate limiter
        user: CurrentUser,
        body: UpdateProfileRequest,
    ) -> ResponseModel[UserResponse]:
        """Update user profile (display_name, picture_url, metadata)."""
        # Check if at least one field is being updated. picture_url and
        # metadata use model_fields_set so an explicit "clear" (empty string /
        # null, normalized to None by the DTO) counts as "provided".
        has_metadata = "metadata" in body.model_fields_set
        has_picture_url = "picture_url" in body.model_fields_set
        if body.display_name is None and not has_picture_url and not has_metadata:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="At least one field (display_name, picture_url, or metadata) must be provided",
            )

        kit = request.app.state.identity_plan_kit
        auth_service = kit.auth_service

        picture_url_arg: str | None | object = UNSET
        if has_picture_url:
            picture_url_arg = body.picture_url

        metadata_arg: dict | None | object = UNSET
        if has_metadata:
            metadata_arg = body.metadata

        updated_user = await auth_service.update_profile(
            user_id=user.id,
            display_name=body.display_name,
            picture_url=picture_url_arg,
            metadata=metadata_arg,
        )

        return ResponseModel.ok(
            data=UserResponse(
                id=updated_user.id,
                email=updated_user.email,
                display_name=updated_user.display_name,
                picture_url=updated_user.picture_url,
                metadata=updated_user.metadata,
                role_code=updated_user.role_code,
                is_active=updated_user.is_active,
                is_verified=updated_user.is_verified,
                created_at=updated_user.created_at,
            )
        )

    return router


async def _create_google_authorization(
    request: Request,
    redirect_url: str | None,
    config: IdentityPlanKitConfig,
    browser_token: str | None = None,
) -> tuple[str, str]:
    """Create the Google authorization URL and store its one-time state."""
    kit = request.app.state.identity_plan_kit
    url, state = kit.auth_service.google_oauth.get_authorization_url()

    # SECURITY FIX: Store state with additional entropy for defense-in-depth
    # Include IP, user agent hash, and nonce to prevent state reuse attacks
    user_agent = get_user_agent(request) or ""

    # Get state store lazily to ensure Redis is connected after startup()
    state_store = get_state_store()
    await state_store.set(
        f"oauth_state:{state}",
        {
            "ip": get_client_ip(request, trust_proxy=config.trust_proxy_headers),
            "ua_hash": hashlib.sha256(user_agent.encode()).hexdigest()[:16],
            "nonce": secrets.token_urlsafe(8),
            "redirect_url": redirect_url,
            "browser_hash": _hash_browser_token(browser_token) if browser_token else None,
        },
        ttl_seconds=config.oauth_state_ttl_seconds,
    )

    logger.debug("oauth_state_stored")
    return url, state


def _hash_browser_token(browser_token: str) -> str:
    """Hash the browser cookie so the state store never holds its value."""
    return hashlib.sha256(browser_token.encode()).hexdigest()


def _google_start_url(
    request: Request,
    redirect_url: str | None,
    config: IdentityPlanKitConfig,
) -> str:
    """
    Build the public URL of /google/start.

    It must be on the host that receives the callback, or the cookie won't come
    back. google_redirect_uri is that host's public URL (correct behind a proxy).
    Only an app with a callback path of its own falls back to the request's host.
    """
    callback_uri = config.google_redirect_uri
    if callback_uri.endswith("/google/callback"):
        start_url = callback_uri.removesuffix("callback") + "start"
    else:
        start_url = str(request.url_for("google_start"))
    if redirect_url is None:
        return start_url
    return f"{start_url}?{urlencode({'redirect_url': redirect_url})}"


def _require_valid_redirect_url(
    redirect_url: str | None,
    config: IdentityPlanKitConfig,
) -> str | None:
    """Return the redirect URL if allowed, None if not given; 400 otherwise (open redirect)."""
    if not redirect_url:
        return None
    validated_redirect_url = _validate_redirect_url(redirect_url, config)
    if validated_redirect_url is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid redirect URL",
        )
    return validated_redirect_url


def _validate_redirect_url(
    redirect_url: str,
    config: IdentityPlanKitConfig,
) -> str | None:
    """
    Validate redirect URL against the allowed list to prevent open redirect attacks.

    Matches scheme + host + (optional path prefix) exactly. A naive `startswith`
    check is bypassable: with allowlist `https://myapp.com`, an attacker can
    use `https://myapp.com.evil.com/...` or `https://myapp.com@evil.com/...`.
    """
    if not config.oauth_allowed_redirect_urls:
        logger.warning(
            "oauth_redirect_url_rejected",
            reason="no_allowed_urls_configured",
            redirect_url=redirect_url[:100],
        )
        return None

    try:
        parsed = urlparse(redirect_url)
    except (ValueError, TypeError):
        logger.warning(
            "oauth_redirect_url_rejected",
            reason="parse_failed",
            redirect_url=redirect_url[:100],
        )
        return None

    # Reject non-HTTP(S), missing host, or URLs carrying credentials in userinfo.
    if parsed.scheme not in ("http", "https"):
        logger.warning("oauth_redirect_url_rejected", reason="bad_scheme")
        return None
    if not parsed.netloc or parsed.username or parsed.password:
        logger.warning("oauth_redirect_url_rejected", reason="bad_authority")
        return None

    for allowed in config.oauth_allowed_redirect_urls:
        try:
            allowed_parsed = urlparse(allowed)
        except (ValueError, TypeError):
            continue
        if parsed.scheme != allowed_parsed.scheme:
            continue
        # Compare hosts case-insensitively; netloc may include a port.
        if parsed.netloc.lower() != allowed_parsed.netloc.lower():
            continue
        # If the allowed entry has a non-empty path, require it as a prefix.
        if (
            allowed_parsed.path
            and allowed_parsed.path != "/"
            and not parsed.path.startswith(allowed_parsed.path)
        ):
            continue
        return redirect_url

    logger.warning(
        "oauth_redirect_url_rejected",
        reason="not_in_allowed_list",
        redirect_url=redirect_url[:100],
    )
    return None


def _set_auth_cookies(
    response: Response,
    access_token: str,
    refresh_token: str,
    config: IdentityPlanKitConfig,
) -> None:
    """Set authentication cookies."""
    # Access token cookie scoped to the API prefix so it isn't sent on every
    # request to the host (e.g., static files, third-party SDKs on subdomains).
    access_path = config.api_prefix or "/"
    response.set_cookie(
        key="access_token",
        value=access_token,
        max_age=config.access_token_expire_minutes * 60,
        httponly=True,
        secure=config.cookie_secure,
        samesite=config.cookie_samesite,
        domain=config.cookie_domain,
        path=access_path,
    )

    # Refresh token cookie scoped to the auth router prefix — it must reach
    # BOTH /refresh and /logout. Scoping it to ".../refresh" meant the browser
    # never sent it on logout, so single-session logout revoked nothing and
    # the token stayed valid for its full lifetime.
    refresh_path = f"{config.api_prefix}{config.auth_prefix}" or "/"
    response.set_cookie(
        key="refresh_token",
        value=refresh_token,
        max_age=config.refresh_token_expire_days * 24 * 60 * 60,
        httponly=True,
        secure=config.cookie_secure,
        samesite=config.cookie_samesite,
        domain=config.cookie_domain,
        path=refresh_path,
    )


def _clear_auth_cookies(
    response: Response,
    config: IdentityPlanKitConfig,
) -> None:
    """
    Clear authentication cookies; the attributes must match _set_auth_cookies.

    Browsers ignore a cross-site Set-Cookie without SameSite=None and Secure, so
    a bare delete would leave the cookies in place when cookie_samesite is "none".
    """
    access_path = config.api_prefix or "/"
    response.delete_cookie(
        key="access_token",
        domain=config.cookie_domain,
        path=access_path,
        secure=config.cookie_secure,
        httponly=True,
        samesite=config.cookie_samesite,
    )
    refresh_path = f"{config.api_prefix}{config.auth_prefix}" or "/"
    response.delete_cookie(
        key="refresh_token",
        domain=config.cookie_domain,
        path=refresh_path,
        secure=config.cookie_secure,
        httponly=True,
        samesite=config.cookie_samesite,
    )
