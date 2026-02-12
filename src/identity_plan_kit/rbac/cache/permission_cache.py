"""Permission cache for fast permission checks."""

import asyncio
import json
import random
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any
from uuid import UUID

from identity_plan_kit.shared.constants import (
    REDIS_CIRCUIT_FAILURE_THRESHOLD,
    REDIS_CIRCUIT_HALF_OPEN_MAX_CALLS,
    REDIS_CIRCUIT_RECOVERY_TIMEOUT,
    REDIS_RETRY_ATTEMPTS,
    REDIS_RETRY_BASE_DELAY,
    REDIS_SOCKET_CONNECT_TIMEOUT,
    REDIS_SOCKET_TIMEOUT,
)
from identity_plan_kit.shared.logging import get_logger

logger = get_logger(__name__)


class CacheCircuitState(Enum):
    """Circuit breaker states for cache."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

# Optional Redis support
try:
    import redis.asyncio as redis

    REDIS_AVAILABLE = True
except ImportError:
    redis = None  # type: ignore[assignment]
    REDIS_AVAILABLE = False


class AbstractPermissionCache(ABC):
    """Abstract base class for permission caching."""

    @abstractmethod
    async def get(self, user_id: UUID) -> set[str] | None:
        """Get cached permissions for user."""
        pass

    @abstractmethod
    async def set(self, user_id: UUID, permissions: set[str]) -> None:
        """Cache permissions for user."""
        pass

    @abstractmethod
    async def invalidate(self, user_id: UUID) -> None:
        """Invalidate cached permissions for user."""
        pass

    @abstractmethod
    async def invalidate_all(self) -> None:
        """Invalidate all cached permissions."""
        pass


@dataclass
class CacheEntry:
    """Cache entry with expiration."""

    permissions: set[str]
    expires_at: datetime

    @property
    def is_expired(self) -> bool:
        """Check if entry has expired."""
        return datetime.now(UTC) > self.expires_at


class InMemoryPermissionCache(AbstractPermissionCache):
    """
    In-memory permission cache.

    Caches user permissions with configurable TTL to reduce database queries.
    Thread-safe using asyncio locks.
    Uses LRU (Least Recently Used) eviction when cache reaches MAX_ENTRIES.

    Warning:
        For multi-instance deployments, use RedisPermissionCache instead.
        In-memory cache invalidation only affects the local instance.
    """

    MAX_ENTRIES = 10000  # Maximum number of cached user permissions

    def __init__(self, ttl_seconds: int = 60) -> None:
        """
        Initialize permission cache.

        Args:
            ttl_seconds: Cache TTL in seconds (0 to disable caching)
        """
        self._ttl = timedelta(seconds=ttl_seconds)
        self._cache: OrderedDict[UUID, CacheEntry] = OrderedDict()
        self._lock = asyncio.Lock()
        self._enabled = ttl_seconds > 0

    async def get(self, user_id: UUID) -> set[str] | None:
        """
        Get cached permissions for user.

        Args:
            user_id: User UUID

        Returns:
            Set of permission codes or None if not cached/expired
        """
        if not self._enabled:
            return None

        async with self._lock:
            entry = self._cache.get(user_id)

            if entry is None:
                return None

            if entry.is_expired:
                del self._cache[user_id]
                return None

            # Move to end (most recently used) for LRU
            self._cache.move_to_end(user_id)
            return entry.permissions

    async def set(self, user_id: UUID, permissions: set[str]) -> None:
        """
        Cache permissions for user.

        Args:
            user_id: User UUID
            permissions: Set of permission codes
        """
        if not self._enabled:
            return

        async with self._lock:
            # Evict oldest entry if cache is full
            if len(self._cache) >= self.MAX_ENTRIES and user_id not in self._cache:
                # Remove the first (oldest) item
                evicted_key = next(iter(self._cache))
                del self._cache[evicted_key]
                logger.debug(
                    "permission_cache_eviction",
                    evicted_user=str(evicted_key),
                    cache_size=len(self._cache),
                )

            self._cache[user_id] = CacheEntry(
                permissions=permissions.copy(),
                expires_at=datetime.now(UTC) + self._ttl,
            )
            # Move to end (most recently used)
            self._cache.move_to_end(user_id)

    async def invalidate(self, user_id: UUID) -> None:
        """
        Invalidate cached permissions for user.

        Args:
            user_id: User UUID
        """
        async with self._lock:
            self._cache.pop(user_id, None)

    async def invalidate_all(self) -> None:
        """Invalidate all cached permissions."""
        async with self._lock:
            self._cache.clear()
            logger.info("permission_cache_cleared")

    async def cleanup_expired(self) -> int:
        """
        Remove expired entries from cache.

        Returns:
            Number of entries removed
        """
        async with self._lock:
            now = datetime.now(UTC)
            expired = [uid for uid, entry in self._cache.items() if entry.expires_at < now]
            for uid in expired:
                del self._cache[uid]

            if expired:
                logger.debug("cache_cleanup", removed=len(expired))

            return len(expired)

    @property
    def size(self) -> int:
        """Get current cache size."""
        return len(self._cache)


class RedisPermissionCache(AbstractPermissionCache):
    """
    Redis-backed permission cache for distributed deployments.

    Use this when running multiple application instances behind a load balancer.
    Ensures cache invalidation propagates to all instances.

    Features:
    - Circuit breaker: Fails fast when Redis is unavailable
    - Retry with exponential backoff: Handles transient failures
    - Configurable timeouts: Prevents hanging connections

    Requires: pip install redis
    """

    # Circuit breaker configuration (from constants)
    CIRCUIT_FAILURE_THRESHOLD = REDIS_CIRCUIT_FAILURE_THRESHOLD
    CIRCUIT_RECOVERY_TIMEOUT = REDIS_CIRCUIT_RECOVERY_TIMEOUT
    CIRCUIT_HALF_OPEN_MAX_CALLS = REDIS_CIRCUIT_HALF_OPEN_MAX_CALLS

    def __init__(
        self,
        redis_url: str = "redis://localhost:6379/0",
        ttl_seconds: int = 60,
        key_prefix: str = "ipk:perms:",
        socket_timeout: float = REDIS_SOCKET_TIMEOUT,
        socket_connect_timeout: float = REDIS_SOCKET_CONNECT_TIMEOUT,
    ) -> None:
        """
        Initialize Redis permission cache.

        Args:
            redis_url: Redis connection URL
            ttl_seconds: Cache TTL in seconds (0 to disable)
            key_prefix: Prefix for cache keys
            socket_timeout: Timeout for socket operations (default: 5s)
            socket_connect_timeout: Timeout for connection (default: 5s)
        """
        if not REDIS_AVAILABLE:
            raise ImportError(
                "Redis support requires the 'redis' package. Install it with: pip install redis"
            )

        self._redis_url = redis_url
        self._ttl_seconds = ttl_seconds
        self._key_prefix = key_prefix
        self._socket_timeout = socket_timeout
        self._socket_connect_timeout = socket_connect_timeout
        self._enabled = ttl_seconds > 0
        self._client: redis.Redis[bytes] | None = None

        # Circuit breaker state
        self._circuit_state = CacheCircuitState.CLOSED
        self._circuit_failures = 0
        self._circuit_successes = 0
        self._circuit_opened_at: datetime | None = None
        self._circuit_half_open_calls = 0
        self._circuit_lock = asyncio.Lock()

    def _make_key(self, user_id: UUID) -> str:
        """Create cache key for user."""
        return f"{self._key_prefix}{user_id}"

    async def _check_circuit(self) -> bool:
        """Check if circuit allows request."""
        async with self._circuit_lock:
            if self._circuit_state == CacheCircuitState.CLOSED:
                return True

            if self._circuit_state == CacheCircuitState.OPEN:
                if self._circuit_opened_at is not None:
                    elapsed = (datetime.now(UTC) - self._circuit_opened_at).total_seconds()
                    if elapsed >= self.CIRCUIT_RECOVERY_TIMEOUT:
                        self._circuit_state = CacheCircuitState.HALF_OPEN
                        self._circuit_half_open_calls = 0
                        self._circuit_successes = 0
                        logger.info("permission_cache_circuit_half_open")
                        return True
                return False

            if self._circuit_state == CacheCircuitState.HALF_OPEN:
                if self._circuit_half_open_calls < self.CIRCUIT_HALF_OPEN_MAX_CALLS:
                    self._circuit_half_open_calls += 1
                    return True
                return False

            return False

    async def _record_success(self) -> None:
        """Record successful operation."""
        async with self._circuit_lock:
            self._circuit_successes += 1
            if self._circuit_state == CacheCircuitState.HALF_OPEN:
                if self._circuit_successes >= 2:
                    self._circuit_state = CacheCircuitState.CLOSED
                    self._circuit_failures = 0
                    logger.info("permission_cache_circuit_closed")

    async def _record_failure(self) -> None:
        """Record failed operation."""
        async with self._circuit_lock:
            self._circuit_failures += 1
            if self._circuit_state == CacheCircuitState.CLOSED:
                if self._circuit_failures >= self.CIRCUIT_FAILURE_THRESHOLD:
                    self._circuit_state = CacheCircuitState.OPEN
                    self._circuit_opened_at = datetime.now(UTC)
                    logger.warning(
                        "permission_cache_circuit_open", failures=self._circuit_failures
                    )
            elif self._circuit_state == CacheCircuitState.HALF_OPEN:
                self._circuit_state = CacheCircuitState.OPEN
                self._circuit_opened_at = datetime.now(UTC)
                logger.warning("permission_cache_circuit_reopened")

    async def _execute_with_retry(
        self,
        operation: str,
        func: Callable[..., Awaitable[Any]],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """
        Execute Redis operation with circuit breaker and retry logic.

        Args:
            operation: Operation name for logging
            func: Async function to execute
            *args: Positional arguments for func
            **kwargs: Keyword arguments for func

        Returns:
            Result from func, or None on failure

        Raises:
            Exception: Re-raises non-retryable exceptions
        """
        # Check circuit breaker
        if not await self._check_circuit():
            logger.warning(f"permission_cache_{operation}_circuit_open")
            return None

        last_error: Exception | None = None

        for attempt in range(REDIS_RETRY_ATTEMPTS):
            try:
                result = await func(*args, **kwargs)
                await self._record_success()
                return result
            except (
                redis.ConnectionError,
                redis.TimeoutError,
                redis.ResponseError,
                asyncio.TimeoutError,
            ) as e:
                last_error = e
                await self._record_failure()

                if attempt < REDIS_RETRY_ATTEMPTS - 1:
                    delay = REDIS_RETRY_BASE_DELAY * (2**attempt)
                    jitter = random.uniform(0, 0.1 * delay)
                    await asyncio.sleep(delay + jitter)
                    logger.warning(
                        f"permission_cache_{operation}_retry",
                        attempt=attempt + 1,
                        error=str(e),
                    )
            except Exception as e:
                await self._record_failure()
                logger.error(f"permission_cache_{operation}_error", error=str(e))
                raise

        logger.error(
            f"permission_cache_{operation}_failed",
            attempts=REDIS_RETRY_ATTEMPTS,
            error=str(last_error),
        )
        return None

    async def connect(
        self,
        max_retries: int = 3,
        base_delay: float = 0.5,
    ) -> None:
        """
        Connect to Redis with exponential backoff retry.

        Args:
            max_retries: Maximum number of connection attempts
            base_delay: Base delay in seconds (doubles each retry)
        """
        self._client = redis.from_url(
            self._redis_url,
            encoding="utf-8",
            decode_responses=False,
            socket_timeout=self._socket_timeout,
            socket_connect_timeout=self._socket_connect_timeout,
        )

        last_error: Exception | None = None
        for attempt in range(max_retries):
            try:
                await self._client.ping()
                logger.info(
                    "redis_permission_cache_connected",
                    url=self._redis_url.split("@")[-1],
                )
                return
            except Exception as e:
                last_error = e
                if attempt < max_retries - 1:
                    delay = base_delay * (2**attempt)
                    logger.warning(
                        "redis_connection_retry",
                        attempt=attempt + 1,
                        max_retries=max_retries,
                        delay=delay,
                        error=str(e),
                    )
                    await asyncio.sleep(delay)

        await self._client.aclose()
        self._client = None
        raise ConnectionError(
            f"Failed to connect to Redis after {max_retries} attempts: {last_error}"
        )

    async def disconnect(self) -> None:
        """Disconnect from Redis."""
        if self._client:
            await self._client.aclose()
            self._client = None

    async def get(self, user_id: UUID) -> set[str] | None:
        """Get cached permissions for user."""
        if not self._enabled or not self._client:
            return None

        async def _get_from_redis() -> bytes | None:
            key = self._make_key(user_id)
            return await self._client.get(key)  # type: ignore[union-attr]

        value = await self._execute_with_retry("get", _get_from_redis)
        if value is None:
            return None

        try:
            return set(json.loads(value))
        except (json.JSONDecodeError, TypeError) as e:
            logger.warning(
                "cache_json_decode_error",
                user_id=str(user_id),
                error=str(e),
            )
            await self.invalidate(user_id)
            return None

    async def set(self, user_id: UUID, permissions: set[str]) -> None:
        """Cache permissions for user."""
        if not self._enabled or not self._client:
            return

        key = self._make_key(user_id)
        try:
            value = json.dumps(list(permissions))
        except (TypeError, ValueError) as e:
            logger.warning(
                "cache_json_encode_error",
                user_id=str(user_id),
                error=str(e),
            )
            return

        async def _set_in_redis() -> None:
            await self._client.setex(key, self._ttl_seconds, value)  # type: ignore[union-attr]

        await self._execute_with_retry("set", _set_in_redis)

    async def invalidate(self, user_id: UUID) -> None:
        """Invalidate cached permissions for user."""
        if not self._client:
            return

        async def _invalidate_in_redis() -> None:
            key = self._make_key(user_id)
            await self._client.delete(key)  # type: ignore[union-attr]

        await self._execute_with_retry("invalidate", _invalidate_in_redis)

    async def invalidate_all(self) -> None:
        """
        Invalidate all cached permissions.

        Warning: This scans all keys with the prefix and may be slow on large caches.
        """
        if not self._client:
            return

        async def _invalidate_all_in_redis() -> int:
            pattern = f"{self._key_prefix}*"
            cursor = 0
            deleted = 0

            while True:
                cursor, keys = await self._client.scan(cursor, match=pattern, count=100)  # type: ignore[union-attr]
                if keys:
                    deleted += await self._client.delete(*keys)  # type: ignore[union-attr]
                if cursor == 0:
                    break
            return deleted

        deleted = await self._execute_with_retry("invalidate_all", _invalidate_all_in_redis)
        if deleted is not None:
            logger.info("permission_cache_cleared", deleted=deleted)


class RedisRequiredError(Exception):
    """Raised when Redis is required but not available for permission cache."""

    pass


class PermissionCache(AbstractPermissionCache):
    """
    Permission cache with automatic backend selection.

    Uses Redis if redis_url is provided, otherwise falls back to in-memory.
    This is the recommended class to use for permission caching.

    Example:
        ```python
        # In-memory (single instance)
        cache = PermissionCache(ttl_seconds=60)

        # Redis (multi-instance, fail if unavailable)
        cache = PermissionCache(
            ttl_seconds=60,
            redis_url="redis://localhost:6379/0",
            require_redis=True,
        )
        await cache.connect()  # Required for Redis
        ```
    """

    def __init__(
        self,
        ttl_seconds: int = 60,
        redis_url: str | None = None,
        key_prefix: str = "ipk:perms:",
        require_redis: bool = False,
    ) -> None:
        """
        Initialize permission cache.

        Args:
            ttl_seconds: Cache TTL in seconds (0 to disable)
            redis_url: Redis URL for distributed caching (optional)
            key_prefix: Prefix for Redis keys
            require_redis: If True, fail if Redis is not available. Use this in
                          production multi-instance deployments to prevent silent
                          fallback to in-memory storage.

        Raises:
            RedisRequiredError: If require_redis=True and Redis is not available.
        """
        self._redis_url = redis_url
        self._ttl_seconds = ttl_seconds
        self._key_prefix = key_prefix

        # P2 FIX: Fail-fast if Redis is required but not available
        if require_redis:
            if not redis_url:
                raise RedisRequiredError(
                    "Redis is required (require_redis=True) for permission cache but "
                    "redis_url is not configured. Set IPK_REDIS_URL environment variable "
                    "or disable require_redis for single-instance deployments."
                )
            if not REDIS_AVAILABLE:
                raise RedisRequiredError(
                    "Redis is required (require_redis=True) for permission cache but "
                    "the redis package is not installed. Install with: pip install redis"
                )

        if redis_url and REDIS_AVAILABLE:
            self._backend: AbstractPermissionCache = RedisPermissionCache(
                redis_url=redis_url,
                ttl_seconds=ttl_seconds,
                key_prefix=key_prefix,
            )
            self._is_redis = True
        else:
            if redis_url and not REDIS_AVAILABLE:
                logger.warning(
                    "redis_not_available_for_cache",
                    message="Redis URL provided but redis package not installed. "
                    "Using in-memory cache. Install with: pip install redis",
                )
            self._backend = InMemoryPermissionCache(ttl_seconds=ttl_seconds)
            self._is_redis = False

    async def connect(self) -> None:
        """Connect to Redis (if using Redis backend)."""
        if self._is_redis and isinstance(self._backend, RedisPermissionCache):
            await self._backend.connect()

    async def disconnect(self) -> None:
        """Disconnect from Redis (if using Redis backend)."""
        if self._is_redis and isinstance(self._backend, RedisPermissionCache):
            await self._backend.disconnect()

    async def get(self, user_id: UUID) -> set[str] | None:
        """Get cached permissions for user."""
        return await self._backend.get(user_id)

    async def set(self, user_id: UUID, permissions: set[str]) -> None:
        """Cache permissions for user."""
        await self._backend.set(user_id, permissions)

    async def invalidate(self, user_id: UUID) -> None:
        """Invalidate cached permissions for user."""
        await self._backend.invalidate(user_id)

    async def invalidate_all(self) -> None:
        """Invalidate all cached permissions."""
        await self._backend.invalidate_all()

    @property
    def size(self) -> int:
        """Get current cache size (in-memory only)."""
        if isinstance(self._backend, InMemoryPermissionCache):
            return self._backend.size
        return -1  # Unknown for Redis
