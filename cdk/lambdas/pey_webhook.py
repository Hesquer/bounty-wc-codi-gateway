"""AWS Lambda handler for POST /webhooks/pey and signed merchant callbacks."""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from datetime import datetime
from decimal import Decimal
from typing import Any, Callable

import secrets_loader
from codi_core import (
    GRACE_WINDOW_SECONDS,
    extract_raw_body,
    json_response,
    mxn_to_cents,
    normalize_headers,
    sign_callback_payload,
    verify_pey_webhook,
)
from storage import ChargeRepository

PAYMENT_EVENT_TYPES = frozenset(
    {
        "codi.qr.payment_received",
        "codi.pn.payment_received",
    }
)
_MILLISECOND_THRESHOLD = 100_000_000_000


def _parse_date_paid(raw_value: Any, fallback_now: int) -> int:
    """Parse datePaid as integer unix seconds from int, float, ms epoch, or ISO-8601."""
    if raw_value is None:
        return fallback_now
    if isinstance(raw_value, bool):
        raise ValueError("datePaid must not be a boolean")
    if isinstance(raw_value, (int, float)):
        numeric = int(raw_value)
        return numeric // 1000 if numeric >= _MILLISECOND_THRESHOLD else numeric
    if isinstance(raw_value, str):
        cleaned = raw_value.strip()
        if not cleaned:
            return fallback_now
        if cleaned.isdigit():
            numeric = int(cleaned)
            return numeric // 1000 if numeric >= _MILLISECOND_THRESHOLD else numeric
        parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return int(parsed.timestamp())
    raise ValueError(f"Unsupported datePaid value: {raw_value!r}")


