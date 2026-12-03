"""Keeping an organization's subscription in step with Bachs."""

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.dependencies import UserRole
from src.domains.billing.models import LIVE_STATUSES, Subscription
from src.domains.billing.plans import plan_for_product
from src.domains.users.models import User

logger = logging.getLogger("usus.billing")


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
    result = await db.execute(
        select(func.count(User.id)).where(
            User.tenant_id == tenant_id, User.role == UserRole.TRAINEE.value
        )
    )
    return result.scalar_one()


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
) -> None:
    subscription = await _find(db, data)
    if subscription is None:
        logger.warning(
            "Subscription event for an unknown organization: %s",
            _subscription_id(data),
        )
        return
    synced_at = _utc(subscription.synced_at)
    if sent_at and synced_at and _utc(sent_at) < synced_at:
        return  # an older delivery arriving late
    incoming = _subscription_id(data)
    if (
        incoming
        and subscription.subscription_id
        and incoming != subscription.subscription_id
        and subscription.status in LIVE_STATUSES
        and data.get("status") not in LIVE_STATUSES
    ):
        return  # about an old subscription the organization has replaced
    apply(subscription, data)
    subscription.synced_at = sent_at or subscription.synced_at
