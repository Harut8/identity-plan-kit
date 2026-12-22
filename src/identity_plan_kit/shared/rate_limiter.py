"""Rate limiting using slowapi with configurable backends."""

import asyncio
import functools
import threading
import time
from collections.abc import Callable
from typing import Any

from fastapi import Request
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded

from identity_plan_kit.shared.constants import (
    RATE_LIMITER_REDIS_TIMEOUT,
    RATE_LIMITER_RETRY_SECONDS,
)
from identity_plan_kit.shared.exceptions import BaseError
from identity_plan_kit.shared.http_utils import get_client_ip
from identity_plan_kit.shared.logging import get_logger

logger = get_logger(__name__)

# Global state with thread-safe initialization
_limiter: Limiter | None = None
_trust_proxy: bool = False
_trust_proxy_initialized: bool = False  # Track if trust_proxy was explicitly set
_limiter_lock = threading.RLock()


def _get_client_ip_key(request: Request) -> str:
    """
    Extract client IP for rate limiting key.

    Uses the global _trust_proxy setting to determine whether
    to trust proxy headers.
    """
    ip = get_client_ip(request, trust_proxy=_trust_proxy)
    return ip or "unknown"


class RateLimiterUnavailableError(BaseError):
    """Redis is required for rate limiting and can't be reached."""

    code = "SERVICE_UNAVAILABLE"
    message = "The service is temporarily unavailable. Please try again shortly."
    status_code = 503

    def __init__(self, retry_after: int = RATE_LIMITER_RETRY_SECONDS) -> None:
        super().__init__()
        self.retry_after = retry_after


class _RedisLimiter(Limiter):
    """
    slowapi limiter that survives a Redis outage without blocking the event loop.

    slowapi talks to Redis synchronously, so the check runs in a thread. While
    Redis is away, limits are counted in memory, or with ``require_redis`` limited
    routes answer 503: each instance counting for itself would multiply the limits.
    """

    def __init__(self, *, require_redis: bool, **kwargs: Any) -> None:
        super().__init__(in_memory_fallback_enabled=not require_redis, **kwargs)
        self._require_redis = require_redis
        self._retry_at = 0.0

    def limit(self, *args: Any, **kwargs: Any) -> Callable[..., Any]:
        """Like ``Limiter.limit``, with the check of async routes moved to a thread."""
        decorate = super().limit(*args, **kwargs)

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            limited = decorate(func)
            if not asyncio.iscoroutinefunction(func):
                return limited  # FastAPI runs it in a thread already

            @functools.wraps(limited)
            async def wrapper(*args: Any, **kwargs: Any) -> Any:
                request = kwargs.get("request")
                if (
                    self.enabled
                    and isinstance(request, Request)
                    and not getattr(request.state, "_rate_limiting_complete", False)
                ):
                    await asyncio.to_thread(self._check_request_limit, request, func, False)
                    # slowapi's own flag: the check inside `limited` is skipped.
                    request.state._rate_limiting_complete = True
                return await limited(*args, **kwargs)

            return wrapper

        return decorator

    def _check_request_limit(
        self,
        request: Request,
        endpoint_func: Callable[..., Any] | None,
        in_middleware: bool = True,
    ) -> None:
        if not self._require_redis:
            super()._check_request_limit(request, endpoint_func, in_middleware)
            return
        if time.monotonic() < self._retry_at:
            raise RateLimiterUnavailableError()
        try:
            super()._check_request_limit(request, endpoint_func, in_middleware)
        except RateLimitExceeded:
            raise
        except Exception as e:
            self._retry_at = time.monotonic() + RATE_LIMITER_RETRY_SECONDS
            logger.exception("rate_limiter_redis_unavailable")
            raise RateLimiterUnavailableError() from e


def _redis_options() -> dict[str, Any]:
    """Short timeouts, and one reconnect for a pooled connection that died."""
    from redis.backoff import NoBackoff
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.retry import Retry

    return {
        "socket_timeout": RATE_LIMITER_REDIS_TIMEOUT,
        "socket_connect_timeout": RATE_LIMITER_REDIS_TIMEOUT,
        "retry": Retry(NoBackoff(), 1, supported_errors=(RedisConnectionError,)),
    }


