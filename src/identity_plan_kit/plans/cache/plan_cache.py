"""Plan cache for fast plan lookups with Redis support."""

import asyncio
import random
import time
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, cast

from identity_plan_kit.plans.cache.exceptions import RedisRequiredError
from identity_plan_kit.plans.cache.serializers import dict_to_plan, plan_to_dict
from identity_plan_kit.plans.domain.entities import Plan
from identity_plan_kit.shared import json_codec
from identity_plan_kit.shared.constants import (
    DEFAULT_CACHE_TTL_SECONDS,
    DEFAULT_MAX_CACHE_ENTRIES,
    REDIS_CIRCUIT_FAILURE_THRESHOLD,
    REDIS_CIRCUIT_HALF_OPEN_MAX_CALLS,
    REDIS_CIRCUIT_RECOVERY_TIMEOUT,
    REDIS_CIRCUIT_SUCCESS_THRESHOLD,
    REDIS_RETRY_ATTEMPTS,
    REDIS_RETRY_BASE_DELAY,
    REDIS_SOCKET_CONNECT_TIMEOUT,
    REDIS_SOCKET_TIMEOUT,
)
from identity_plan_kit.shared.logging import get_logger
from identity_plan_kit.shared.missed_invalidations import MissedInvalidations

logger = get_logger(__name__)

# Optional Redis support
# At type-checking time, redis is always importable (it is a dev/extra
# dependency); at runtime we gracefully degrade when it is not installed.
if TYPE_CHECKING:
    import redis.asyncio as redis

    REDIS_AVAILABLE: bool = True
else:
    try:
        import redis.asyncio as redis

        REDIS_AVAILABLE = True
    except ImportError:
        redis = None
        REDIS_AVAILABLE = False


# Keys for Redis
ALL_PLANS_KEY = "_all_plans"


