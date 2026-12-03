"""The plans on the pricing page. Prices live in Bachs; these are for display."""

from dataclasses import dataclass, field

from src.core.config import settings


@dataclass(frozen=True)
class Plan:
    key: str
    name: str
    description: str
    price_per_trainee: str  # USD per trainee per month
    voice_minutes_per_trainee: int
    features: list[str] = field(default_factory=list)

    @property
    def product_id(self) -> str | None:
        return {
            "standard": settings.BACHS_STANDARD_PRODUCT_ID,
            "plus": settings.BACHS_PLUS_PRODUCT_ID,
        }.get(self.key)


def _features(minutes: int) -> list[str]:
    return [
        "Unlimited text role-play",
        "Unlimited evaluations",
        f"{minutes} voice minutes per trainee / month",
        "History and progress tracking",
        "Team reports",
    ]


PLANS: dict[str, Plan] = {
    "standard": Plan(
        key="standard",
        name="Standard",
        description="Build practical skills through regular practice.",
        price_per_trainee="12.00",
        voice_minutes_per_trainee=30,
        features=_features(30),
    ),
    "plus": Plan(
        key="plus",
        name="Plus",
        description="Give your team more opportunities to practise and improve.",
        price_per_trainee="20.00",
        voice_minutes_per_trainee=75,
        features=_features(75),
    ),
}


def plan_for_product(product_id: str | None) -> str | None:
    for plan in PLANS.values():
        if product_id and plan.product_id == product_id:
            return plan.key
    return None
