"""Verifying that a webhook delivery came from Bachs (HMAC-SHA256)."""

import hashlib
import hmac
import time

TOLERANCE_SECONDS = 300


def _digest(secret: str, timestamp: str, raw_body: bytes) -> str:
    message = timestamp.encode() + b"." + raw_body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def is_valid(
    raw_body: bytes,
    secret: str,
    signature_v2: str | None,
    signature: str | None = None,
    timestamp: str | None = None,
    now: float | None = None,
) -> bool:
    """
    Checks X-Bachs-Signature-V2 ("t=...,v1=...[,v1=...]"), or the older
    X-Bachs-Signature with X-Bachs-Timestamp. Old deliveries are refused.
    """
    candidates: list[str] = []
    if signature_v2:
        parts = [p.split("=", 1) for p in signature_v2.split(",") if "=" in p]
        timestamp = next((v.strip() for k, v in parts if k.strip() == "t"), None)
        candidates = [v.strip() for k, v in parts if k.strip() == "v1"]
    elif signature:
        candidates = [signature.strip()]
    if not timestamp or not candidates:
        return False
    try:
        sent_at = int(timestamp)
    except ValueError:
        return False
    if abs((now or time.time()) - sent_at) > TOLERANCE_SECONDS:
        return False
    expected = _digest(secret, timestamp, raw_body)
    return any(hmac.compare_digest(expected, c) for c in candidates)
