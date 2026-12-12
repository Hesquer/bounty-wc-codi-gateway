"""AWS Lambda handler for POST /charges."""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Callable

import secrets_loader
from codi_core import (
    PeyApiClient,
    PeyApiError,
    extract_raw_body,
    generate_num_ref,
    is_gateway_authorized,
    json_response,
    validate_charge_request,
)
from storage import ChargeRepository


def handle_create_charge(
    event: dict[str, Any],
    *,
    repo: ChargeRepository,
    pey_client: PeyApiClient,
    gateway_token: str,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Validate auth and payload, create a Pey CoDi QR/PN charge, and store in DynamoDB."""
    if not is_gateway_authorized(event, gateway_token):
        return json_response(401, {"error": "Unauthorized"})

    try:
        raw_body = extract_raw_body(event)
        parsed = json.loads(raw_body) if raw_body else None
        validated = validate_charge_request(parsed)
    except (ValueError, json.JSONDecodeError, TypeError) as exc:
        return json_response(400, {"error": str(exc)})

    charge_id = str(uuid.uuid4())
    num_ref = generate_num_ref(validated["orderId"], entropy=charge_id)
    now = int(now_fn())
    expires_at = now + validated["expiration"]

    caller_meta = validated.get("metadata") or {}
    pey_metadata = {
        **caller_meta,
        "chargeId": charge_id,
        "orderId": validated["orderId"],
    }

    try:
        if validated["mode"] == "qr":
            pey_resp = pey_client.create_qr(
                amount=validated["amount"],
                concept=validated["concept"],
                expiration=validated["expiration"],
                num_ref=num_ref,
                metadata=pey_metadata,
            )
        else:
            pey_resp = pey_client.create_push_notification(
                amount=validated["amount"],
                phone_number=validated["phoneNumber"],
                concept=validated["concept"],
                expiration=validated["expiration"],
                num_ref=num_ref,
                metadata=pey_metadata,
            )
    except PeyApiError as exc:
        return json_response(
            502,
            {"error": str(exc), "upstreamStatus": exc.status_code},
        )

    charge_item: dict[str, Any] = {
        "chargeId": charge_id,
        "orderId": validated["orderId"],
        "mode": validated["mode"],
        "status": "PENDING",
        "amount": validated["amount"],
        "expectedAmountCents": validated["expectedAmountCents"],
        "concept": validated["concept"],
        "numRef": num_ref,
        "expiration": validated["expiration"],
        "callbackUrl": validated["callbackUrl"],
        "createdAt": now,
        "expiresAt": expires_at,
        "anomalies": [],
    }
    if validated.get("phoneNumber"):
        charge_item["phoneNumber"] = validated["phoneNumber"]
    if "metadata" in validated:
        charge_item["metadata"] = validated["metadata"]

    if validated["mode"] == "qr":
        codi_qr_id = pey_resp.get("id") or pey_resp.get("codiQrId")
        if not codi_qr_id:
            return json_response(502, {"error": "Pey API response missing QR identifier"})
        charge_item["codiQrId"] = str(codi_qr_id)
        if pey_resp.get("qrString") is not None:
            charge_item["qrString"] = pey_resp["qrString"]
        if pey_resp.get("qrImage") is not None:
            charge_item["qrImage"] = pey_resp["qrImage"]
    else:
        provider_tx_id = pey_resp.get("transactionId") or pey_resp.get("providerTxId")
        if not provider_tx_id:
            return json_response(502, {"error": "Pey API response missing transactionId"})
        charge_item["providerTxId"] = str(provider_tx_id)
        if pey_resp.get("codiId") is not None:
            charge_item["codiId"] = str(pey_resp["codiId"])

    saved = repo.create_charge(charge_item)
    response_body = {
        k: v
        for k, v in saved.items()
        if k != "callbackUrl"
    }
    return json_response(201, response_body)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """AWS Lambda entrypoint for POST /charges."""
    gateway_token = secrets_loader.get_secret(secrets_loader.GATEWAY_API_TOKEN)
    pey_api_key = secrets_loader.get_secret(secrets_loader.PEY_API_KEY)
    base_url = os.environ.get("PEY_API_BASE_URL", "https://api.pey.mx")

    repo = ChargeRepository()
    pey_client = PeyApiClient(api_key=pey_api_key, base_url=base_url)
    return handle_create_charge(
        event,
        repo=repo,
        pey_client=pey_client,
        gateway_token=gateway_token,
    )
