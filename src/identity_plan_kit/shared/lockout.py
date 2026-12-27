"""Account lockout mechanism for brute-force protection.

Tracks failed authentication attempts and temporarily locks accounts
after too many failures to prevent brute-force attacks.
"""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from identity_plan_kit.shared.audit import (
    audit_account_locked,
    audit_failed_login_attempt,
    mask_email,
)
from identity_plan_kit.shared.exceptions import BaseError
from identity_plan_kit.shared.logging import get_logger

if TYPE_CHECKING:
    from identity_plan_kit.shared.state_store import JsonValue, StateStore

logger = get_logger(__name__)


def _parse_lockout_entry(lockout_data: "JsonValue") -> tuple[datetime, int] | None:
    """
    Parse a lockout entry read from the state store.

    The entry comes back as untyped JSON; a malformed shape (not a dict, or
    an unparseable ``unlock_at``) is treated as "no lockout" — the same
    degradation as an expired/missing entry.

    Returns:
        (unlock_at, attempts) or None if the entry is malformed.
    """
    if not isinstance(lockout_data, dict):
        return None
    raw_unlock_at = lockout_data.get("unlock_at")
    if not isinstance(raw_unlock_at, str):
        return None
    try:
        unlock_at = datetime.fromisoformat(raw_unlock_at)
    except ValueError:
        return None
    attempts = lockout_data.get("attempts", 0)
    return unlock_at, attempts if isinstance(attempts, int) else 0


# Maximum length of attacker-influenced reason strings stored/logged.
_MAX_REASON_LENGTH = 64


def _sanitize_reason(reason: str) -> str:
    """Strip CRLF and cap length on the lockout reason field."""
    cleaned = reason.replace("\r", " ").replace("\n", " ").strip()
    if len(cleaned) > _MAX_REASON_LENGTH:
        cleaned = cleaned[:_MAX_REASON_LENGTH]
    return cleaned or "unknown"


class AccountLockedError(BaseError):
    """Raised when an account is locked due to too many failed attempts."""

    code = "ACCOUNT_LOCKED"
    message = "Account temporarily locked due to too many failed attempts"
    status_code = 423

    def __init__(
        self,
        identifier: str,
        unlock_at: datetime,
        failed_attempts: int,
    ) -> None:
        self.identifier = identifier
        self.unlock_at = unlock_at
        self.failed_attempts = failed_attempts
        self.retry_after_seconds = max(0, int((unlock_at - datetime.now(UTC)).total_seconds()))
        super().__init__(
            message=(
                f"Account locked until {unlock_at.isoformat()}. "
                f"Retry after {self.retry_after_seconds} seconds."
            ),
            details={
                "unlock_at": unlock_at.isoformat(),
                "retry_after_seconds": self.retry_after_seconds,
                "failed_attempts": failed_attempts,
            },
        )


@dataclass
class LockoutConfig:
    """Configuration for account lockout behavior."""

    # Number of failed attempts before lockout
    max_attempts: int = 5

    # Duration of lockout in seconds (default 15 minutes)
    lockout_duration_seconds: int = 900

    # Time window in seconds for counting attempts (default 15 minutes).
    # The window starts at the FIRST failed attempt: the counter expires
    # attempt_window_seconds after the first failure, regardless of later
    # failures (lockout triggers on max_attempts failures within a window
    # of the first failure).
    attempt_window_seconds: int = 900

    # Whether to track by IP in addition to identifier
    track_by_ip: bool = True

    # Key prefix for state store
    key_prefix: str = "lockout:"

    # Raise when the state store can't say whether the account is locked,
    # instead of treating it as not locked
    fail_closed: bool = False


