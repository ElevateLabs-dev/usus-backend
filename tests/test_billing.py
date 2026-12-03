# ruff: noqa: F811  (pytest fixtures shared with other tests)
"""Subscriptions through Bachs: checkout, webhooks, changes and cancelling."""

import hashlib
import hmac
import json
import time

import pytest

from src.core.config import settings
from src.domains.billing import router as billing_router
from src.domains.billing import signature
from src.domains.billing.client import BachsError
from src.domains.simulations import router as simulations_router
from tests.test_knowledge_base import _admin
from tests.test_training_flow import (  # noqa: F401  (fixtures)
    _auth,
    _make_org,
    client,
    llm,
    session_factory,
)

SECRET = "whsec_test"


class FakeBachs:
    configured = True

    def __init__(self):
        self.calls = []

    async def create_customer(self, email, name, metadata):
        self.calls.append(("customer", email, name, metadata))
        return {"customer_id": "cust_1", "email": email}

    async def create_checkout(self, **kwargs):
        self.calls.append(("checkout", kwargs))
        return {
            "checkout_id": "chk_1",
            "checkout_url": "https://sandbox-checkout.bachs.io/c/x",
            "expires_at": "2026-12-03T12:00:00Z",
        }

    async def update_subscription(self, subscription_id, changes):
        self.calls.append(("update", subscription_id, changes))
        if "seats" in changes:
            return subscription(seats=changes["seats"], amount="60.00")
        return subscription(product_id=changes["product_id"], amount="60.00")

    async def cancel_subscription(self, subscription_id, at_period_end, reason):
        self.calls.append(("cancel", subscription_id, at_period_end, reason))
        return subscription(cancel_at_period_end=True)

    async def create_portal_session(self, customer_id):
        return {"id": "psn_1", "url": "https://portal.bachs.io/s/abc"}


def subscription(**changes):
    return {
        "subscription_id": "sub_1",
        "customer": {"customer_id": "cust_1", "email": "admin@acme.com"},
        "product_id": "prod_standard",
        "status": "active",
        "currency": "USD",
        "amount": "36.00",
        "quantity": 3,
        "seats": 3,
        "current_period_start": "2026-12-01T00:00:00Z",
        "current_period_end": "2027-01-01T00:00:00Z",
        "cancel_at_period_end": False,
        "canceled_at": None,
        "metadata": {},
        **changes,
    }


def signed(event, secret=SECRET, timestamp=None):
    body = json.dumps(event).encode()
    timestamp = str(timestamp or int(time.time()))
    digest = hmac.new(
        secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256
    ).hexdigest()
    return body, {
        "X-Bachs-Signature-V2": f"t={timestamp},v1={digest}",
        "Content-Type": "application/json",
    }


def event(event_id, event_type, data, created_at="2026-12-01T00:00:05Z"):
    return {
        "id": event_id,
        "type": event_type,
        "created_at": created_at,
        "organization_id": "acct_1",
        "data": data,
    }


@pytest.fixture
def bachs(monkeypatch):
    fake = FakeBachs()
    monkeypatch.setattr(billing_router, "_bachs", fake)
    monkeypatch.setattr(settings, "BACHS_STANDARD_PRODUCT_ID", "prod_standard")
    monkeypatch.setattr(settings, "BACHS_PLUS_PRODUCT_ID", "prod_plus")
    monkeypatch.setattr(settings, "BACHS_WEBHOOK_SECRET", SECRET)
    return fake


async def _webhook(client, payload, **kwargs):
    body, headers = signed(payload, **kwargs)
    return await client.post("/api/v1/billing/webhook", content=body, headers=headers)


async def test_plans_are_public(client, bachs):
    plans = (await client.get("/api/v1/billing/plans")).json()
    assert [(p["key"], p["price_per_trainee"]) for p in plans] == [
        ("standard", "12.00"),
        ("plus", "20.00"),
    ]
    assert plans[1]["voice_minutes_per_trainee"] == 75
    assert all(p["available"] for p in plans)