def create_limiter(
    storage_uri: str | None = None,
    key_func: Callable[[Request], str] | None = None,
    default_limits: list[str] | None = None,
    trust_proxy: bool | None = None,
    require_redis: bool = False,
) -> Limiter:
    """
    Create a rate limiter with configurable backend.

    Args:
        storage_uri: Redis URI for distributed rate limiting.
                    None or "memory://" for in-memory storage.
                    Example: "redis://localhost:6379"
        key_func: Function to extract rate limit key from request.
                 Defaults to client IP with proxy header support.
        default_limits: Default rate limits (e.g., ["100/minute"]).
        trust_proxy: Whether to trust X-Forwarded-For headers for client IP.
                    Only set to True when behind a trusted reverse proxy.
                    If None, keeps existing value (defaults to False on first call).
        require_redis: While Redis is unreachable, answer limited routes with 503
                    instead of counting in this process's memory.

    Returns:
        Configured Limiter instance.

    Example:
        ```python
        # In-memory (single instance)
        limiter = create_limiter()

        # Redis (multi-instance) with proxy support
        limiter = create_limiter(
            storage_uri="redis://localhost:6379",
            trust_proxy=True,
        )

        @app.post("/login")
        @limiter.limit("10/minute")
        async def login(request: Request):
            ...
        ```
    """
    global _limiter, _trust_proxy, _trust_proxy_initialized  # noqa: PLW0603

    with _limiter_lock:
        # Handle trust_proxy: only update if explicitly provided or not yet initialized
        if trust_proxy is not None:
            if _trust_proxy_initialized and _trust_proxy != trust_proxy:
                logger.warning(
                    "rate_limiter_trust_proxy_changed",
                    previous=_trust_proxy,
                    new=trust_proxy,
                    message="trust_proxy setting changed after initialization. "
                    "This may cause inconsistent IP detection.",
                )
            _trust_proxy = trust_proxy
            _trust_proxy_initialized = True
        elif not _trust_proxy_initialized:
            # First initialization with no explicit value - default to False
            _trust_proxy = False
            _trust_proxy_initialized = True

        if key_func is None:
            key_func = _get_client_ip_key

        # Limiter wants list[str | Callable]; list invariance forbids passing
        # our list[str] directly.
        limits: list[str | Callable[..., str]] = list(default_limits) if default_limits else []
        if storage_uri and storage_uri.startswith("redis"):
            _limiter = _RedisLimiter(
                require_redis=require_redis,
                key_func=key_func,
                storage_uri=storage_uri,
                storage_options=_redis_options(),
                default_limits=limits,
            )
        else:
            _limiter = Limiter(
                key_func=key_func,
                storage_uri=storage_uri,
                default_limits=limits,
            )

        logger.info(
            "rate_limiter_initialized",
            backend="redis" if storage_uri and storage_uri.startswith("redis") else "memory",
            trust_proxy=_trust_proxy,
        )

        return _limiter


def get_rate_limiter() -> Limiter:
    """
    Get the global rate limiter instance.

    Creates an in-memory limiter if not already initialized.
    Thread-safe with double-checked locking pattern.
    """
    global _limiter  # noqa: PLW0603
    if _limiter is None:
        with _limiter_lock:
            if _limiter is None:  # Double-check after acquiring lock
                _limiter = create_limiter()
    return _limiter


def init_rate_limiter(
    storage_uri: str | None = None,
    default_limits: list[str] | None = None,
    trust_proxy: bool | None = None,
    require_redis: bool = False,
) -> Limiter:
    """
    Initialize the global rate limiter.

    Should be called during app startup.

    Args:
        storage_uri: Redis URI or None for in-memory.
        default_limits: Default rate limits.
        trust_proxy: Whether to trust X-Forwarded-For headers.
                    If None, keeps existing value (defaults to False on first call).
        require_redis: While Redis is unreachable, answer limited routes with 503
                    instead of counting in this process's memory.

    Returns:
        Configured Limiter instance.
    """
    return create_limiter(
        storage_uri=storage_uri,
        default_limits=default_limits,
        trust_proxy=trust_proxy,
        require_redis=require_redis,
    )
