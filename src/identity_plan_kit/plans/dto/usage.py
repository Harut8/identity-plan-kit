"""Usage-related DTOs."""

from dataclasses import dataclass, field
from datetime import date, timedelta
from uuid import UUID


@dataclass(frozen=True)
class UsageInfo:
    """
    Feature usage information DTO.

    Represents the current usage state for a feature within a user's plan.
    This is an immutable value object for transferring usage data.
    """

    feature_code: str
    """The feature code this usage applies to."""

    used: int
    """Current usage count in the period."""

    limit: int
    """
    Usage limit for the period.
    -1 indicates unlimited usage.
    """

    period: str | None
    """
    Period type: 'daily', 'monthly', or None for lifetime.
    """

    remaining: int
    """
    Remaining usage in the period.
    -1 indicates unlimited remaining.
    """

    user_plan_id: UUID | None = field(default=None, repr=False, compare=False)
    """The plan assignment that was charged. Set only by ``charge_quota``, for refunds."""

    feature_id: UUID | None = field(default=None, repr=False, compare=False)
    """The feature that was charged. Set only by ``charge_quota``, for refunds."""

    period_start: date | None = field(default=None, repr=False, compare=False)
    """First day of the period these numbers are for. Refunds match the charged period by it."""

    period_end: date | None = field(default=None, repr=False, compare=False)
    """Last day of the period these numbers are for. A monthly period goes on past it on a
    plan's last day and in a grace period, when no new one is paid for."""

    no_reset: bool = field(default=False, repr=False, compare=False)
    """No paid period follows this one, so ``resets_on`` is None."""

    credit_cost: int | None = None
    """Credits one use of the feature takes, as charged. None when it takes none."""

    credits: "UsageInfo | None" = None
    """The credit pool (after the charge), for a feature with a ``credit_cost``."""

    @property
    def resets_on(self) -> date | None:
        """The day usage starts over, as the plan stands now.

        None for lifetime limits, when unknown, and for a monthly limit whose next
        period is not paid for (it opens once a renewal moves the paid date on).
        """
        if self.no_reset or self.period is None or self.period_end is None:
            return None
        return self.period_end + timedelta(days=1)

    @property
    def is_unlimited(self) -> bool:
        """Check if this feature has unlimited usage."""
        return self.limit == -1

    @property
    def is_exhausted(self) -> bool:
        """Check if usage quota is exhausted."""
        if self.is_unlimited:
            return False
        return self.remaining <= 0

    @property
    def usage_percentage(self) -> float:
        """
        Get usage as percentage of limit.

        Returns:
            Percentage (0-100+), or 0.0 for unlimited features.
        """
        if self.is_unlimited or self.limit == 0:
            return 0.0
        return (self.used / self.limit) * 100