async def test_subscribe_through_checkout_and_webhook(client, session_factory, bachs):
    tenant_id = await _make_org(session_factory)
    await _admin(session_factory, tenant_id)
    admin = await _auth(client, "admin@acme.com")
    manager = await _auth(client, "manager@acme.com")

    before = (await client.get("/api/v1/billing/subscription", headers=manager)).json()
    assert (before["status"], before["active"], before["trainees"]) == (
        "none",
        False,
        1,
    )

    assert (
        await client.post(
            "/api/v1/billing/checkout", json={"plan": "standard"}, headers=manager
        )
    ).status_code == 403
    checkout = await client.post(
        "/api/v1/billing/checkout", json={"plan": "standard"}, headers=admin
    )
    assert checkout.status_code == 201, checkout.text
    assert checkout.json()["checkout_url"].startswith("https://sandbox-checkout")
    [customer, (_, sent)] = bachs.calls
    assert customer[1:3] == ("admin@acme.com", "Acme")
    assert sent["seats"] == 1  # one trainee
    assert sent["product_id"] == "prod_standard"
    assert sent["metadata"] == {"tenant_id": str(tenant_id), "plan": "standard"}
    assert sent["success_url"].endswith("/settings/billing?checkout=success")

    created = subscription(metadata={"tenant_id": str(tenant_id), "plan": "standard"})
    response = await _webhook(
        client, event("evt_1", "customer.subscription.created", created)
    )
    assert response.status_code == 200
    # A repeated delivery is ignored
    assert (
        await _webhook(client, event("evt_1", "customer.subscription.created", created))
    ).status_code == 200

    now = (await client.get("/api/v1/billing/subscription", headers=admin)).json()
    assert now["plan"] == "standard"
    assert (now["status"], now["active"], now["seats"]) == ("active", True, 3)
    assert now["amount"] == "36.00"

    again = await client.post(
        "/api/v1/billing/checkout", json={"plan": "plus"}, headers=admin
    )
    assert again.status_code == 409


async def test_change_cancel_and_portal(client, session_factory, bachs):
    tenant_id = await _make_org(session_factory)
    await _admin(session_factory, tenant_id)
    admin = await _auth(client, "admin@acme.com")

    assert (
        await client.patch(
            "/api/v1/billing/subscription", json={"seats": 5}, headers=admin
        )
    ).status_code == 404
    await _webhook(
        client,
        event(
            "evt_1",
            "customer.subscription.created",
            subscription(metadata={"tenant_id": str(tenant_id)}),
        ),
    )

    seats = await client.patch(
        "/api/v1/billing/subscription", json={"seats": 5}, headers=admin
    )
    assert seats.status_code == 200, seats.text
    assert seats.json()["seats"] == 5
    assert bachs.calls[-1] == (
        "update",
        "sub_1",
        {"seats": 5, "proration_behavior": "invoice_now"},
    )
    both = await client.patch(
        "/api/v1/billing/subscription",
        json={"seats": 5, "plan": "plus"},
        headers=admin,
    )
    assert both.status_code == 422

    plus = await client.patch(
        "/api/v1/billing/subscription", json={"plan": "plus"}, headers=admin
    )
    assert plus.json()["plan"] == "plus"
    assert bachs.calls[-1][2]["product_id"] == "prod_plus"

    # An older delivery arriving late does not undo the change
    await _webhook(
        client,
        event(
            "evt_old",
            "customer.subscription.updated",
            subscription(seats=2, quantity=2),
            created_at="2026-11-01T00:00:00Z",
        ),
    )
    assert (await client.get("/api/v1/billing/subscription", headers=admin)).json()[
        "plan"
    ] == "plus"

    cancelled = await client.post(
        "/api/v1/billing/subscription/cancel", json={}, headers=admin
    )
    assert cancelled.json()["cancel_at_period_end"] is True
    assert cancelled.json()["active"] is True  # until the month is over
    assert bachs.calls[-1] == ("cancel", "sub_1", True, None)

    portal = await client.post("/api/v1/billing/portal", headers=admin)
    assert portal.json()["url"].startswith("https://portal.bachs.io/")

    await _webhook(
        client,
        event(
            "evt_2",
            "customer.subscription.deleted",
            subscription(status="canceled", canceled_at="2027-01-01T00:00:00Z"),
            created_at="2099-01-01T00:00:00Z",
        ),
    )
    ended = (await client.get("/api/v1/billing/subscription", headers=admin)).json()
    assert (ended["status"], ended["active"]) == ("canceled", False)
    # Can subscribe again
    assert (
        await client.post(
            "/api/v1/billing/checkout", json={"plan": "standard"}, headers=admin
        )
    ).status_code == 201


