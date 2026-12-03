"""
A small client for the Bachs API (https://docs.bachs.io).

sk_sandbox_ keys use the sandbox, sk_live_ keys production.
"""

import logging
import uuid
from typing import Any

import httpx

from src.core.config import settings

logger = logging.getLogger("usus.billing")

SANDBOX_URL = "https://sandbox-api.bachs.io"
LIVE_URL = "https://api.bachs.io"


class BachsError(Exception):
    def __init__(self, status: int, detail: str, code: str | None = None):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.code = code


class BachsClient:
    @property
    def configured(self) -> bool:
        return bool(settings.BACHS_API_KEY)

    def _base_url(self) -> str:
        key = settings.BACHS_API_KEY or ""
        return LIVE_URL if key.startswith("sk_live_") else SANDBOX_URL

    async def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if not self.configured:
            raise BachsError(503, "Billing is not set up yet")
        headers = {"Authorization": f"Bearer {settings.BACHS_API_KEY}"}
        if method in ("POST", "PATCH"):
            headers["Idempotency-Key"] = uuid.uuid4().hex
        try:
            async with httpx.AsyncClient(base_url=self._base_url(), timeout=30) as http:
                response = await http.request(method, path, json=body, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Bachs %s %s failed: %s", method, path, exc)
            raise BachsError(502, "The payment provider could not be reached")
        if response.status_code >= 400:
            try:
                error = response.json()
            except ValueError:
                error = {}
            detail = (
                error.get("detail")
                or f"Payment provider error ({response.status_code})"
            )
            logger.warning(
                "Bachs %s %s returned %s: %s (request %s)",
                method,
                path,
                response.status_code,
                detail,
                response.headers.get("x-request-id"),
            )
            raise BachsError(response.status_code, str(detail), error.get("error_code"))
        return response.json() if response.content else {}

    async def create_customer(
        self, email: str, name: str, metadata: dict[str, str]
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/v1/customers",
            {"email": email, "name": name, "metadata": metadata},
        )

    async def create_checkout(
        self,
        product_id: str,
        seats: int,
        customer_id: str,
        metadata: dict[str, str],
        success_url: str,
        cancel_url: str,
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/v1/checkout-sessions",
            {
                "product_cart": [{"product_id": product_id, "quantity": seats}],
                "customer": {"customer_id": customer_id},
                "billing_currency": "USD",
                "metadata": metadata,
                "success_url": success_url,
                "cancel_url": cancel_url,
            },
        )

    async def get_subscription(self, subscription_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/v1/subscriptions/{subscription_id}")

    async def update_subscription(
        self, subscription_id: str, changes: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._request(
            "PATCH", f"/v1/subscriptions/{subscription_id}", changes
        )

    async def cancel_subscription(
        self, subscription_id: str, at_period_end: bool, reason: str | None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"cancel_at_period_end": at_period_end}
        if reason:
            body["reason"] = reason
        return await self._request(
            "DELETE", f"/v1/subscriptions/{subscription_id}", body
        )

    async def create_portal_session(self, customer_id: str) -> dict[str, Any]:
        return await self._request(
            "POST", f"/v1/customers/{customer_id}/portal-sessions"
        )
