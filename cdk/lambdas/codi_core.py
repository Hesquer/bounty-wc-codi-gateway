"""Pure domain helpers and Pey API client for the WooCommerce CoDi gateway."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from standardwebhooks.webhooks import EmptyWebhookSecretError, Webhook, WebhookVerificationError

_MAX_AMOUNT_MXN = Decimal("1000000")
_MAX_AMOUNT_CENTS = 100_000_000
_MIN_EXPIRATION_SECONDS = 360
_DEFAULT_EXPIRATION_SECONDS = 600
GRACE_WINDOW_SECONDS = 60
_MAX_CONCEPT_LENGTH = 40
_MAX_NUM_REF = 9_999_999

_DIGITS_RE = re.compile(r"[0-9]+")
_PHONE_RE = re.compile(r"[0-9]{10}")


class PeyApiError(Exception):
    """Raised when the Pey CoDi API returns an HTTP error or fails at transport level."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(f"Pey API error ({status_code}): {message}")


def _parse_positive_decimal(amount: int | float | str | Decimal) -> Decimal:
    """Parse an MXN amount into a finite, strictly positive Decimal."""
    if isinstance(amount, bool) or not isinstance(amount, (int, float, str, Decimal)):
        raise ValueError("amount must be a positive number or numeric string")

    if isinstance(amount, float) and not math.isfinite(amount):
        raise ValueError("amount must be finite")

    raw = amount.strip() if isinstance(amount, str) else str(amount)
    if not raw:
        raise ValueError("amount must not be empty")

    try:
        dec = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid amount: {amount!r}") from exc

    if not dec.is_finite() or dec <= 0:
        raise ValueError("amount must be greater than 0")

    return dec


def mxn_to_cents(amount: int | float | str | Decimal) -> int:
    """Convert an MXN decimal amount to positive integer centavos without float drift."""
    dec = _parse_positive_decimal(amount)
    cents = int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if cents <= 0:
        raise ValueError("amount must be at least 0.01 MXN")
    return cents


def generate_num_ref(order_id: str, entropy: str | None = None) -> str:
    """Generate a Banxico-compliant 1-to-7 digit non-zero numeric reference."""
    if not isinstance(order_id, str) or not order_id.strip():
        raise ValueError("order_id must be a non-empty string")

    cleaned = order_id.strip()
    if entropy is None and _DIGITS_RE.fullmatch(cleaned):
        numeric = int(cleaned)
        if 1 <= numeric <= _MAX_NUM_REF:
            return str(numeric)

    seed = f"{cleaned}:{entropy}" if entropy is not None else cleaned
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    num = (int.from_bytes(digest[:8], "big") % _MAX_NUM_REF) + 1
    return str(num)


def _normalize_concept(raw_concept: Any, order_id: str) -> str:
    """Normalize and trim concept to at most 40 characters."""
    default_concept = f"Pedido {order_id}"
    if raw_concept is None:
        concept = default_concept
    elif not isinstance(raw_concept, str):
        raise ValueError("concept must be a string")
    else:
        concept = raw_concept.strip() or default_concept

    trimmed = concept[:_MAX_CONCEPT_LENGTH].strip()
    return trimmed or default_concept[:_MAX_CONCEPT_LENGTH]


