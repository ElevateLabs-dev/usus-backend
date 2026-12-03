"""
Keeping an organization's subscription in step with Bachs.

Seats follow the organization's active trainees: whenever trainees are added,
removed, deactivated or change role, sync_seats() sets the subscription's
seats to the new count. Bachs bills a new seat for the rest of the month
straight away and gives a credit (used on the next invoices) for a removed
one, so the bill always matches the team.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.dependencies import UserRole
from src.domains.billing.client import BachsClient
from src.domains.billing.models import LIVE_STATUSES, Subscription, SubscriptionStatus
from src.domains.billing.plans import PLANS, plan_for_product
from src.domains.usage.models import UsageRecord
from src.domains.users.models import User

logger = logging.getLogger("usus.billing")

# Swapped out in tests
bachs = BachsClient()

# Seats are only changed while the subscription is in good standing, not
# while a failed payment is being retried.
_SYNCED_STATUSES = {SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIALING.value}


def _utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def parse_time(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


async def get_or_create(db: AsyncSession, tenant_id: uuid.UUID) -> Subscription:
    found = await db.execute(
        select(Subscription).where(Subscription.tenant_id == tenant_id)
    )
    subscription = found.scalar_one_or_none()
    if subscription is None:
        subscription = Subscription(tenant_id=tenant_id)
        db.add(subscription)
        await db.flush()
    return subscription


async def trainee_count(db: AsyncSession, tenant_id: uuid.UUID) -> int:
    """Active trainees, the ones paid for. Deactivated trainees are not."""
    result = await db.execute(
        select(func.count(User.id)).where(
            User.tenant_id == tenant_id,
            User.role == UserRole.TRAINEE.value,
            User.is_active.is_(True),
        )
    )
    return result.scalar_one()


async def wanted_seats(db: AsyncSession, tenant_id: uuid.UUID) -> int:
    return max(1, await trainee_count(db, tenant_id))


async def sync_seats(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """
    Set the subscription's seats to the active trainees (at least 1). Never
    raises: if Bachs cannot be reached, the next change or webhook catches up.
    """
    found = await db.execute(
        select(Subscription).where(Subscription.tenant_id == tenant_id)
    )
    subscription = found.scalar_one_or_none()
    if (
        subscription is None
        or not subscription.subscription_id
        or subscription.status not in _SYNCED_STATUSES
        or not bachs.configured
    ):
        return
    seats = await wanted_seats(db, tenant_id)
    if seats == subscription.seats:
        return
    try:
        updated = await bachs.update_subscription(
            subscription.subscription_id,
            {"seats": seats, "proration_behavior": "invoice_now"},
        )
    except Exception:
        logger.exception(
            "Could not change seats to %s for organization %s", seats, tenant_id
        )
        return
    apply(subscription, updated)
    subscription.synced_at = datetime.now(timezone.utc)
    await db.commit()


def _subscription_id(data: dict[str, Any]) -> str | None:
    return data.get("subscription_id") or data.get("id")


def _customer_id(data: dict[str, Any]) -> str | None:
    customer = data.get("customer")
    if isinstance(customer, dict):
        return customer.get("customer_id") or customer.get("id")
    return customer if isinstance(customer, str) else None


def apply(subscription: Subscription, data: dict[str, Any]) -> None:
    """Copy a Bachs subscription object onto ours."""
    subscription.subscription_id = (
        _subscription_id(data) or subscription.subscription_id
    )
    subscription.customer_id = _customer_id(data) or subscription.customer_id
    product_id = data.get("product_id") or (data.get("product") or {}).get("id")
    if product_id:
        subscription.product_id = product_id
        subscription.plan = plan_for_product(product_id) or subscription.plan
    if data.get("status"):
        subscription.status = data["status"]
    seats = data.get("seats") or data.get("quantity")
    if isinstance(seats, int):
        subscription.seats = seats
    if data.get("amount") is not None:
        subscription.amount = str(data["amount"])
    subscription.currency = data.get("currency") or subscription.currency
    subscription.current_period_start = parse_time(data.get("current_period_start"))
    subscription.current_period_end = parse_time(data.get("current_period_end"))
    subscription.cancel_at_period_end = bool(data.get("cancel_at_period_end"))
    subscription.canceled_at = parse_time(data.get("canceled_at"))


async def _find(db: AsyncSession, data: dict[str, Any]) -> Subscription | None:
    """The organization a webhook's subscription belongs to."""
    tenant_id = (data.get("metadata") or {}).get("tenant_id")
    if tenant_id:
        try:
            return await get_or_create(db, uuid.UUID(tenant_id))
        except ValueError:
            pass
    for column, value in (
        (Subscription.subscription_id, _subscription_id(data)),
        (Subscription.customer_id, _customer_id(data)),
    ):
        if value:
            found = await db.execute(select(Subscription).where(column == value))
            if (row := found.scalars().first()) is not None:
                return row
    return None


async def handle_subscription_event(
    db: AsyncSession, data: dict[str, Any], sent_at: datetime | None
) -> uuid.UUID | None:
    """Save the subscription; returns its organization, if known."""
    subscription = await _find(db, data)
    if subscription is None:
        logger.warning(
            "Subscription event for an unknown organization: %s",
            _subscription_id(data),
        )
        return None
    synced_at = _utc(subscription.synced_at)
    if sent_at and synced_at and _utc(sent_at) < synced_at:
        return subscription.tenant_id  # an older delivery arriving late
    incoming = _subscription_id(data)
    if (
        incoming
        and subscription.subscription_id
        and incoming != subscription.subscription_id
        and subscription.status in LIVE_STATUSES
        and data.get("status") not in LIVE_STATUSES
    ):
        return subscription.tenant_id  # about a replaced, old subscription
    apply(subscription, data)
    subscription.synced_at = sent_at or subscription.synced_at
    return subscription.tenant_id


@dataclass
class VoiceAllowance:
    """The organization's shared voice minutes for the current billing month."""

    included_seconds: int
    used_seconds: int

    @property
    def remaining_seconds(self) -> int:
        return max(0, self.included_seconds - self.used_seconds)


async def voice_allowance(
    db: AsyncSession, tenant_id: uuid.UUID, subscription: Subscription | None = None
) -> VoiceAllowance | None:
    """
    Plan minutes per trainee x seats, shared by the whole organization. None
    without a live subscription (no plan, so no limit is applied).
    """
    if subscription is None:
        found = await db.execute(
            select(Subscription).where(Subscription.tenant_id == tenant_id)
        )
        subscription = found.scalar_one_or_none()
    if (
        subscription is None
        or subscription.status not in LIVE_STATUSES
        or subscription.plan not in PLANS
    ):
        return None
    start = _utc(subscription.current_period_start)
    if start is None:
        end = _utc(subscription.current_period_end) or datetime.now(timezone.utc)
        start = end - timedelta(days=30)
    used = await db.execute(
        select(func.coalesce(func.sum(UsageRecord.seconds), 0)).where(
            UsageRecord.tenant_id == tenant_id,
            UsageRecord.kind == "voice",
            UsageRecord.created_at >= start,
        )
    )
    minutes = PLANS[subscription.plan].voice_minutes_per_trainee
    return VoiceAllowance(
        included_seconds=minutes * subscription.seats * 60,
        used_seconds=int(used.scalar_one()),
    )
