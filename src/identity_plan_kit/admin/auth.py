"""
SQLAdmin Authentication Backend with role-based permissions.

Provides authentication for the SQLAdmin panel with two roles:
- Superadmin: Full permissions (create, edit, delete) - configured via env vars
- Admin: View-only permissions - created by superadmin in the database

Usage:
    from identity_plan_kit.admin import AdminAuthBackend, setup_admin

    # Create authentication backend
    auth_backend = AdminAuthBackend(
        secret_key=config.secret_key.get_secret_value(),
        admin_email=config.admin_email,
        admin_password=config.admin_password.get_secret_value(),
        session_factory=kit.db_manager.async_session_factory,
    )

    # Setup admin with authentication
    admin = setup_admin(
        app,
        kit.db_manager.engine,
        authentication_backend=auth_backend,
    )
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import secrets
from dataclasses import replace
from enum import Enum
from typing import TYPE_CHECKING, Any

from pydantic import SecretStr
from sqladmin.authentication import AuthenticationBackend
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import RedirectResponse

from identity_plan_kit.shared.audit import mask_email
from identity_plan_kit.shared.lockout import (
    AccountLockedError,
    LockoutConfig,
    LockoutManager,
)
from identity_plan_kit.shared.logging import get_logger
from identity_plan_kit.shared.state_store import get_state_store

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from starlette.types import ASGIApp, Receive, Scope, Send

    from identity_plan_kit.auth.models.user import UserModel

logger = get_logger(__name__)

ADMIN_SESSION_COOKIE = "ipk_admin_session"
ADMIN_SESSION_MAX_AGE_SECONDS = 8 * 60 * 60

_SESSION_ID = "admin_session_id"


def _session_key(session_id: str) -> str:
    return f"admin_session:{session_id}"


class _AdminSessionMiddleware:
    """
    SessionMiddleware with a hardened cookie, for SQLAdmin's mounted app.

    SQLAdmin's default is a Lax cookie for the whole host that is never Secure.
    This one is Strict and limited to the admin's own path. Secure follows the
    request's scheme, so admin over plain http (local development) still works.
    """

    def __init__(self, app: ASGIApp, **session_kwargs: Any) -> None:
        self._app = app
        self._session_kwargs = session_kwargs

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        session_app = SessionMiddleware(
            self._app,
            session_cookie=ADMIN_SESSION_COOKIE,
            same_site="strict",
            path=scope.get("root_path") or "/",
            https_only=scope.get("scheme") in ("https", "wss"),
            **self._session_kwargs,
        )
        await session_app(scope, receive, send)


class AdminRole(str, Enum):
    """Admin panel roles with different permission levels."""

    SUPERADMIN = "superadmin"  # Full permissions (env var admin)
    ADMIN = "admin"  # View-only permissions (DB admins created by superadmin)


class AdminAuthBackend(AuthenticationBackend):
    """
    Authentication backend for SQLAdmin with role-based permissions.

    Supports two types of admin users:
    1. Superadmin (from environment variables):
       - Has full permissions: can create, edit, delete all records
       - Credentials set via IPK_ADMIN_EMAIL and IPK_ADMIN_PASSWORD

    2. Admin (from database):
       - Has view-only permissions: can only view records
       - Created by superadmin via the admin panel
       - Must have 'admin' role in the database

    Session data stored:
        - admin_authenticated: bool
        - admin_email: str
        - admin_role: AdminRole value
        - admin_session_id: key of the session's record in the state store

    The cookie is signed, not stored: on its own, a copy of it would work until it
    expires. So each login also writes a record to the state store, and every request
    needs it. Signing out deletes the record, and a changed password no longer matches it.
    """

    def __init__(
        self,
        secret_key: str,
        admin_email: str | None = None,
        admin_password: SecretStr | str | None = None,
        session_factory: async_sessionmaker | None = None,
        lockout_config: LockoutConfig | None = None,
        session_max_age_seconds: int = ADMIN_SESSION_MAX_AGE_SECONDS,
    ) -> None:
        """
        Initialize the admin authentication backend.

        Args:
            secret_key: Secret key for session signing
            admin_email: Superadmin email (from env vars)
            admin_password: Superadmin password (from env vars). Pass either a
                ``SecretStr`` or a plain string; the value is normalised to
                ``SecretStr`` so it does not appear in ``repr()`` or debug logs.
            session_factory: SQLAlchemy async session factory for DB admin lookup
            lockout_config: Optional lockout config (uses defaults otherwise)
            session_max_age_seconds: How long an admin stays logged in. Set it also when you
                bring your own session middleware: the server-side record uses it.

        The backend brings its own session middleware. If your app already runs
        one for the admin path, set ``backend.middlewares = []``.
        """
        super().__init__(secret_key)
        self._proof_key = secret_key.encode()
        self._session_max_age_seconds = session_max_age_seconds
        self.middlewares = [
            Middleware(
                _AdminSessionMiddleware, secret_key=secret_key, max_age=session_max_age_seconds
            )
        ]
        self._admin_email = admin_email
        if admin_password is None:
            self._admin_password: SecretStr | None = None
        elif isinstance(admin_password, SecretStr):
            self._admin_password = admin_password
        else:
            self._admin_password = SecretStr(admin_password)
        self._session_factory = session_factory
        # Own key prefix: failed admin logins must not lock the same email out
        # of Google sign-in, nor the other way round.
        config = lockout_config or LockoutConfig()
        self._lockout_config = replace(
            config, key_prefix=f"admin_{config.key_prefix}", fail_closed=True
        )
        self._lockout_manager: LockoutManager | None = None

    def _get_lockout_manager(self) -> LockoutManager:
        """Lazily build the lockout manager so the state store is initialised."""
        if self._lockout_manager is None:
            self._lockout_manager = LockoutManager(get_state_store(), self._lockout_config)
        return self._lockout_manager

    async def login(self, request: Request) -> bool:
        """
        Handle login form submission.

        Authenticates against:
        1. Superadmin credentials (from env vars) - gets full permissions
        2. Database users with 'admin' role - gets view-only permissions

        Returns:
            True if login successful, False otherwise
        """
        form = await request.form()
        email = form.get("username", "")
        password = form.get("password", "")

        if not email or not password:
            return False

        email_str = str(email)
        password_str = str(password)
        ip_address = request.client.host if request.client else None

        lockout = self._get_lockout_manager()

        # Block locked accounts before doing any password work — keeps the
        # admin-login surface free of timing oracles for locked emails.
        try:
            await lockout.check_lockout(email_str, ip_address)
            # Counted before the password work, or parallel guesses would all
            # pass the check above.
            attempts = await lockout.reserve_attempt(email_str, ip_address)
        except AccountLockedError:
            logger.warning(
                "admin_login_locked",
                email=mask_email(email_str),
            )
            return False
        except Exception:
            # Can't tell whether the account is locked: deny, or a store outage
            # would allow unlimited password guesses.
            logger.exception("admin_login_lockout_unavailable")
            return False

        # Check superadmin credentials first (from env vars)
        if await self._authenticate_superadmin(email_str, password_str):
            await lockout.clear_failures(email_str, ip_address)
            if not await self._start_session(request, email_str, AdminRole.SUPERADMIN):
                return False
            logger.info(
                "admin_login_success",
                email=mask_email(email_str),
                role=AdminRole.SUPERADMIN.value,
            )
            return True

        # Check database admin users
        if await self._authenticate_db_admin(email_str, password_str):
            await lockout.clear_failures(email_str, ip_address)
            if not await self._start_session(request, email_str, AdminRole.ADMIN):
                return False
            logger.info(
                "admin_login_success",
                email=mask_email(email_str),
                role=AdminRole.ADMIN.value,
            )
            return True

        logger.warning(
            "admin_login_failed",
            email=mask_email(email_str),
        )
        # The failure that just tripped lockout — surface as failed login.
        with contextlib.suppress(AccountLockedError):
            await lockout.record_failure(
                email_str,
                ip_address,
                reason="admin_login_failed",
                attempts=attempts,
            )
        return False

    async def logout(self, request: Request) -> bool:
        """Handle logout - end the session on the server and clear the cookie."""
        email = request.session.get("admin_email", "unknown")
        if session_id := request.session.get(_SESSION_ID):
            try:
                await get_state_store().delete(_session_key(session_id))
            except Exception:
                logger.exception("admin_session_store_unavailable")
        request.session.clear()
        logger.info("admin_logout", email=mask_email(email))
        return True

    async def authenticate(self, request: Request) -> RedirectResponse | bool:
        """
        Check if user is authenticated.

        A database admin is checked against the database on every request, so
        deactivating them, removing the admin role or changing their password ends
        their session. While the state store is down nobody gets in, but the cookie
        is kept: the session goes on once the store is back.

        Returns:
            True if authenticated, RedirectResponse to login page otherwise
        """
        if request.session.get("admin_authenticated"):
            email = str(request.session.get("admin_email", ""))
            session_id = request.session.get(_SESSION_ID)
            try:
                record = (
                    await get_state_store().get_strict(_session_key(session_id))
                    if session_id
                    else None
                )
            except Exception:
                logger.exception("admin_session_store_unavailable")
                return RedirectResponse(request.url_for("admin:login"), status_code=302)
            if isinstance(record, str):
                proof = await self._session_proof(email, self.get_admin_role(request))
                if proof is not None and hmac.compare_digest(record, proof):
                    return True
            logger.warning("admin_session_revoked", email=mask_email(email))
            request.session.clear()
        return RedirectResponse(request.url_for("admin:login"), status_code=302)

    async def _start_session(self, request: Request, email: str, role: AdminRole) -> bool:
        """Record the session on the server and put it into the cookie; False if it can't."""
        proof = await self._session_proof(email, role)
        if proof is None:
            return False
        session_id = secrets.token_urlsafe(32)
        try:
            await get_state_store().set(
                _session_key(session_id), proof, ttl_seconds=self._session_max_age_seconds
            )
        except Exception:
            logger.exception("admin_session_store_unavailable")
            return False
        request.session["admin_authenticated"] = True
        request.session["admin_email"] = email
        request.session["admin_role"] = role.value
        request.session[_SESSION_ID] = session_id
        return True

    async def _session_proof(self, email: str, role: AdminRole | None) -> str | None:
        """
        What the session's record must hold: a keyed hash of who signed in and their password.

        Returns None when this admin has no access (any more).
        """
        if role == AdminRole.SUPERADMIN:
            if not self._admin_email or not self._admin_password:
                return None
            email = self._admin_email
            credential: str | None = self._admin_password.get_secret_value()
        elif role == AdminRole.ADMIN:
            credential = await self._current_db_admin_hash(email)
        else:
            return None
        if not credential:
            return None
        message = f"{role.value}\n{email.lower()}\n{credential}"
        return hmac.new(self._proof_key, message.encode(), hashlib.sha256).hexdigest()

    async def _authenticate_superadmin(self, email: str, password: str) -> bool:
        """
        Authenticate against superadmin credentials from environment.

        Uses constant-time comparison to prevent timing attacks.
        """
        if not self._admin_email or not self._admin_password:
            return False

        # Use constant-time comparison for security
        # Encode to bytes to handle non-ASCII characters
        email_match = secrets.compare_digest(
            email.lower().encode("utf-8"), self._admin_email.lower().encode("utf-8")
        )
        password_match = secrets.compare_digest(
            password.encode("utf-8"),
            self._admin_password.get_secret_value().encode("utf-8"),
        )

        return email_match and password_match

    async def _current_db_admin_hash(self, email: str) -> str | None:
        """Password hash of an active database user with the admin role, else None."""
        if not self._session_factory:
            return None
        async with self._session_factory() as session:
            user = await self._find_db_admin(session, email)
            return user.password_hash if user else None

    @staticmethod
    async def _find_db_admin(session: AsyncSession, email: str) -> UserModel | None:
        """Active user with the admin role, by email in any casing."""
        # Import here to avoid circular imports
        from sqlalchemy import func, select

        from identity_plan_kit.auth.models.user import UserModel
        from identity_plan_kit.rbac.models.role import RoleModel

        stmt = (
            select(UserModel)
            .join(RoleModel, UserModel.role_id == RoleModel.id)
            .where(
                func.lower(UserModel.email) == email.lower(),
                RoleModel.code == "admin",
                UserModel.is_active.is_(True),
            )
        )
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def _authenticate_db_admin(self, email: str, password: str) -> bool:
        """
        Authenticate against database admin users.

        Looks up users with 'admin' role and verifies password hash. Runs a
        bcrypt verify on the not-found and OAuth-only paths so the timing
        profile of "no such admin" matches "wrong password" and an attacker
        cannot enumerate admin emails by measuring response latency.

        Note: This requires users to have a password_hash field and
        the 'admin' role assigned. For OAuth-only setups, superadmin
        is the only way to access the admin panel.
        """
        if not self._session_factory:
            return False

        try:
            # Import here to avoid circular imports
            from identity_plan_kit.auth.services.auth_service import _timing_padding_hash
            from identity_plan_kit.shared.security import verify_password

            # bcrypt takes ~0.2s: in a thread, or every other request waits for it.
            stored_hash = await self._current_db_admin_hash(email)
            if not stored_hash:
                # Pad with bcrypt against a dummy hash to keep timing constant:
                # otherwise emails without an admin password answer in ~1ms.
                padding = await asyncio.to_thread(_timing_padding_hash)
                await asyncio.to_thread(verify_password, password, padding)
                return False
            return await asyncio.to_thread(verify_password, password, stored_hash)

        except Exception as e:
            logger.exception(
                "admin_auth_error",
                error=str(e),
                email=mask_email(email),
            )
            return False

    def get_admin_role(self, request: Request) -> AdminRole | None:
        """
        Get the admin role from the current session.

        Returns:
            AdminRole if authenticated, None otherwise
        """
        if not request.session.get("admin_authenticated"):
            return None

        role_value = request.session.get("admin_role")
        if role_value:
            try:
                return AdminRole(role_value)
            except ValueError:
                return None
        return None

    def is_superadmin(self, request: Request) -> bool:
        """Check if current user is superadmin."""
        return self.get_admin_role(request) == AdminRole.SUPERADMIN

    def is_admin(self, request: Request) -> bool:
        """Check if current user is admin (view-only)."""
        return self.get_admin_role(request) == AdminRole.ADMIN

    def can_create(self, request: Request) -> bool:
        """Check if current user can create records."""
        return self.is_superadmin(request)

    def can_edit(self, request: Request) -> bool:
        """Check if current user can edit records."""
        return self.is_superadmin(request)

    def can_delete(self, request: Request) -> bool:
        """Check if current user can delete records."""
        return self.is_superadmin(request)