def validate_charge_request(body: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize an incoming CoDi charge request payload."""
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")

    raw_order_id = body.get("orderId")
    if not isinstance(raw_order_id, str) or not raw_order_id.strip():
        raise ValueError("orderId must be a non-empty string")
    order_id = raw_order_id.strip()

    mode = body.get("mode")
    if mode not in ("qr", "pn"):
        raise ValueError("mode must be 'qr' or 'pn'")

    raw_amount = body.get("amount")
    dec_amount = _parse_positive_decimal(raw_amount)
    if dec_amount > _MAX_AMOUNT_MXN:
        raise ValueError("amount must be <= 1000000 MXN")
    expected_cents = mxn_to_cents(dec_amount)
    if expected_cents > _MAX_AMOUNT_CENTS:
        raise ValueError("amount must be <= 1000000 MXN")

    concept = _normalize_concept(body.get("concept"), order_id)

    raw_expiration = body.get("expiration")
    if raw_expiration is None:
        expiration = _DEFAULT_EXPIRATION_SECONDS
    elif isinstance(raw_expiration, bool) or not isinstance(raw_expiration, int):
        raise ValueError("expiration must be an integer >= 360")
    elif raw_expiration < _MIN_EXPIRATION_SECONDS:
        raise ValueError("expiration must be at least 360 seconds")
    else:
        expiration = raw_expiration

    phone_number: str | None = None
    if mode == "pn":
        raw_phone = body.get("phoneNumber")
        if not isinstance(raw_phone, str) or not _PHONE_RE.fullmatch(raw_phone):
            raise ValueError("phoneNumber must be a 10-digit numeric string when mode is 'pn'")
        phone_number = raw_phone

    callback_url = body.get("callbackUrl")
    if not isinstance(callback_url, str) or not callback_url.startswith("https://"):
        raise ValueError("callbackUrl must start with https://")
    parsed_url = urllib.parse.urlparse(callback_url)
    if not parsed_url.netloc or any(ch.isspace() for ch in callback_url):
        raise ValueError("callbackUrl must be a valid https:// URL")

    normalized: dict[str, Any] = {
        "orderId": order_id,
        "mode": mode,
        "amount": float(Decimal(expected_cents) / Decimal(100)),
        "expectedAmountCents": expected_cents,
        "concept": concept,
        "expiration": expiration,
        "phoneNumber": phone_number,
        "callbackUrl": callback_url,
    }

    if "metadata" in body and body["metadata"] is not None:
        if not isinstance(body["metadata"], dict):
            raise ValueError("metadata must be a JSON object")
        normalized["metadata"] = body["metadata"]

    return normalized


def normalize_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    """Return a copy of HTTP headers with all keys lowercased."""
    if headers is None:
        return {}
    if not isinstance(headers, dict):
        raise ValueError("headers must be a dict or None")
    return {
        str(k).lower(): str(v)
        for k, v in headers.items()
        if k is not None and v is not None
    }


def json_response(status_code: int, payload: dict[str, Any]) -> dict[str, Any]:
    """Build an API Gateway Lambda proxy JSON response."""
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(payload),
    }


def is_gateway_authorized(event: dict[str, Any], expected_token: str) -> bool:
    """Validate X-Gateway-Token case-insensitively with constant-time comparison."""
    headers = normalize_headers(event.get("headers"))
    token = headers.get("x-gateway-token", "")
    return bool(token and expected_token and hmac.compare_digest(token, expected_token))


def extract_raw_body(event: dict[str, Any]) -> str:
    """Extract the raw UTF-8 request body from an API Gateway Lambda proxy event."""
    if not isinstance(event, dict):
        raise ValueError("event must be a dict")

    body = event.get("body")
    if body is None:
        return ""
    if not isinstance(body, str):
        raise ValueError("event body must be a string")

    if event.get("isBase64Encoded"):
        try:
            decoded = base64.b64decode(body, validate=True)
            return decoded.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise ValueError(f"Invalid base64-encoded event body: {exc}") from exc

    return body


def verify_pey_webhook(
    raw_body: str,
    headers: dict[str, Any] | None,
    webhook_secret: str,
) -> dict[str, Any]:
    """Verify a Standard Webhooks signed Pey payload and return its parsed JSON object."""
    if not isinstance(raw_body, str):
        raise ValueError("raw_body must be a string")
    if not isinstance(webhook_secret, str) or not webhook_secret:
        raise ValueError("webhook_secret must be a non-empty string")

    normalized_headers = normalize_headers(headers)

    try:
        webhook = Webhook(webhook_secret)
    except (EmptyWebhookSecretError, binascii.Error, ValueError, RuntimeError, TypeError) as exc:
        raise ValueError(f"Invalid webhook secret: {exc}") from exc

    try:
        parsed = webhook.verify(raw_body, normalized_headers, json_parse=True)
    except WebhookVerificationError as exc:
        raise ValueError(f"Invalid webhook signature: {exc}") from exc
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
        raise ValueError(f"Malformed webhook JSON payload: {exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("Webhook payload must be a JSON object")

    return parsed


def sign_callback_payload(raw_body: str, timestamp: int, secret: str) -> str:
    """Compute 'sha256=<hex>' HMAC-SHA256 signature over '{timestamp}.{raw_body}'."""
    if not isinstance(raw_body, str):
        raise ValueError("raw_body must be a string")
    if isinstance(timestamp, bool) or not isinstance(timestamp, int):
        raise ValueError("timestamp must be an integer")
    if not isinstance(secret, str) or not secret:
        raise ValueError("secret must be a non-empty string")

    message = f"{timestamp}.{raw_body}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class PeyApiClient:
    """Minimal stdlib HTTP client for the Pey CoDi API."""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.pey.mx",
        timeout: int = 12,
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("api_key must be a non-empty string")
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url must be a non-empty string")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("timeout must be a positive number")

        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Send a JSON POST request to Pey and decode the JSON object response."""
        url = f"{self.base_url}{path}"
        body_bytes = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", None)
                if status is None:
                    status = resp.getcode()
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                if exc.fp is not None:
                    try:
                        detail = exc.read().decode("utf-8", errors="replace")
                    except Exception:
                        detail = ""
            finally:
                exc.close()
            raise PeyApiError(exc.code, detail or str(exc.reason)) from exc
        except urllib.error.URLError as exc:
            raise PeyApiError(0, str(exc.reason)) from exc
        except (TimeoutError, OSError) as exc:
            raise PeyApiError(0, str(exc)) from exc

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PeyApiError(int(status or 0), f"Invalid JSON response from Pey API: {exc}") from exc

        if not isinstance(parsed, dict):
            raise PeyApiError(int(status or 0), "Pey API response must be a JSON object")

        return parsed

    def create_qr(
        self,
        amount: float,
        concept: str,
        expiration: int,
        num_ref: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a CoDi QR charge via POST /codi/qr."""
        payload = {
            "amount": amount,
            "concept": concept,
            "expiration": expiration,
            "numRef": num_ref,
            "generateImage": True,
            "metadata": metadata if metadata is not None else {},
        }
        return self._post("/codi/qr", payload)

    def create_push_notification(
        self,
        amount: float,
        phone_number: str,
        concept: str,
        expiration: int,
        num_ref: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a CoDi push notification charge via POST /codi/pn."""
        payload = {
            "amount": amount,
            "phoneNumber": phone_number,
            "concept": concept,
            "expiration": expiration,
            "numRef": num_ref,
            "metadata": metadata if metadata is not None else {},
        }
        return self._post("/codi/pn", payload)
