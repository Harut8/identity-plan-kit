"""UserPlan SQLAlchemy model."""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import Date, ForeignKey
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from identity_plan_kit.shared.database import Base
from identity_plan_kit.shared.models import UUIDPrimaryKeyMixin


class UserPlanModel(Base, UUIDPrimaryKeyMixin):
    """
    User plan database model.

    Links users to their subscription plans.
    """

    __tablename__ = "user_plans"

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    plan_id: Mapped[UUID] = mapped_column(
        ForeignKey("plans.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    started_at: Mapped[date] = mapped_column(
        Date,
        nullable=False,
    )
    ends_at: Mapped[date] = mapped_column(
        Date,
        nullable=False,
    )
    custom_limits: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
    )

    # Relationships
    plan: Mapped["PlanModel"] = relationship(
        "PlanModel",
        lazy="selectin",
    )

    @property
    def is_active(self) -> bool:
        """Check if plan is currently active."""
        today = date.today()
        return self.started_at <= today <= self.ends_at

    def __repr__(self) -> str:
        return f"<UserPlan user={self.user_id} plan={self.plan_id}>"


# Import for type hints
from identity_plan_kit.plans.models.plan import PlanModel  # noqa: E402
