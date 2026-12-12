"""AWS Lambda handler for GET /charges/{chargeId}."""

from __future__ import annotations

import time
import urllib.parse
from typing import Any, Callable

import secrets_loader
from codi_core import GRACE_WINDOW_SECONDS, is_gateway_authorized, json_response
from storage import ChargeRepository


def _extract_charge_id(event: dict[str, Any]) -> str:
    path_params = event.get("pathParameters")
    if isinstance(path_params, dict) and path_params.get("chargeId"):
        return urllib.parse.unquote(str(path_params["chargeId"])).strip()

    raw_path = event.get("rawPath") or event.get("path") or ""
    if isinstance(raw_path, str) and "/charges/" in raw_path:
        segment = raw_path.rstrip("/").rsplit("/", 1)[-1]
        return urllib.parse.unquote(segment).strip()
    return ""


def handle_get_charge(
    event: dict[str, Any],
    *,
    repo: ChargeRepository,
    gateway_token: str,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Fetch charge status and compute EXPIRED dynamically past the 60s grace window."""
    if not is_gateway_authorized(event, gateway_token):
        return json_response(401, {"error": "Unauthorized"})

    charge_id = _extract_charge_id(event)
    if not charge_id:
        return json_response(400, {"error": "Missing chargeId path parameter"})

    charge = repo.get_charge_by_id(charge_id)
    if charge is None:
        return json_response(404, {"error": "Charge not found"})

    effective_status = charge["status"]
    if effective_status == "PENDING" and int(now_fn()) > int(charge["expiresAt"]) + GRACE_WINDOW_SECONDS:
        effective_status = "EXPIRED"

    response_payload = {
        k: v
        for k, v in charge.items()
        if k != "callbackUrl"
    }
    response_payload["status"] = effective_status
    return json_response(200, response_payload)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """AWS Lambda entrypoint for GET /charges/{chargeId}."""
    gateway_token = secrets_loader.get_secret(secrets_loader.GATEWAY_API_TOKEN)
    repo = ChargeRepository()
    return handle_get_charge(
        event,
        repo=repo,
        gateway_token=gateway_token,
    )
