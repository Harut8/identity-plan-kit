"""Feature SQLAlchemy model."""

from sqlalchemy import CheckConstraint, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from identity_plan_kit.shared.models import BaseModel


class FeatureModel(BaseModel):
    """
    Feature database model.

    Stores trackable features (e.g., ai_generation, exports).
    """

    __tablename__ = "features"
    __table_args__ = (
        # The "credits" feature is the balance that costs are taken from
        CheckConstraint(
            "credit_cost IS NULL OR (credit_cost > 0 AND code <> 'credits')",
            name="credit_cost",
        ),
    )

    code: Mapped[str] = mapped_column(
        String(255),
        unique=True,
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )
    credit_cost: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        # Credits one use takes from the plan's "credits" limit, NULL means none
    )

    def __repr__(self) -> str:
        return f"<Feature {self.code}>"