class CacheCircuitState(Enum):
    """Circuit breaker states for cache."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class AbstractPlanCache(ABC):
    """Abstract base class for plan caching."""

    @abstractmethod
    async def get(self, plan_code: str) -> Plan | None:
        """Get cached plan by code."""
        pass

    @abstractmethod
    async def set(
        self,
        plan_code: str,
        plan: Plan,
        fetched_at: float | None = None,
    ) -> bool:
        """Cache plan by code."""
        pass

    @abstractmethod
    async def get_all(self) -> list[Plan] | None:
        """Get cached list of all plans."""
        pass

    @abstractmethod
    async def set_all(
        self,
        plans: list[Plan],
        fetched_at: float | None = None,
    ) -> bool:
        """Cache the complete list of all plans."""
        pass

    @abstractmethod
    async def invalidate(self, plan_code: str) -> None:
        """Invalidate cached plan by code."""
        pass

    @abstractmethod
    async def invalidate_all(self) -> None:
        """Invalidate all cached plans."""
        pass

    def get_fetch_timestamp(self) -> float:
        """Get a timestamp for stale write prevention.

        Defaults to ``time.monotonic()``, which is only comparable within a
        single process (used by the in-memory backend). Redis-backed
        implementations override this with wall-clock ``time.time()`` because
        monotonic clocks have an arbitrary per-host epoch and cannot be
        compared across hosts.
        """
        return time.monotonic()


@dataclass
class PlanCacheEntry:
    """Cache entry with expiration and fetch timestamp for race condition prevention."""

    plan: Plan
    expires_at: datetime
    fetched_at: float = field(default_factory=time.monotonic)

    @property
    def is_expired(self) -> bool:
        """Check if entry has expired."""
        return datetime.now(UTC) > self.expires_at


@dataclass
class AllPlansCacheEntry:
    """Cache entry for the complete list of all plans."""

    plans: list[Plan]
    expires_at: datetime
    fetched_at: float = field(default_factory=time.monotonic)

    @property
    def is_expired(self) -> bool:
        """Check if entry has expired."""
        return datetime.now(UTC) > self.expires_at


class InMemoryPlanCache(AbstractPlanCache):
    """
    In-memory plan cache.

    Caches plan data (by code) to reduce database queries.
    Plans are static reference data that rarely change, so a simple
    in-memory cache with TTL is sufficient.

    For cache invalidation on plan updates, call invalidate() or invalidate_all().

    **Race Condition Prevention:**

    This cache prevents stale writes after invalidation using a timestamp-based
    approach. When invalidate() is called, it records the invalidation time.
    Subsequent set() calls only succeed if their fetch timestamp is newer than
    the last invalidation.

    Warning:
        For multi-instance deployments, use RedisPlanCache instead.
        In-memory cache invalidation only affects the local instance.
    """

    def __init__(
        self,
        ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        max_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
    ) -> None:
        """
        Initialize plan cache.

        Args:
            ttl_seconds: Cache TTL in seconds (default: 5 minutes, 0 to disable)
            max_entries: Maximum number of entries to cache (default: 10000)
        """
        self._ttl = timedelta(seconds=ttl_seconds)
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._cache: OrderedDict[str, PlanCacheEntry] = OrderedDict()
        self._write_lock = asyncio.Lock()
        self._enabled = ttl_seconds > 0
        self._invalidated_at: dict[str, float] = {}
        self._global_invalidated_at: float = 0.0
        # Stamp bumped whenever any single plan is invalidated — a single plan
        # change makes the cached all-plans list stale, so set_all() must
        # reject fetches that predate it.
        self._all_plans_invalidated_at: float = 0.0
        self._all_plans_cache: AllPlansCacheEntry | None = None

    async def get(self, plan_code: str) -> Plan | None:
        """
        Get cached plan by code.

        Args:
            plan_code: Plan code (e.g., "free", "pro")

        Returns:
            Plan entity or None if not cached/expired
        """
        if not self._enabled:
            return None

        entry = self._cache.get(plan_code)

        if entry is None:
            return None

        if entry.is_expired:
            return None

        return entry.plan

    async def set(
        self,
        plan_code: str,
        plan: Plan,
        fetched_at: float | None = None,
    ) -> bool:
        """
        Cache plan by code.

        Args:
            plan_code: Plan code
            plan: Plan entity to cache
            fetched_at: Monotonic timestamp when the plan was fetched from DB.

        Returns:
            True if the entry was cached, False if rejected as stale
        """
        if not self._enabled:
            return False

        # Acquire lock to prevent TOCTOU race with invalidate_all()
        # The stale-write check and cache write must be atomic
        async with self._write_lock:
            if fetched_at is not None:
                if fetched_at < self._global_invalidated_at:
                    logger.debug(
                        "plan_cache_stale_write_rejected",
                        plan_code=plan_code,
                        reason="global_invalidation",
                    )
                    return False

                key_invalidated_at = self._invalidated_at.get(plan_code, 0.0)
                if fetched_at < key_invalidated_at:
                    logger.debug(
                        "plan_cache_stale_write_rejected",
                        plan_code=plan_code,
                        reason="key_invalidation",
                    )
                    return False

            entry = PlanCacheEntry(
                plan=plan,
                expires_at=datetime.now(UTC) + self._ttl,
                fetched_at=fetched_at or time.monotonic(),
            )
            self._cache[plan_code] = entry
            self._cache.move_to_end(plan_code)
            # LRU eviction: drop oldest entries past the cap
            while len(self._cache) > self._max_entries:
                evicted_key, _ = self._cache.popitem(last=False)
                self._invalidated_at.pop(evicted_key, None)
            return True

    async def get_all(self) -> list[Plan] | None:
        """Get cached list of all plans."""
        if not self._enabled:
            return None

        entry = self._all_plans_cache
        if entry is None:
            return None

        if entry.is_expired:
            return None

        logger.debug("all_plans_cache_hit", count=len(entry.plans))
        return entry.plans

    async def set_all(
        self,
        plans: list[Plan],
        fetched_at: float | None = None,
    ) -> bool:
        """Cache the complete list of all plans."""
        if not self._enabled:
            return False

        # Check stale write atomically with lock
        async with self._write_lock:
            if fetched_at is not None:
                if fetched_at < self._global_invalidated_at:
                    logger.debug(
                        "all_plans_cache_stale_write_rejected",
                        reason="global_invalidation",
                    )
                    return False

                if fetched_at < self._all_plans_invalidated_at:
                    logger.debug(
                        "all_plans_cache_stale_write_rejected",
                        reason="plan_invalidation",
                    )
                    return False

            self._all_plans_cache = AllPlansCacheEntry(
                plans=plans,
                expires_at=datetime.now(UTC) + self._ttl,
                fetched_at=fetched_at or time.monotonic(),
            )

        # Cache individual plans (set() acquires its own lock per plan)
        for plan in plans:
            await self.set(plan.code, plan, fetched_at=fetched_at)

        logger.debug("all_plans_cached", count=len(plans))
        return True

    async def invalidate(self, plan_code: str) -> None:
        """Invalidate cached plan by code."""
        async with self._write_lock:
            timestamp = time.monotonic()
            self._invalidated_at[plan_code] = timestamp
            # A single plan change invalidates the all-plans list too
            self._all_plans_invalidated_at = timestamp
            self._cache.pop(plan_code, None)
            self._all_plans_cache = None

            # LRU eviction: remove oldest entry if we exceed max_entries
            if len(self._invalidated_at) > self._max_entries:
                # Python 3.7+ dicts maintain insertion order
                # Remove the first (oldest) entry
                oldest_key = next(iter(self._invalidated_at))
                del self._invalidated_at[oldest_key]
                logger.debug("plan_cache_invalidation_lru_evicted", evicted_key=oldest_key)

            logger.debug("plan_cache_invalidated", plan_code=plan_code)

    async def invalidate_all(self) -> None:
        """Invalidate all cached plans."""
        async with self._write_lock:
            timestamp = time.monotonic()
            self._global_invalidated_at = timestamp
            self._all_plans_invalidated_at = timestamp
            self._cache.clear()
            self._all_plans_cache = None
            self._invalidated_at.clear()
            logger.info("plan_cache_cleared")

    async def cleanup_expired(self) -> int:
        """Remove expired entries from cache and old invalidation timestamps."""
        async with self._write_lock:
            # Clean expired cache entries
            expired_keys = [key for key, entry in self._cache.items() if entry.is_expired]
            for key in expired_keys:
                del self._cache[key]

            # Clean old invalidation timestamps (older than TTL)
            # No point keeping invalidation timestamps for entries that would have expired anyway
            current_time = time.monotonic()
            ttl_threshold = current_time - self._ttl_seconds
            stale_invalidations = [
                key for key, timestamp in self._invalidated_at.items() if timestamp < ttl_threshold
            ]
            for key in stale_invalidations:
                del self._invalidated_at[key]

            total_removed = len(expired_keys) + len(stale_invalidations)
            if total_removed > 0:
                logger.debug(
                    "plan_cache_cleanup",
                    expired_entries=len(expired_keys),
                    stale_invalidations=len(stale_invalidations),
                )

            return len(expired_keys)

    @property
    def size(self) -> int:
        """Get current cache size."""
        return len(self._cache)


class RedisPlanCache(AbstractPlanCache):
    """
    Redis-backed plan cache for distributed deployments.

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
    CIRCUIT_SUCCESS_THRESHOLD = REDIS_CIRCUIT_SUCCESS_THRESHOLD

    # Lua script for atomic set with timestamp check (stale write prevention)
    LUA_SET_WITH_TIMESTAMP_CHECK = """
        local fetched_at = ARGV[3]
        if fetched_at == "nil" then
            redis.call("SETEX", KEYS[1], tonumber(ARGV[2]), ARGV[1])
            return 1
        end
        fetched_at = tonumber(fetched_at)
        local global_inv = redis.call("GET", KEYS[2])
        if global_inv and tonumber(global_inv) > fetched_at then
            return 0
        end
        local key_inv = redis.call("GET", KEYS[3])
        if key_inv and tonumber(key_inv) > fetched_at then
            return 0
        end
        redis.call("SETEX", KEYS[1], tonumber(ARGV[2]), ARGV[1])
        return 1
    """

    def __init__(
        self,
        redis_url: str = "redis://localhost:6379/0",
        ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        key_prefix: str = "plans:plan:",
        socket_timeout: float = REDIS_SOCKET_TIMEOUT,
        socket_connect_timeout: float = REDIS_SOCKET_CONNECT_TIMEOUT,
    ) -> None:
        """
        Initialize Redis plan cache.

        Args:
            redis_url: Redis connection URL
            ttl_seconds: Cache TTL in seconds (0 to disable)
            key_prefix: Prefix for cache keys
            socket_timeout: Timeout for socket operations (default: 5s)
            socket_connect_timeout: Timeout for connection (default: 5s)
        """
        if not REDIS_AVAILABLE:
            raise ImportError(
                "Redis support requires the 'redis' package. Install with: pip install redis"
            )

        self._redis_url = redis_url
        self._ttl_seconds = ttl_seconds
        self._key_prefix = key_prefix
        self._socket_timeout = socket_timeout
        self._socket_connect_timeout = socket_connect_timeout
        self._enabled = ttl_seconds > 0
        # Typed as Any: redis-py's async ResponseT union breaks ty/basedpyright.
        self._client: Any | None = None

        # Circuit breaker state
        self._circuit_state = CacheCircuitState.CLOSED
        self._circuit_failures = 0
        self._circuit_successes = 0
        self._circuit_opened_at: datetime | None = None
        self._circuit_half_open_calls = 0
        self._circuit_lock = asyncio.Lock()

        self._missed = MissedInvalidations(self._invalidate, self._invalidate_all)

    def get_fetch_timestamp(self) -> float:
        """Get a wall-clock timestamp for stale write prevention.

        Uses ``time.time()`` (NTP-synced across hosts) instead of
        ``time.monotonic()``: the timestamps stored by invalidate() /
        invalidate_all() are compared in Redis against fetched_at values that
        may originate from *other* processes/hosts, and monotonic clocks have
        an arbitrary per-host epoch.
        """
        return time.time()

    def _make_key(self, plan_code: str) -> str:
        """Create cache key for plan."""
        return f"{self._key_prefix}{plan_code}"

    def _make_invalidation_key(self, plan_code: str) -> str:
        """Create invalidation timestamp key for plan."""
        return f"{self._key_prefix}_invalidated:{plan_code}"

    def _make_global_invalidation_key(self) -> str:
        """Create global invalidation timestamp key."""
        return f"{self._key_prefix}_global_invalidated"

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
                        logger.info("plan_cache_circuit_half_open")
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
            if self._circuit_state == CacheCircuitState.CLOSED:
                # Reset failure count on success to prevent gradual circuit
                # trips from intermittent failures accumulating over long uptimes.
                self._circuit_failures = 0
            elif (
                self._circuit_state == CacheCircuitState.HALF_OPEN
                and self._circuit_successes >= self.CIRCUIT_SUCCESS_THRESHOLD
            ):
                self._circuit_state = CacheCircuitState.CLOSED
                self._circuit_failures = 0
                logger.info("plan_cache_circuit_closed")

    async def _record_failure(self) -> None:
        """Record failed operation."""
        async with self._circuit_lock:
            self._circuit_failures += 1
            if self._circuit_state == CacheCircuitState.CLOSED:
                if self._circuit_failures >= self.CIRCUIT_FAILURE_THRESHOLD:
                    self._circuit_state = CacheCircuitState.OPEN
                    self._circuit_opened_at = datetime.now(UTC)
                    logger.warning("plan_cache_circuit_open", failures=self._circuit_failures)
            elif self._circuit_state == CacheCircuitState.HALF_OPEN:
                self._circuit_state = CacheCircuitState.OPEN
                self._circuit_opened_at = datetime.now(UTC)
                logger.warning("plan_cache_circuit_reopened")

    async def _execute_with_retry(
        self,
        operation: str,
        func: Callable[..., Awaitable[Any]],
        *args: object,
        **kwargs: object,
    ) -> Any:
        """Execute Redis operation with retry and circuit breaker."""
        if not await self._check_circuit():
            logger.debug("plan_cache_circuit_rejected", operation=operation)
            return None

        try:
            return await self._run_with_retry(operation, func, *args, **kwargs)
        except asyncio.CancelledError:
            # No verdict from a cancelled half-open probe: free its slot, or the
            # circuit stays half-open. No lock, because awaiting it in a
            # cancelled task can be cancelled again.
            if (
                self._circuit_state == CacheCircuitState.HALF_OPEN
                and self._circuit_half_open_calls > 0
            ):
                self._circuit_half_open_calls -= 1
            raise

    async def _run_with_retry(
        self,
        operation: str,
        func: Callable[..., Awaitable[Any]],
        *args: object,
        **kwargs: object,
    ) -> Any:
        """Run the operation with retries and record the outcome on the circuit."""
        last_error: Exception | None = None
        for attempt in range(REDIS_RETRY_ATTEMPTS):
            try:
                result = await func(*args, **kwargs)
            except redis.ResponseError as e:
                # Protocol-level rejection (e.g. OOM at maxmemory/noeviction,
                # WRONGTYPE, READONLY) — not transient, retrying cannot help.
                # Record one failure and degrade gracefully to a cache miss.
                await self._record_failure()
                logger.warning(
                    "plan_cache_response_error",
                    operation=operation,
                    error=str(e),
                )
                return None
            except (redis.ConnectionError, redis.TimeoutError, OSError) as e:
                last_error = e
                if attempt < REDIS_RETRY_ATTEMPTS - 1:
                    # Exponential backoff with jitter to prevent thundering herd
                    base_delay = REDIS_RETRY_BASE_DELAY * (2**attempt)
                    jitter = random.uniform(0, REDIS_RETRY_BASE_DELAY)  # noqa: S311 - non-crypto jitter for retry backoff
                    delay = base_delay + jitter
                    logger.warning(
                        "plan_cache_retry",
                        operation=operation,
                        attempt=attempt + 1,
                        delay=delay,
                    )
                    await asyncio.sleep(delay)
            else:
                await self._record_success()
                return result

        # Record single failure after all retries exhausted
        await self._record_failure()
        logger.warning("plan_cache_operation_failed", operation=operation, error=str(last_error))
        return None

    async def connect(
        self,
        max_retries: int = 3,
        base_delay: float = 0.5,
    ) -> None:
        """Connect to Redis with exponential backoff retry and timeouts."""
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
                await cast("Awaitable[bool]", self._client.ping())
            except (redis.ConnectionError, redis.TimeoutError, OSError) as e:
                last_error = e
                if attempt < max_retries - 1:
                    # Exponential backoff with jitter
                    backoff = base_delay * (2**attempt)
                    jitter = random.uniform(0, base_delay)  # noqa: S311 - non-crypto jitter for retry backoff
                    delay = backoff + jitter
                    logger.warning(
                        "redis_plan_cache_connection_retry",
                        attempt=attempt + 1,
                        max_retries=max_retries,
                        delay=delay,
                        error=str(e),
                    )
                    await asyncio.sleep(delay)
            else:
                logger.info(
                    "redis_plan_cache_connected",
                    url=self._redis_url.split("@")[-1],
                )
                return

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

    async def get(self, plan_code: str) -> Plan | None:
        """Get cached plan by code with retry and circuit breaker."""
        if not self._enabled or not self._client:
            return None
        if not await self._missed.catch_up():
            return None

        key = self._make_key(plan_code)
        value = await self._execute_with_retry("get", self._client.get, key)
        if value is None:
            return None

        try:
            data = json_codec.loads(value)
            return dict_to_plan(data)
        except (ValueError, TypeError, KeyError) as e:
            logger.warning(
                "plan_cache_json_decode_error",
                plan_code=plan_code,
                error=str(e),
            )
            await self.invalidate(plan_code)
            return None

    async def set(
        self,
        plan_code: str,
        plan: Plan,
        fetched_at: float | None = None,
    ) -> bool:
        """Cache plan by code with stale write prevention."""
        if not self._enabled or not self._client:
            return False

        # Prepare keys for Lua script
        key = self._make_key(plan_code)
        global_inv_key = self._make_global_invalidation_key()
        inv_key = self._make_invalidation_key(plan_code)

        # Serialize plan
        try:
            value = json_codec.dumps(plan_to_dict(plan))
        except (TypeError, ValueError) as e:
            logger.warning(
                "plan_cache_json_encode_error",
                plan_code=plan_code,
                error=str(e),
            )
            return False

        # Execute Lua script atomically checking timestamps
        result = await self._execute_with_retry(
            "eval",
            self._client.eval,
            self.LUA_SET_WITH_TIMESTAMP_CHECK,
            3,  # number of keys
            key,
            global_inv_key,
            inv_key,
            value,
            str(self._ttl_seconds),
            str(fetched_at) if fetched_at is not None else "nil",
        )

        if result == 0:
            logger.debug("plan_cache_stale_write_rejected", plan_code=plan_code)
            return False

        return result == 1

    async def get_all(self) -> list[Plan] | None:
        """Get cached list of all plans with retry and circuit breaker."""
        if not self._enabled or not self._client:
            return None
        if not await self._missed.catch_up():
            return None

        key = self._make_key(ALL_PLANS_KEY)
        value = await self._execute_with_retry("get", self._client.get, key)
        if value is None:
            return None

        try:
            data = json_codec.loads(value)
            plans = [dict_to_plan(p) for p in data]
        except (ValueError, TypeError, KeyError) as e:
            logger.warning(
                "all_plans_cache_json_decode_error",
                error=str(e),
            )
            await self._execute_with_retry("delete", self._client.delete, key)
            return None
        else:
            logger.debug("all_plans_cache_hit", count=len(plans))
            return plans

    async def set_all(
        self,
        plans: list[Plan],
        fetched_at: float | None = None,
    ) -> bool:
        """Cache the complete list of all plans with stale write prevention.

        The all-plans list is written through the same Lua timestamp-check
        script as individual plans: invalidate(plan_code) bumps the
        invalidation stamp for ALL_PLANS_KEY (a single plan change makes the
        list stale), so a cold-fill racing an invalidation is rejected.
        """
        if not self._enabled or not self._client:
            return False

        key = self._make_key(ALL_PLANS_KEY)
        global_inv_key = self._make_global_invalidation_key()
        inv_key = self._make_invalidation_key(ALL_PLANS_KEY)

        try:
            value = json_codec.dumps([plan_to_dict(p) for p in plans])
        except (TypeError, ValueError) as e:
            logger.warning(
                "all_plans_cache_json_encode_error",
                error=str(e),
            )
            return False

        result = await self._execute_with_retry(
            "eval",
            self._client.eval,
            self.LUA_SET_WITH_TIMESTAMP_CHECK,
            3,  # number of keys
            key,
            global_inv_key,
            inv_key,
            value,
            str(self._ttl_seconds),
            str(fetched_at) if fetched_at is not None else "nil",
        )
        if result is None:
            return False
        if result == 0:
            logger.debug("all_plans_cache_stale_write_rejected")
            return False

        # Also cache individual plans (each guarded by its own per-key check)
        for plan in plans:
            await self.set(plan.code, plan, fetched_at=fetched_at)

        logger.debug("all_plans_cached", count=len(plans))
        return True

    async def invalidate(self, plan_code: str) -> None:
        """Invalidate cached plan by code with timestamp storage."""
        if self._client:
            await self._missed.invalidate(plan_code)

    async def invalidate_all(self) -> None:
        """Invalidate all cached plans with global timestamp."""
        if self._client:
            await self._missed.invalidate_all()

    async def _invalidate(self, plan_code: str) -> bool:
        if not self._client:
            return False

        # Store invalidation timestamps (2x TTL to outlive in-flight writes).
        # Wall clock (time.time()) because fetched_at may come from another
        # process/host; monotonic clocks are not comparable across hosts.
        # A single plan change also makes the all-plans list stale, so the
        # ALL_PLANS_KEY stamp is bumped too (guards set_all()).
        timestamp = time.time()
        inv_key = self._make_invalidation_key(plan_code)
        all_inv_key = self._make_invalidation_key(ALL_PLANS_KEY)
        key = self._make_key(plan_code)
        all_key = self._make_key(ALL_PLANS_KEY)
        client = self._client

        async def _invalidate_pipe() -> bool:
            # Two stale-write stamps + delete of both cached keys in one
            # round-trip. Pipeline preserves order: stamps land before deletes.
            async with client.pipeline(transaction=False) as pipe:
                pipe.setex(inv_key, self._ttl_seconds * 2, str(timestamp))
                pipe.setex(all_inv_key, self._ttl_seconds * 2, str(timestamp))
                pipe.delete(key, all_key)
                await pipe.execute()
            return True

        done = await self._execute_with_retry("invalidate", _invalidate_pipe)
        if done:
            logger.debug("plan_cache_invalidated", plan_code=plan_code)
        return bool(done)

    async def _invalidate_all(self) -> bool:
        if not self._client:
            return False

        # Store global invalidation timestamp FIRST
        # This ensures in-flight writes are rejected even if SCAN fails mid-way.
        # Wall clock (time.time()) — comparable across processes/hosts.
        timestamp = time.time()
        global_inv_key = self._make_global_invalidation_key()
        stamped = await self._execute_with_retry(
            "setex",
            self._client.setex,
            global_inv_key,
            self._ttl_seconds * 2,
            str(timestamp),
        )

        # Then delete all plan keys (excluding invalidation timestamps)
        pattern = f"{self._key_prefix}*"
        cursor = 0
        deleted = 0
        completed = stamped is not None

        while True:
            result = await self._execute_with_retry(
                "scan", self._client.scan, cursor, match=pattern, count=100
            )
            if result is None:
                completed = False
                break
            cursor, keys = result
            if keys:
                # Filter out invalidation timestamp keys (we want to keep those)
                plan_keys = [
                    k
                    for k in keys
                    if not k.decode("utf-8").endswith("_global_invalidated")
                    and b"_invalidated:" not in k
                ]
                if plan_keys:
                    del_result = await self._execute_with_retry(
                        "delete", self._client.delete, *plan_keys
                    )
                    if del_result is None:
                        completed = False
                    else:
                        deleted += del_result
            if cursor == 0:
                break

        logger.info("plan_cache_cleared", deleted=deleted)
        return completed