def _extract_event_and_payload(verified: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    event_type = str(verified.get("type") or verified.get("event") or "")
    data = verified.get("data")
    if (
        isinstance(data, dict)
        and "transactionId" not in verified
        and "numRef" not in verified
    ):
        return event_type, data
    return event_type, verified


def _lookup_charge(repo: ChargeRepository, payload: dict[str, Any], tx_id: str) -> dict[str, Any] | None:
    """Lookup charge in strict spec order: externalMetadata -> codiQrId -> providerTxId -> numRef."""
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        ext_meta = metadata.get("externalMetadata")
        if isinstance(ext_meta, dict) and ext_meta.get("chargeId"):
            charge = repo.get_charge_by_id(str(ext_meta["chargeId"]))
            if charge is not None:
                return charge

    codi_qr_id = payload.get("codiQrId")
    if codi_qr_id:
        charge = repo.get_charge_by_codi_qr_id(str(codi_qr_id))
        if charge is not None:
            return charge

    if tx_id:
        charge = repo.get_charge_by_provider_tx_id(tx_id)
        if charge is not None:
            return charge

    raw_num_ref = payload.get("numRef")
    if raw_num_ref is not None and str(raw_num_ref).strip():
        charge = repo.get_charge_by_num_ref(str(raw_num_ref).strip())
        if charge is not None:
            return charge

    return None


def send_signed_callback(
    callback_url: str,
    payload: dict[str, Any],
    callback_hmac_secret: str,
    timestamp: int | None = None,
    timeout: int = 10,
) -> tuple[bool, str]:
    """POST an HMAC-SHA256 signed JSON callback to the WooCommerce callback URL."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    raw_body = json.dumps(payload, separators=(",", ":"))
    signature = sign_callback_payload(raw_body, ts, callback_hmac_secret)
    req = urllib.request.Request(
        callback_url,
        data=raw_body.encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Codi-Timestamp": str(ts),
            "X-Codi-Signature": signature,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            resp_body = resp.read().decode("utf-8", errors="replace")
            if 200 <= int(status) < 300:
                return True, f"HTTP {status}"
            return False, f"HTTP {status}: {resp_body}"
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            if exc.fp is not None:
                try:
                    detail = exc.fp.read().decode("utf-8", errors="replace")
                except Exception:
                    detail = ""
        finally:
            exc.close()
        return False, f"HTTP {exc.code}: {detail or exc.reason}"
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        return False, str(exc)


def _deliver_callback(
    *,
    repo: ChargeRepository,
    charge: dict[str, Any],
    callback_sender: Callable[[str, dict[str, Any], str], tuple[bool, str]],
    callback_hmac_secret: str,
    event_name: str,
    status_value: str,
    reason: str | None,
    tx_id: str,
    actual_cents: int,
    payload_num_ref: Any,
    date_paid: int,
) -> None:
    amount_float = float(Decimal(actual_cents) / Decimal(100))
    num_ref_str = str(payload_num_ref if payload_num_ref is not None else charge["numRef"])
    callback_payload = {
        "event": event_name,
        "chargeId": charge["chargeId"],
        "orderId": charge["orderId"],
        "status": status_value,
        "reason": reason,
        "transactionId": tx_id,
        "amount": amount_float,
        "numRef": num_ref_str,
        "datePaid": date_paid,
    }
    ok, detail = callback_sender(charge["callbackUrl"], callback_payload, callback_hmac_secret)
    repo.record_callback_result(charge["chargeId"], ok, detail)


def _handle_duplicate_payment_on_paid(
    *,
    repo: ChargeRepository,
    charge: dict[str, Any],
    callback_sender: Callable[[str, dict[str, Any], str], tuple[bool, str]],
    callback_hmac_secret: str,
    tx_id: str,
    actual_cents: int,
    payload_num_ref: Any,
    date_paid: int,
) -> dict[str, Any]:
    charge_id = charge["chargeId"]
    repo.append_anomaly(
        charge_id,
        {
            "reason": "DUPLICATE_PAYMENT_ON_QR",
            "transactionId": tx_id,
            "amountCents": actual_cents,
            "paidAt": date_paid,
        },
    )
    _deliver_callback(
        repo=repo,
        charge=charge,
        callback_sender=callback_sender,
        callback_hmac_secret=callback_hmac_secret,
        event_name="DUPLICATE_PAYMENT_ON_QR",
        status_value="PAID",
        reason="DUPLICATE_PAYMENT_ON_QR",
        tx_id=tx_id,
        actual_cents=actual_cents,
        payload_num_ref=payload_num_ref,
        date_paid=date_paid,
    )
    return json_response(
        200,
        {
            "status": "PAID",
            "event": "DUPLICATE_PAYMENT_ON_QR",
            "chargeId": charge_id,
        },
    )


def handle_pey_webhook(
    event: dict[str, Any],
    *,
    repo: ChargeRepository,
    webhook_secret: str,
    callback_hmac_secret: str,
    callback_sender: Callable[[str, dict[str, Any], str], tuple[bool, str]] = send_signed_callback,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Verify Standard Webhooks signature, deduplicate, reconcile charge, and notify merchant."""
    try:
        raw_body = extract_raw_body(event)
    except ValueError as exc:
        return json_response(400, {"error": str(exc)})

    try:
        verified = verify_pey_webhook(raw_body, event.get("headers"), webhook_secret)
    except ValueError as exc:
        msg = str(exc)
        if "Invalid webhook secret" in msg:
            return json_response(500, {"error": msg})
        if "Malformed webhook JSON" in msg or "must be a JSON object" in msg:
            return json_response(400, {"error": msg})
        return json_response(401, {"error": msg})

    event_type, payload = _extract_event_and_payload(verified)
    if event_type not in PAYMENT_EVENT_TYPES:
        return json_response(200, {"ignored": True, "type": event_type})

    webhook_id = normalize_headers(event.get("headers")).get("webhook-id", "").strip()
    if not webhook_id:
        return json_response(401, {"error": "Missing webhook-id header"})

    if not repo.record_webhook_if_new(webhook_id, event_type):
        return json_response(200, {"status": "duplicate_webhook"})

    tx_id = str(payload.get("transactionId") or "").strip()
    if not tx_id:
        return json_response(400, {"error": "Missing transactionId in payment webhook"})

    try:
        actual_cents = mxn_to_cents(payload.get("amount"))
        raw_date_paid = (
            payload.get("datePaid")
            if payload.get("datePaid") is not None
            else payload.get("paidAt")
        )
        date_paid = _parse_date_paid(raw_date_paid, int(now_fn()))
    except (ValueError, TypeError) as exc:
        return json_response(400, {"error": str(exc)})

    if not repo.record_transaction_if_new(tx_id, webhook_id):
        return json_response(200, {"status": "duplicate_transaction"})

    charge = _lookup_charge(repo, payload, tx_id)
    if charge is None:
        repo.record_orphan_event(tx_id, webhook_id, event_type, payload)
        return json_response(
            200,
            {"status": "CHARGE_NOT_FOUND", "orphan": True, "transactionId": tx_id},
        )

    charge_id = charge["chargeId"]
    payload_num_ref = payload.get("numRef")

    # 1. Already PAID -> preserve PAID, append anomaly, alert merchant
    if charge.get("status") == "PAID":
        return _handle_duplicate_payment_on_paid(
            repo=repo,
            charge=charge,
            callback_sender=callback_sender,
            callback_hmac_secret=callback_hmac_secret,
            tx_id=tx_id,
            actual_cents=actual_cents,
            payload_num_ref=payload_num_ref,
            date_paid=date_paid,
        )

    # 2-4. Amount, reference, and expiration+grace checks
    review_reason: str | None = None
    if actual_cents != int(charge["expectedAmountCents"]):
        review_reason = "AMOUNT_MISMATCH"
    elif str(payload_num_ref if payload_num_ref is not None else "") != str(charge["numRef"]):
        review_reason = "REFERENCE_MISMATCH"
    elif date_paid > int(charge["expiresAt"]) + GRACE_WINDOW_SECONDS:
        review_reason = "PAID_AFTER_EXPIRATION"

    if review_reason is not None:
        updated = repo.mark_review_required(charge_id, review_reason, tx_id, date_paid)
        if not updated:
            refetched = repo.get_charge_by_id(charge_id)
            if refetched is not None and refetched.get("status") == "PAID":
                return _handle_duplicate_payment_on_paid(
                    repo=repo,
                    charge=refetched,
                    callback_sender=callback_sender,
                    callback_hmac_secret=callback_hmac_secret,
                    tx_id=tx_id,
                    actual_cents=actual_cents,
                    payload_num_ref=payload_num_ref,
                    date_paid=date_paid,
                )
        _deliver_callback(
            repo=repo,
            charge=charge,
            callback_sender=callback_sender,
            callback_hmac_secret=callback_hmac_secret,
            event_name="REVIEW_REQUIRED",
            status_value="REVIEW_REQUIRED",
            reason=review_reason,
            tx_id=tx_id,
            actual_cents=actual_cents,
            payload_num_ref=payload_num_ref,
            date_paid=date_paid,
        )
        return json_response(
            200,
            {"status": "REVIEW_REQUIRED", "reason": review_reason, "chargeId": charge_id},
        )

    # 5. Conditional transition PENDING -> PAID
    if repo.mark_paid_if_pending(charge_id, tx_id, date_paid):
        _deliver_callback(
            repo=repo,
            charge=charge,
            callback_sender=callback_sender,
            callback_hmac_secret=callback_hmac_secret,
            event_name="PAID",
            status_value="PAID",
            reason=None,
            tx_id=tx_id,
            actual_cents=actual_cents,
            payload_num_ref=payload_num_ref,
            date_paid=date_paid,
        )
        return json_response(200, {"status": "PAID", "chargeId": charge_id})

    # Conditional update failed due to concurrent update: re-fetch and reconcile
    refetched = repo.get_charge_by_id(charge_id)
    if refetched is not None and refetched.get("status") == "PAID":
        return _handle_duplicate_payment_on_paid(
            repo=repo,
            charge=refetched,
            callback_sender=callback_sender,
            callback_hmac_secret=callback_hmac_secret,
            tx_id=tx_id,
            actual_cents=actual_cents,
            payload_num_ref=payload_num_ref,
            date_paid=date_paid,
        )

    current_status = refetched.get("status", "UNKNOWN") if refetched else "UNKNOWN"
    return json_response(200, {"status": current_status, "chargeId": charge_id})


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """AWS Lambda entrypoint for POST /webhooks/pey."""
    webhook_secret = secrets_loader.get_secret(secrets_loader.PEY_WEBHOOK_SECRET)
    callback_hmac_secret = secrets_loader.get_secret(secrets_loader.CALLBACK_HMAC_SECRET)
    repo = ChargeRepository()
    return handle_pey_webhook(
        event,
        repo=repo,
        webhook_secret=webhook_secret,
        callback_hmac_secret=callback_hmac_secret,
    )
