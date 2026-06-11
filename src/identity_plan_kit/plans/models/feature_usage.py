"""FeatureUsage SQLAlchemy model."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import BigInteger, Date, ForeignKey, Index, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from identity_plan_kit.shared.models import BaseModel

if TYPE_CHECKING:
    from identity_plan_kit.plans.models.feature import FeatureModel


class FeatureUsageModel(BaseModel):
    """
    Feature usage database model.

    Tracks feature usage per user plan per period.
    """

    __tablename__ = "feature_usage"
    __table_args__ = (
        UniqueConstraint(
            "user_plan_id", "feature_id", "start_period", name="uq_usage_plan_feature_period"
        ),
        # Composite index for period-based queries
        Index(
            "ix_feature_usage_period_lookup",
            "user_plan_id",
            "feature_id",
            "start_period",
            "end_period",
        ),
    )

    user_plan_id: Mapped[UUID] = mapped_column(
        ForeignKey("user_plans.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    feature_id: Mapped[UUID] = mapped_column(
        ForeignKey("features.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    feature_usage: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
    )
    start_period: Mapped[date] = mapped_column(
        Date,
        nullable=False,
    )
    end_period: Mapped[date] = mapped_column(
        Date,
        nullable=False,
    )

    # Relationships (lazy="noload" per database-patterns.md — always use
    # explicit selectinload() in queries)
    feature: Mapped[FeatureModel] = relationship(
        "FeatureModel",
        lazy="noload",
    )

    def __repr__(self) -> str:
        return f"<FeatureUsage plan={self.user_plan_id} feature={self.feature_id} usage={self.feature_usage}>"
