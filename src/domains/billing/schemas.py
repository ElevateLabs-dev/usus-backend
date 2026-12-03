from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

PlanKey = Literal["standard", "plus"]


class PlanRead(BaseModel):
    key: PlanKey
    name: str
    description: str
    price_per_trainee: str = Field(description="USD per trainee per month")
    currency: str = "USD"
    voice_minutes_per_trainee: int = Field(description="Per trainee, per month")
    features: list[str]
    available: bool = Field(description="False until the plan is set up in Bachs")


class SubscriptionRead(BaseModel):
    plan: PlanKey | None = Field(description="Null before the first subscription")
    status: str = Field(
        description="none, trialing, active, past_due (a payment failed and is "
        "being retried), unpaid or canceled"
    )
    active: bool = Field(description="The subscription gives access right now")
    seats: int = Field(description="Trainees paid for")
    trainees: int = Field(description="Trainees in the organization now")
    amount: str | None = Field(description="Charged each month, all seats")
    currency: str | None
    current_period_end: datetime | None = Field(
        description="When the current month ends (renews or, if canceled, stops)"
    )
    cancel_at_period_end: bool
    canceled_at: datetime | None
    voice_minutes_included: int | None = Field(
        description="Shared by the whole organization this month: plan minutes "
        "per trainee x seats. Null without a subscription"
    )
    voice_minutes_used: float | None = Field(description="Used this month")


class CheckoutRequest(BaseModel):
    plan: PlanKey
    seats: int | None = Field(
        default=None,
        ge=1,
        le=10000,
        description="Trainees to pay for. Default: the organization's trainees "
        "(at least 1)",
    )


class CheckoutResponse(BaseModel):
    checkout_url: str = Field(description="Send the company admin here to pay")
    checkout_id: str
    expires_at: datetime | None


class SubscriptionUpdate(BaseModel):
    plan: PlanKey | None = Field(default=None, description="Switch plan")
    seats: int | None = Field(
        default=None, ge=1, le=10000, description="New total number of seats"
    )

    @model_validator(mode="after")
    def one_change(self):
        if (self.plan is None) == (self.seats is None):
            raise ValueError("Send either plan or seats")
        return self


class CancelRequest(BaseModel):
    at_period_end: bool = Field(
        default=True,
        description="true: keep access until the month is over (default). "
        "false: stop now, with no refund",
    )
    reason: str | None = Field(default=None, max_length=255)


class PortalResponse(BaseModel):
    url: str = Field(
        description="Short-lived link to the billing portal (invoices, cards, "
        "cancel or undo a cancellation). Open it right away; don't store it"
    )