async def test_webhook_needs_a_valid_signature(client, bachs):
    payload = event("evt_x", "customer.subscription.created", subscription())
    assert (await _webhook(client, payload, secret="wrong")).status_code == 400
    old = int(time.time()) - 3600
    assert (await _webhook(client, payload, timestamp=old)).status_code == 400
    # Unknown organization: accepted so Bachs does not retry, nothing saved
    assert (await _webhook(client, payload)).status_code == 200


async def test_provider_errors_are_reported(client, session_factory, bachs):
    tenant_id = await _make_org(session_factory)
    await _admin(session_factory, tenant_id)
    admin = await _auth(client, "admin@acme.com")

    async def refuse(**kwargs):
        raise BachsError(400, "Product is archived", "VALIDATION_ERROR")

    bachs.create_checkout = refuse
    response = await client.post(
        "/api/v1/billing/checkout", json={"plan": "standard"}, headers=admin
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "Product is archived"


def test_signature_accepts_any_current_secret():
    body = b'{"id":"evt_1"}'
    digest = hmac.new(b"new", b"100." + body, hashlib.sha256).hexdigest()
    header = f"t=100,v1=deadbeef,v1={digest}"
    assert signature.is_valid(body, "new", header, now=100)
    assert not signature.is_valid(body, "new", header, now=1000)
    assert not signature.is_valid(body + b" ", "new", header, now=100)


async def test_voice_minutes_are_capped_per_organization(
    client, session_factory, bachs, monkeypatch
):
    from src.domains.usage.models import UsageRecord
    from tests.test_voice import FakeVapi, _start

    vapi = FakeVapi()
    monkeypatch.setattr(simulations_router, "_vapi", vapi)
    tenant_id = await _make_org(session_factory)
    await _admin(session_factory, tenant_id)
    admin = await _auth(client, "admin@acme.com")
    trainee = await _auth(client, "trainee@acme.com")

    # No plan yet: no limit
    first = await _start(client, trainee)
    started = await client.post(f"/api/v1/simulations/{first}/voice", headers=trainee)
    assert started.status_code == 200
    assert vapi.assistants[-1]["maxDurationSeconds"] == settings.VAPI_MAX_CALL_SECONDS

    # Standard with 2 seats: 60 shared minutes this month
    await _webhook(
        client,
        event(
            "evt_1",
            "customer.subscription.created",
            subscription(
                seats=2,
                quantity=2,
                current_period_start="2026-01-01T00:00:00Z",
                metadata={"tenant_id": str(tenant_id)},
            ),
        ),
    )
    async with session_factory() as db:
        db.add(
            UsageRecord(
                tenant_id=tenant_id, kind="voice", purpose="voice_call", seconds=57 * 60
            )
        )
        await db.commit()

    plan = (await client.get("/api/v1/billing/subscription", headers=admin)).json()
    assert (plan["voice_minutes_included"], plan["voice_minutes_used"]) == (60, 57.0)

    second = await _start(client, trainee)
    allowed = await client.post(f"/api/v1/simulations/{second}/voice", headers=trainee)
    assert allowed.status_code == 200
    assert vapi.assistants[-1]["maxDurationSeconds"] == 3 * 60  # what is left

    async with session_factory() as db:
        db.add(
            UsageRecord(
                tenant_id=tenant_id, kind="voice", purpose="voice_call", seconds=3 * 60
            )
        )
        await db.commit()
    third = await _start(client, trainee)
    refused = await client.post(f"/api/v1/simulations/{third}/voice", headers=trainee)
    assert refused.status_code == 403
    assert "voice minutes" in refused.json()["detail"]
    # Text role-play still works
    text = await client.post(
        f"/api/v1/simulations/{third}/message",
        json={"content": "Hello"},
        headers=trainee,
    )
    assert text.status_code == 200
