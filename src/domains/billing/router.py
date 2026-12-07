"""
Billing: plans, the organization's subscription (via Bachs) and the Bachs
webhook.

Flow: the company admin picks a plan -> POST /billing/checkout -> pays on
the Bachs page -> Bachs calls POST /billing/webhook -> the subscription is
saved. Access follows the saved status, never the redirect back.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import settings
from src.core.database import get_db
from src.core.dependencies import AuthContext, UserRole, require_roles
from src.domains.billing import service, signature
from src.domains.billing.client import BachsError
from src.domains.billing.models import LIVE_STATUSES, BillingEvent, Subscription
from src.domains.billing.plans import PLANS
from src.domains.billing.schemas import (
    CancelRequest,
    CheckoutRequest,
    CheckoutResponse,
    PlanRead,
    PortalResponse,
    SubscriptionRead,
    SubscriptionUpdate,
)
from src.domains.tenants.models import Tenant
from src.domains.users.models import User

logger = logging.getLogger("usus.billing")

router = APIRouter(prefix="/api/v1/billing", tags=["Billing"])

_Staff = Annotated[
    AuthContext, Depends(require_roles(UserRole.COMPANY_ADMIN, UserRole.MANAGER))
]
_Admin = Annotated[AuthContext, Depends(require_roles(UserRole.COMPANY_ADMIN))]
_Db = Annotated[AsyncSession, Depends(get_db)]

_ERRORS: dict[int | str, dict] = {
    401: {"description": "Missing or invalid token"},
    403: {"description": "Not allowed for your role"},
    502: {"description": "The payment provider returned an error"},
    503: {"description": "Billing is not set up yet"},
}

_SUBSCRIPTION_EVENTS = {
    "customer.subscription.created",
    "customer.subscription.updated",
    "customer.subscription.deleted",
}


def _tenant_id(ctx: AuthContext) -> UUID:
    if ctx.tenant_id is None:
        raise HTTPException(status_code=401, detail="Tenant context required")
    return ctx.tenant_id


def _http_error(exc: BachsError) -> HTTPException:
    if exc.status == 503:
        return HTTPException(status_code=503, detail=exc.detail)
    if exc.status in (400, 409, 422):
        return HTTPException(status_code=400, detail=exc.detail)
    return HTTPException(
        status_code=502, detail="The payment provider returned an error. Try again."
    )


async def _read(db: AsyncSession, subscription: Subscription) -> SubscriptionRead:
    voice = await service.voice_allowance(db, subscription.tenant_id, subscription)
    return SubscriptionRead(
        plan=subscription.plan,
        status=subscription.status,
        active=subscription.status in LIVE_STATUSES,
        seats=subscription.seats,
        trainees=await service.trainee_count(db, subscription.tenant_id),
        amount=subscription.amount,
        currency=subscription.currency,
        current_period_end=subscription.current_period_end,
        cancel_at_period_end=subscription.cancel_at_period_end,
        canceled_at=subscription.canceled_at,
        voice_minutes_included=voice.included_seconds // 60 if voice else None,
        voice_minutes_used=round(voice.used_seconds / 60, 1) if voice else None,
    )


async def _live(db: AsyncSession, tenant_id: UUID) -> Subscription:
    subscription = await service.get_or_create(db, tenant_id)
    if not subscription.subscription_id or subscription.status not in (
        LIVE_STATUSES | {"unpaid"}
    ):
        raise HTTPException(status_code=404, detail="No active subscription")
    return subscription


def _billing_page(result: str) -> str:
    page = f"{settings.FRONTEND_URL.rstrip('/')}/company-admin/subscription"
    return f"{page}?checkout={result}"


@router.get(
    "/plans",
    response_model=list[PlanRead],
    summary="Plans",
    description="The plans and their prices, for the pricing page. No sign-in needed.",
)
async def list_plans():
    return [
        PlanRead(
            key=plan.key,
            name=plan.name,
            description=plan.description,
            price_per_trainee=plan.price_per_trainee,
            voice_minutes_per_trainee=plan.voice_minutes_per_trainee,
            features=plan.features,
            available=bool(plan.product_id),
        )
        for plan in PLANS.values()
    ]


@router.get(
    "/subscription",
    response_model=SubscriptionRead,
    summary="Your subscription",
    description=(
        "**Company admin / manager only.** `status` is `none` until the first "
        "payment. `active` says whether it gives access now (`trialing`, "
        "`active`, or `past_due` while a failed payment is retried)."
    ),
    responses=_ERRORS,
)
async def get_subscription(ctx: _Staff, db: _Db):
    subscription = await service.get_or_create(db, _tenant_id(ctx))
    await db.commit()
    return await _read(db, subscription)


@router.post(
    "/checkout",
    response_model=CheckoutResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Subscribe",
    description=(
        "**Company admin only.** Starts a checkout for `plan`, with one seat "
        "per active trainee (at least 1), and returns "
        "`checkout_url`: send the admin there to pay. Afterwards Bachs returns "
        "them to `FRONTEND_URL/company-admin/subscription?checkout=success` (or "
        "`=cancelled`). The subscription shows up in `GET /billing/subscription` "
        "a few seconds later, when Bachs confirms the payment; poll it on that "
        "page. Seats then follow the trainees automatically. Use "
        "`PATCH /billing/subscription` to change the plan."
    ),
    responses={**_ERRORS, 409: {"description": "Already subscribed"}},
)
async def start_checkout(body: CheckoutRequest, ctx: _Admin, db: _Db):
    tenant_id = _tenant_id(ctx)
    plan = PLANS[body.plan]
    if not plan.product_id:
        raise HTTPException(status_code=503, detail="This plan is not available yet")
    subscription = await service.get_or_create(db, tenant_id)
    if subscription.subscription_id and subscription.status in (
        LIVE_STATUSES | {"unpaid"}
    ):
        raise HTTPException(
            status_code=409,
            detail="You already have a subscription. Change its plan instead.",
        )
    seats = await service.wanted_seats(db, tenant_id)
    try:
        if not subscription.customer_id:
            tenant = await db.get(Tenant, tenant_id)
            admin = await db.get(User, ctx.user_id)
            customer = await service.bachs.create_customer(
                email=admin.email,
                name=tenant.name,
                metadata={"tenant_id": str(tenant_id)},
            )
            subscription.customer_id = customer.get("customer_id") or customer.get("id")
            await db.commit()
        checkout = await service.bachs.create_checkout(
            product_id=plan.product_id,
            seats=seats,
            customer_id=subscription.customer_id,
            metadata={"tenant_id": str(tenant_id), "plan": plan.key},
            success_url=_billing_page("success"),
            cancel_url=_billing_page("cancelled"),
        )
    except BachsError as exc:
        raise _http_error(exc)
    return CheckoutResponse(
        checkout_url=checkout["checkout_url"],
        checkout_id=checkout["checkout_id"],
        expires_at=service.parse_time(checkout.get("expires_at")),
    )


@router.patch(
    "/subscription",
    response_model=SubscriptionRead,
    summary="Change plan",
    description=(
        "**Company admin only.** Switch to another plan. The difference for the "
        "rest of the month is charged now; a cheaper plan leaves a credit for "
        "the next invoices. Seats are not set here: they follow the active "
        "trainees automatically."
    ),
    responses={**_ERRORS, 404: {"description": "No active subscription"}},
)
async def update_subscription(body: SubscriptionUpdate, ctx: _Admin, db: _Db):
    subscription = await _live(db, _tenant_id(ctx))
    product_id = PLANS[body.plan].product_id
    if not product_id:
        raise HTTPException(status_code=503, detail="This plan is not available yet")
    if body.plan == subscription.plan:
        return await _read(db, subscription)
    try:
        updated = await service.bachs.update_subscription(
            subscription.subscription_id,
            {"product_id": product_id, "proration_behavior": "invoice_now"},
        )
    except BachsError as exc:
        raise _http_error(exc)
    service.apply(subscription, updated)
    subscription.synced_at = datetime.now(timezone.utc)
    await db.commit()
    return await _read(db, subscription)


@router.post(
    "/subscription/cancel",
    response_model=SubscriptionRead,
    summary="Cancel",
    description=(
        "**Company admin only.** By default the subscription runs until the "
        "end of the month (`cancel_at_period_end` true) and can be undone in "
        "the billing portal until then. `at_period_end: false` stops it now."
    ),
    responses={**_ERRORS, 404: {"description": "No active subscription"}},
)
async def cancel_subscription(body: CancelRequest, ctx: _Admin, db: _Db):
    subscription = await _live(db, _tenant_id(ctx))
    try:
        updated = await service.bachs.cancel_subscription(
            subscription.subscription_id, body.at_period_end, body.reason
        )
    except BachsError as exc:
        raise _http_error(exc)
    service.apply(subscription, updated)
    subscription.synced_at = datetime.now(timezone.utc)
    await db.commit()
    return await _read(db, subscription)


@router.post(
    "/portal",
    response_model=PortalResponse,
    summary="Open the billing portal",
    description=(
        "**Company admin only.** A link to Bachs' billing portal, where the "
        "admin sees invoices, updates the card, and can undo a cancellation."
    ),
    responses={**_ERRORS, 404: {"description": "Not subscribed yet"}},
)
async def open_portal(ctx: _Admin, db: _Db):
    subscription = await service.get_or_create(db, _tenant_id(ctx))
    if not subscription.customer_id:
        raise HTTPException(status_code=404, detail="Subscribe to a plan first")
    try:
        session = await service.bachs.create_portal_session(subscription.customer_id)
    except BachsError as exc:
        raise _http_error(exc)
    return PortalResponse(url=session["url"])


@router.post(
    "/webhook",
    status_code=status.HTTP_200_OK,
    summary="Bachs webhook",
    description=(
        "Called by Bachs, not by the frontend. Checks the signature "
        "(`BACHS_WEBHOOK_SECRET`), updates the subscription, and corrects its "
        "seats if they no longer match the active trainees."
    ),
    responses={400: {"description": "Invalid signature or payload"}},
)
async def bachs_webhook(request: Request, db: _Db):
    if not settings.BACHS_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Billing is not set up yet")
    raw_body = await request.body()
    if not signature.is_valid(
        raw_body,
        settings.BACHS_WEBHOOK_SECRET,
        request.headers.get("x-bachs-signature-v2"),
        request.headers.get("x-bachs-signature"),
        request.headers.get("x-bachs-timestamp"),
    ):
        raise HTTPException(status_code=400, detail="Invalid signature")
    try:
        event = json.loads(raw_body)
        event_id, event_type = event["id"], event["type"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid payload")

    db.add(BillingEvent(event_id=event_id, type=event_type))
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        return Response(status_code=status.HTTP_200_OK)  # already handled

    tenant_id = None
    if event_type in _SUBSCRIPTION_EVENTS and isinstance(event.get("data"), dict):
        tenant_id = await service.handle_subscription_event(
            db, event["data"], service.parse_time(event.get("created_at"))
        )
    await db.commit()
    if tenant_id is not None:
        # Catches up on any seat change that could not be sent earlier
        await service.sync_seats(db, tenant_id)
    return Response(status_code=status.HTTP_200_OK)