class LockoutManager:
    """
    Manages account lockout state.

    Tracks failed login attempts and enforces temporary lockouts
    after too many failures. Uses the state store for persistence,
    supporting both single-instance and distributed deployments.

    Example:
        ```python
        lockout = LockoutManager(state_store, config)

        # Check if locked before authentication
        await lockout.check_lockout(email, ip_address)

        # Record failure if auth fails
        await lockout.record_failure(email, ip_address, "invalid_code")

        # Clear on success
        await lockout.clear_failures(email, ip_address)
        ```
    """

    def __init__(
        self,
        state_store: "StateStore",
        config: LockoutConfig | None = None,
    ) -> None:
        """
        Initialize lockout manager.

        Args:
            state_store: State store for persistence
            config: Lockout configuration (uses defaults if None)
        """
        self._store = state_store
        self._config = config or LockoutConfig()

    def _hash_identifier(self, identifier: str) -> str:
        """Hash identifier to prevent email enumeration via key inspection."""
        # SECURITY FIX: Hash identifier to prevent targeted attacks on lockout entries
        return hashlib.sha256(identifier.lower().encode()).hexdigest()[:32]

    def _hash_ip(self, ip_address: str | None) -> str | None:
        """Hash IP address for logging to avoid PII exposure."""
        if ip_address is None:
            return None
        return hashlib.sha256(ip_address.encode()).hexdigest()[:16]

    def _make_key(self, identifier: str, ip_address: str | None = None) -> str:
        """Create state store key for tracking."""
        hashed_id = self._hash_identifier(identifier)
        base_key = f"{self._config.key_prefix}{hashed_id}"
        if ip_address and self._config.track_by_ip:
            # Hash the IP so attacker-supplied header values cannot mint unbounded
            # unique counter keys or bypass per-IP tracking.
            hashed_ip = self._hash_ip(ip_address)
            return f"{base_key}:{hashed_ip}"
        return base_key

    def _make_lockout_key(self, identifier: str) -> str:
        """Create state store key for lockout status."""
        hashed_id = self._hash_identifier(identifier)
        return f"{self._config.key_prefix}locked:{hashed_id}"

    async def check_lockout(
        self,
        identifier: str,
        ip_address: str | None = None,
    ) -> None:
        """
        Check if identifier is locked out.

        Args:
            identifier: Email or user identifier
            ip_address: Client IP address

        Raises:
            AccountLockedError: If account is currently locked
            CircuitBreakerError: If ``fail_closed`` is set and the store is unavailable
        """
        # Check lockout status
        lockout_key = self._make_lockout_key(identifier)
        if self._config.fail_closed:
            lockout_data = await self._store.get_strict(lockout_key)
        else:
            lockout_data = await self._store.get(lockout_key)

        entry = _parse_lockout_entry(lockout_data) if lockout_data is not None else None
        if entry is not None:
            unlock_at, attempts = entry
            if datetime.now(UTC) < unlock_at:
                # Log hashed identifiers to avoid PII exposure in logs
                logger.warning(
                    "lockout_check_blocked",
                    identifier_hash=self._hash_identifier(identifier),
                    ip_hash=self._hash_ip(ip_address),
                    unlock_at=unlock_at.isoformat(),
                )
                raise AccountLockedError(
                    identifier=identifier,
                    unlock_at=unlock_at,
                    failed_attempts=attempts,
                )
            # Lockout expired, will be cleaned up naturally by TTL

    async def _count_attempt(self, identifier: str, ip_address: str | None) -> int:
        """Atomically count one attempt and return the effective attempt count."""
        key = self._make_key(identifier, ip_address)
        ttl_seconds = self._config.attempt_window_seconds

        current_attempts = await self._store.increment(key, ttl_seconds=ttl_seconds)

        # Always also track an email-only counter so an attacker rotating IPs
        # cannot stay below the per-(email, ip) threshold indefinitely. We
        # bump both, then take the higher one as the effective attempt count.
        # Skipped when ip_address is None (key already equals the email-only key).
        if ip_address and self._config.track_by_ip:
            identifier_only_key = self._make_key(identifier)
            id_only_attempts = await self._store.increment(
                identifier_only_key, ttl_seconds=ttl_seconds
            )
            current_attempts = max(current_attempts, id_only_attempts)

        return current_attempts

    async def reserve_attempt(
        self,
        identifier: str,
        ip_address: str | None = None,
    ) -> int:
        """
        Count an attempt before the password is checked.

        ``check_lockout`` followed by ``record_failure`` lets parallel guesses all
        pass the check while none has failed yet. Counting first means at most
        ``max_attempts`` of them get through per window. Afterwards call
        ``clear_failures`` on success, or ``record_failure`` with the returned
        count as ``attempts`` on failure.

        Args:
            identifier: Email or user identifier
            ip_address: Client IP address

        Returns:
            The attempt count, including this one.

        Raises:
            AccountLockedError: If more than ``max_attempts`` were made in the window
        """
        attempts = await self._count_attempt(identifier, ip_address)
        if attempts > self._config.max_attempts:
            raise AccountLockedError(
                identifier=identifier,
                unlock_at=datetime.now(UTC)
                + timedelta(seconds=self._config.lockout_duration_seconds),
                failed_attempts=attempts,
            )
        return attempts

    async def record_failure(
        self,
        identifier: str,
        ip_address: str | None = None,
        reason: str = "unknown",
        user_agent: str | None = None,
        attempts: int | None = None,
    ) -> int:
        """
        Record a failed authentication attempt.

        Counters are bumped via the state store's atomic ``increment``, so
        parallel failed logins across processes/workers cannot lose updates.
        The counter TTL is set only on the first failure, so the lockout
        window is ``attempt_window_seconds`` from the FIRST failed attempt.

        Args:
            identifier: Email or user identifier
            ip_address: Client IP address
            reason: Reason for failure (for audit logging)
            user_agent: Client user agent
            attempts: Count returned by ``reserve_attempt``; the attempt is then
                not counted again

        Returns:
            Current failure count for non-lockout-triggering attempts.
            On the attempt that crosses ``max_attempts``, this method raises
            ``AccountLockedError`` instead of returning, so callers must wrap
            the call in a try/except to recover the count on that boundary.

        Raises:
            AccountLockedError: If this failure triggers a lockout
        """
        safe_reason = _sanitize_reason(reason)

        current_attempts = (
            attempts if attempts is not None else await self._count_attempt(identifier, ip_address)
        )

        # Log the failed attempt
        audit_failed_login_attempt(
            email=identifier,
            ip_address=ip_address,
            user_agent=user_agent,
            reason=safe_reason,
            attempt_count=current_attempts,
        )

        # Log hashed identifiers to avoid PII exposure in logs
        logger.warning(
            "login_attempt_failed",
            identifier_hash=self._hash_identifier(identifier),
            ip_hash=self._hash_ip(ip_address),
            attempt_count=current_attempts,
            max_attempts=self._config.max_attempts,
            reason=safe_reason,
        )

        # Check if we need to trigger lockout
        if current_attempts >= self._config.max_attempts:
            await self._trigger_lockout(identifier, ip_address, current_attempts)

        return current_attempts

    async def _trigger_lockout(
        self,
        identifier: str,
        ip_address: str | None,
        attempts: int,
    ) -> None:
        """Trigger account lockout."""
        unlock_at = datetime.now(UTC) + timedelta(seconds=self._config.lockout_duration_seconds)

        lockout_key = self._make_lockout_key(identifier)
        # Hash IP address for PII compliance
        trigger_ip_hash = hashlib.sha256(ip_address.encode()).hexdigest() if ip_address else None
        lockout_data: dict[str, object] = {
            "unlock_at": unlock_at.isoformat(),
            "locked_at": datetime.now(UTC).isoformat(),
            "attempts": attempts,
            "trigger_ip_hash": trigger_ip_hash,
        }

        # Store lockout with TTL (extra 60s buffer to outlive the unlock instant)
        await self._store.set(
            lockout_key,
            lockout_data,
            ttl_seconds=self._config.lockout_duration_seconds + 60,
        )

        # Mask the email so plaintext PII does not enter the audit log.
        audit_account_locked(
            email=mask_email(identifier),
            ip_address=ip_address,
            failed_attempts=attempts,
            lock_duration_seconds=self._config.lockout_duration_seconds,
        )

        # Log hashed identifiers to avoid PII exposure in logs
        logger.warning(
            "account_locked",
            identifier_hash=self._hash_identifier(identifier),
            ip_hash=self._hash_ip(ip_address),
            unlock_at=unlock_at.isoformat(),
            failed_attempts=attempts,
        )

        raise AccountLockedError(
            identifier=identifier,
            unlock_at=unlock_at,
            failed_attempts=attempts,
        )

    async def clear_failures(
        self,
        identifier: str,
        ip_address: str | None = None,
    ) -> None:
        """
        Clear failure count on successful authentication.

        Args:
            identifier: Email or user identifier
            ip_address: Client IP address
        """
        key = self._make_key(identifier, ip_address)
        await self._store.delete(key)

        # Also clear the email-only counter so a successful login from one IP
        # forgives prior failures recorded under different IPs.
        if ip_address and self._config.track_by_ip:
            await self._store.delete(self._make_key(identifier))

        # Also clear any lockout (successful auth lifts lockout)
        lockout_key = self._make_lockout_key(identifier)
        was_locked = await self._store.delete(lockout_key)

        if was_locked:
            # Log hashed identifiers to avoid PII exposure in logs
            logger.info(
                "lockout_cleared_on_success",
                identifier_hash=self._hash_identifier(identifier),
                ip_hash=self._hash_ip(ip_address),
            )

    async def get_failure_count(
        self,
        identifier: str,
        ip_address: str | None = None,
    ) -> int:
        """
        Get current failure count for an identifier.

        Args:
            identifier: Email or user identifier
            ip_address: Client IP address

        Returns:
            Current failure count (0 if none)
        """
        key = self._make_key(identifier, ip_address)
        failure_data = await self._store.get(key)

        if failure_data is None:
            return 0

        # Counters are stored as plain integers (atomic increment).
        if isinstance(failure_data, int):
            return failure_data
        return 0

    async def get_lockout_status(
        self,
        identifier: str,
    ) -> dict | None:
        """
        Get lockout status for an identifier.

        Args:
            identifier: Email or user identifier

        Returns:
            Lockout data if locked, None otherwise
        """
        lockout_key = self._make_lockout_key(identifier)
        lockout_data = await self._store.get(lockout_key)

        if lockout_data is None:
            return None

        entry = _parse_lockout_entry(lockout_data)
        if entry is None:
            return None  # Malformed entry — treat as not locked

        unlock_at, attempts = entry
        if datetime.now(UTC) >= unlock_at:
            return None  # Expired

        return {
            "locked": True,
            "unlock_at": unlock_at,
            "attempts": attempts,
            "retry_after_seconds": int((unlock_at - datetime.now(UTC)).total_seconds()),
        }