class PlanCache(AbstractPlanCache):
    """
    Plan cache with automatic backend selection.

    Uses Redis if redis_url is provided, otherwise falls back to in-memory.
    This is the recommended class to use for plan caching.

    Example:
        ```python
        # In-memory (single instance)
        cache = PlanCache(ttl_seconds=300)

        # Redis (multi-instance, fail if unavailable)
        cache = PlanCache(
            ttl_seconds=300,
            redis_url="redis://localhost:6379/0",
            require_redis=True,
        )
        await cache.connect()  # Required for Redis
        ```
    """

    def __init__(
        self,
        ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        redis_url: str | None = None,
        key_prefix: str = "plans:plan:",
        require_redis: bool = False,
    ) -> None:
        """
        Initialize plan cache.

        Args:
            ttl_seconds: Cache TTL in seconds (0 to disable)
            redis_url: Redis URL for distributed caching (optional)
            key_prefix: Prefix for Redis keys
            require_redis: If True, fail if Redis is not available.

        Raises:
            RedisRequiredError: If require_redis=True and Redis is not available.
        """
        self._redis_url = redis_url
        self._require_redis = require_redis
        self._ttl_seconds = ttl_seconds
        self._ttl_seconds = ttl_seconds
        self._key_prefix = key_prefix

        if require_redis:
            if not redis_url:
                raise RedisRequiredError(
                    "Redis is required (require_redis=True) for plan cache but "
                    "redis_url is not configured."
                )
            if not REDIS_AVAILABLE:
                raise RedisRequiredError(
                    "Redis is required (require_redis=True) for plan cache but "
                    "the redis package is not installed. Install with: pip install redis"
                )

        if redis_url and REDIS_AVAILABLE:
            self._backend: AbstractPlanCache = RedisPlanCache(
                redis_url=redis_url,
                ttl_seconds=ttl_seconds,
                key_prefix=key_prefix,
            )
            self._is_redis = True
        else:
            if redis_url and not REDIS_AVAILABLE:
                logger.warning(
                    "redis_not_available_for_plan_cache",
                    message="Redis URL provided but redis package not installed. "
                    "Using in-memory cache.",
                )
            self._backend = InMemoryPlanCache(ttl_seconds=ttl_seconds)
            self._is_redis = False

    async def connect(self) -> None:
        """Connect to Redis, or use memory if it is down and ``require_redis`` is False."""
        if self._is_redis and isinstance(self._backend, RedisPlanCache):
            try:
                await self._backend.connect()
            except ConnectionError:
                if self._require_redis:
                    raise
                logger.exception("redis_unavailable_using_memory", component="plan_cache")
                self._backend = InMemoryPlanCache(ttl_seconds=self._ttl_seconds)
                self._is_redis = False

    async def disconnect(self) -> None:
        """Disconnect from Redis (if using Redis backend)."""
        if self._is_redis and isinstance(self._backend, RedisPlanCache):
            await self._backend.disconnect()

    def get_fetch_timestamp(self) -> float:
        """Get a timestamp for stale write prevention.

        Delegates to the backend so the clock source always matches the
        backend (wall clock for Redis, monotonic for in-memory).
        """
        return self._backend.get_fetch_timestamp()

    async def get(self, plan_code: str) -> Plan | None:
        """Get cached plan by code."""
        return await self._backend.get(plan_code)

    async def set(
        self,
        plan_code: str,
        plan: Plan,
        fetched_at: float | None = None,
    ) -> bool:
        """Cache plan by code."""
        return await self._backend.set(plan_code, plan, fetched_at=fetched_at)

    async def get_all(self) -> list[Plan] | None:
        """Get cached list of all plans."""
        return await self._backend.get_all()

    async def set_all(
        self,
        plans: list[Plan],
        fetched_at: float | None = None,
    ) -> bool:
        """Cache the complete list of all plans."""
        return await self._backend.set_all(plans, fetched_at=fetched_at)

    async def invalidate(self, plan_code: str) -> None:
        """Invalidate cached plan by code."""
        await self._backend.invalidate(plan_code)

    async def invalidate_all(self) -> None:
        """Invalidate all cached plans."""
        await self._backend.invalidate_all()

    async def cleanup_expired(self) -> int:
        """Remove expired entries from cache (in-memory only)."""
        if isinstance(self._backend, InMemoryPlanCache):
            return await self._backend.cleanup_expired()
        return 0

    @property
    def size(self) -> int:
        """Get current cache size (in-memory only)."""
        if isinstance(self._backend, InMemoryPlanCache):
            return self._backend.size
        return -1

    @property
    def is_redis(self) -> bool:
        """Check if using Redis backend."""
        return self._is_redis
