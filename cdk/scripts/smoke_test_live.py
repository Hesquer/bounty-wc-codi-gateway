#!/usr/bin/env python3
"""Live end-to-end smoke test CLI for the CoDi payment gateway (QR and Push Notification)."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_TERMINAL_STATUSES = frozenset({"PAID", "REVIEW_REQUIRED", "EXPIRED"})
_PHONE_RE = re.compile(r"^[0-9]{10}$")


def _http_json(
    url: str,
    *,
    method: str,
    token: str,
    payload: dict[str, Any] | None = None,
    timeout: int = 20,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "X-Gateway-Token": token,
        "Accept": "application/json",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raw_err = ""
        try:
            if exc.fp is not None:
                raw_err = exc.fp.read().decode("utf-8", errors="replace")
        finally:
            exc.close()
        raise RuntimeError(f"{method} {url} failed with HTTP {exc.code}: {raw_err or exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{method} {url} transport error: {exc.reason}") from exc

    parsed = json.loads(raw) if raw else {}
    if not isinstance(parsed, dict):
        raise RuntimeError(f"Expected JSON object from {method} {url}, got {type(parsed).__name__}")
    return int(status), parsed


def _save_qr_image(qr_image: str, output_path: Path) -> Path:
    """Decode base64 or data-URI PNG string and write to output_path."""
    encoded = qr_image.strip()
    if encoded.startswith("data:") and "," in encoded:
        encoded = encoded.split(",", 1)[1]
    raw_bytes = base64.b64decode(encoded)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(raw_bytes)
    return output_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create a live CoDi charge (QR or PN) and poll until PAID, REVIEW_REQUIRED, or EXPIRED."
    )
    parser.add_argument(
        "--api-url",
        default=os.environ.get("CODI_API_URL", ""),
        help="Gateway API base URL (or set CODI_API_URL)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("GATEWAY_API_TOKEN", ""),
        help="X-Gateway-Token secret (or set GATEWAY_API_TOKEN)",
    )
    parser.add_argument(
        "--mode",
        choices=("qr", "pn"),
        default="qr",
        help="CoDi charge mode: 'qr' or 'pn' (default: qr)",
    )
    parser.add_argument(
        "--amount",
        type=float,
        default=0.01,
        help="Charge amount in MXN (default: 0.01)",
    )
    parser.add_argument(
        "--phone",
        default=None,
        help="10-digit customer phone number (required when --mode pn)",
    )
    parser.add_argument(
        "--order-id",
        default=None,
        help="Optional orderId (defaults to smoke-<epoch>)",
    )
    parser.add_argument(
        "--concept",
        default=None,
        help="Optional payment concept (max 40 chars)",
    )
    parser.add_argument(
        "--expiration",
        type=int,
        default=600,
        help="Expiration in seconds >= 360 (default: 600)",
    )
    parser.add_argument(
        "--callback-url",
        default="https://example.com/codi-callback",
        help="HTTPS callbackUrl passed to POST /charges",
    )
    parser.add_argument(
        "--qr-output",
        type=Path,
        default=Path("/tmp/codi-test-qr.png"),
        help="Output path for decoded QR PNG image (default: /tmp/codi-test-qr.png)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=2.5,
        help="Polling interval in seconds (default: 2.5)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=700,
        help="Max seconds to poll before timing out (default: 700)",
    )
    parser.add_argument(
        "--no-poll",
        action="store_true",
        help="Create the charge and exit without polling GET /charges/{chargeId}",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    api_url = (args.api_url or "").strip().rstrip("/")
    if not api_url.startswith(("https://", "http://")):
        print("Error: --api-url (or CODI_API_URL) must be a valid http(s) URL.", file=sys.stderr)
        return 2
    if not args.token:
        print("Error: --token (or GATEWAY_API_TOKEN) is required.", file=sys.stderr)
        return 2
    if args.mode == "pn" and (not args.phone or not _PHONE_RE.fullmatch(args.phone)):
        print("Error: --phone must be a 10-digit number when --mode pn.", file=sys.stderr)
        return 2
    if args.expiration < 360:
        print("Error: --expiration must be >= 360 seconds.", file=sys.stderr)
        return 2
    if not args.callback_url.startswith("https://"):
        print("Error: --callback-url must start with https://.", file=sys.stderr)
        return 2

    order_id = args.order_id or f"smoke-{int(time.time())}"
    concept = (args.concept or f"Smoke test {order_id}")[:40]

    body: dict[str, Any] = {
        "orderId": order_id,
        "mode": args.mode,
        "amount": round(float(args.amount), 2),
        "concept": concept,
        "expiration": args.expiration,
        "callbackUrl": args.callback_url,
    }
    if args.mode == "pn":
        body["phoneNumber"] = args.phone

    print(f"Creating {args.mode.upper()} charge for orderId={order_id} amount={body['amount']} MXN...")
    status_code, created = _http_json(
        f"{api_url}/charges",
        method="POST",
        token=args.token,
        payload=body,
    )

    charge_id = created.get("chargeId", "")
    num_ref = created.get("numRef", "")
    print(f"HTTP {status_code} | chargeId={charge_id} | numRef={num_ref} | status={created.get('status')}")
    if created.get("codiQrId"):
        print(f"codiQrId={created['codiQrId']}")
    if created.get("providerTxId"):
        print(f"providerTxId={created['providerTxId']}")
    if created.get("expiresAt"):
        print(f"expiresAt={created['expiresAt']}")

    if args.mode == "qr" and created.get("qrImage"):
        saved = _save_qr_image(str(created["qrImage"]), args.qr_output)
        print(f"Saved CoDi QR PNG to {saved}")
    elif args.mode == "qr" and created.get("qrString"):
        print(f"qrString={created['qrString']}")

    if args.no_poll:
        return 0

    if not charge_id:
        print("Error: POST /charges response missing chargeId.", file=sys.stderr)
        return 1

    print(f"Polling {api_url}/charges/{charge_id} every {args.poll_interval}s (timeout {args.timeout}s)...")
    deadline = time.monotonic() + args.timeout
    last_status: str | None = None

    while time.monotonic() < deadline:
        _, polled = _http_json(
            f"{api_url}/charges/{charge_id}",
            method="GET",
            token=args.token,
        )
        cur_status = str(polled.get("status", "UNKNOWN"))
        if cur_status != last_status:
            print(f"[{time.strftime('%H:%M:%S')}] status -> {cur_status}")
            last_status = cur_status

        if cur_status in _TERMINAL_STATUSES:
            print(json.dumps(polled, indent=2, sort_keys=True))
            return 0 if cur_status == "PAID" else 1

        time.sleep(args.poll_interval)

    print(f"Timed out after {args.timeout}s waiting for terminal status.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
