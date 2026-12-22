"""Remembers cache invalidations that never reached Redis."""

from collections.abc import Awaitable, Callable, Hashable
from typing import Any

from identity_plan_kit.shared.logging import get_logger

logger = get_logger(__name__)

# More missed keys than this are replaced by one "invalidate everything".
MAX_MISSED_KEYS = 100

_ALL = object()


class MissedInvalidations:
    """
    Repeats invalidations that failed, before the cache is read again.

    Redis keeps its entries through a network outage. An invalidation dropped
    meanwhile (a cancelled plan, a deactivated user, a revoked permission) would
    leave the old entry valid again once Redis is back, until its TTL ends.

    Known only to the process whose invalidation failed: until that process reads
    the cache again, other processes can serve the old entry for up to its TTL.
    """

    def __init__(
        self,
        invalidate: Callable[[Any], Awaitable[bool]],
        invalidate_all: Callable[[], Awaitable[bool]],
    ) -> None:
        self._invalidate = invalidate
        self._invalidate_all = invalidate_all
        self._missed: dict[Hashable, object] = {}

    async def invalidate(self, key: Hashable) -> None:
        """Invalidate one key; remember it unless that succeeds."""
        await self._run(key, lambda: self._invalidate(key))

    async def invalidate_all(self) -> None:
        """Invalidate everything; remember it unless that succeeds."""
        await self._run(_ALL, self._invalidate_all)

    async def catch_up(self) -> bool:
        """Repeat what was missed. False: the cache can't be trusted yet, treat it as empty."""
        if not self._missed:
            return True
        if _ALL in self._missed:
            await self.invalidate_all()
        for key in list(self._missed):
            if _ALL in self._missed:
                return False
            await self.invalidate(key)
            if key in self._missed:
                return False
        return True

    async def _run(self, key: Hashable, operation: Callable[[], Awaitable[bool]]) -> None:
        before = self._missed.get(key)
        done = False
        try:
            done = await operation()
        finally:  # also when cancelled or raising
            if not done:
                self._remember(key)
            elif self._missed.get(key) is before:
                # Otherwise a later invalidation of this key failed meanwhile.
                self._missed.pop(key, None)
                if key is _ALL:
                    self._missed.clear()

    def _remember(self, key: Hashable) -> None:
        if len(self._missed) >= MAX_MISSED_KEYS:
            self._missed.clear()
            key = _ALL
        self._missed[key] = object()
        logger.warning("cache_invalidation_missed", pending=len(self._missed))
