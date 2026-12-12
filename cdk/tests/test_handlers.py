"""TDD test suite for DynamoDB storage, SSM secrets loader, and Lambda handlers."""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import http.client
import io
import json
import urllib.error
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from standardwebhooks.webhooks import Webhook

import create_charge
import get_charge
import pey_webhook
import secrets_loader
import storage
from codi_core import PeyApiClient, PeyApiError


GATEWAY_TOKEN = "gw_tok_test_123456"
PEY_API_KEY = "pey_live_test_key"
WEBHOOK_SECRET = "whsec_" + base64.b64encode(b"super-secret-pey-webhook-key-32b").decode("ascii")
CALLBACK_SECRET = "cb_hmac_secret_test_987"
CALLBACK_URL = "https://shop.example.com/wc-api/codi_callback"
FIXED_NOW = 1_765_574_400


class _FakeHttpResponse:
    def __init__(self, status: int, body: dict[str, Any] | str = "") -> None:
        self.status = status
        if isinstance(body, str):
            self._raw = body.encode("utf-8")
        else:
            self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        return False


class _FakePeyClient:
    def __init__(self, qr_response: dict[str, Any] | None = None, pn_response: dict[str, Any] | None = None, error: PeyApiError | None = None) -> None:
        self.qr_response = qr_response or {
            "id": "codi_qr_001",
            "qrString": "000201010212...",
            "qrImage": "data:image/png;base64,iVBORw0KGgo=",
        }
        self.pn_response = pn_response or {
            "transactionId": "txn_pn_001",
            "codiId": "codi_pn_001",
        }
        self.error = error
        self.qr_calls: list[dict[str, Any]] = []
        self.pn_calls: list[dict[str, Any]] = []

    def create_qr(
        self,
        amount: float,
        concept: str,
        expiration: int,
        num_ref: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.qr_calls.append(
            {
                "amount": amount,
                "concept": concept,
                "expiration": expiration,
                "num_ref": num_ref,
                "metadata": metadata,
            }
        )
        if self.error is not None:
            raise self.error
        return copy.deepcopy(self.qr_response)

    def create_push_notification(
        self,
        amount: float,
        phone_number: str,
        concept: str,
        expiration: int,
        num_ref: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.pn_calls.append(
            {
                "amount": amount,
                "phone_number": phone_number,
                "concept": concept,
                "expiration": expiration,
                "num_ref": num_ref,
                "metadata": metadata,
            }
        )
        if self.error is not None:
            raise self.error
        return copy.deepcopy(self.pn_response)


class FakeChargeRepository:
    """In-memory double matching storage.ChargeRepository's exact contract."""

    def __init__(self, now: int = FIXED_NOW) -> None:
        self.charges: dict[str, dict[str, Any]] = {}
        self.events: dict[str, dict[str, Any]] = {}
        self.now = now
        self.mutation_count = 0

    def create_charge(self, charge: dict[str, Any]) -> dict[str, Any]:
        charge_id = charge["chargeId"]
        if charge_id in self.charges:
            raise ValueError(f"Duplicate chargeId: {charge_id}")
        stored = copy.deepcopy({k: v for k, v in charge.items() if v is not None})
        self.charges[charge_id] = stored
        self.mutation_count += 1
        return copy.deepcopy(stored)

    def get_charge_by_id(self, charge_id: str) -> dict[str, Any] | None:
        item = self.charges.get(charge_id)
        return copy.deepcopy(item) if item is not None else None

    def get_charge_by_codi_qr_id(self, codi_qr_id: str) -> dict[str, Any] | None:
        for item in self.charges.values():
            if item.get("codiQrId") == codi_qr_id:
                return copy.deepcopy(item)
        return None

    def get_charge_by_provider_tx_id(self, provider_tx_id: str) -> dict[str, Any] | None:
        for item in self.charges.values():
            if item.get("providerTxId") == provider_tx_id:
                return copy.deepcopy(item)
        return None

    def get_charge_by_num_ref(self, num_ref: str) -> dict[str, Any] | None:
        matches = [
            copy.deepcopy(item)
            for item in self.charges.values()
            if str(item.get("numRef")) == str(num_ref)
        ]
        if not matches:
            return None
        matches.sort(key=lambda c: (c.get("status") == "PENDING", c.get("createdAt", 0)), reverse=True)
        return matches[0]

    def record_webhook_if_new(self, webhook_id: str, event_type: str) -> bool:
        key = f"wh#{webhook_id}"
        if key in self.events:
            return False
        self.events[key] = {
            "eventKey": key,
            "webhookId": webhook_id,
            "eventType": event_type,
            "createdAt": self.now,
        }
        self.mutation_count += 1
        return True

    def record_transaction_if_new(self, transaction_id: str, webhook_id: str) -> bool:
        key = f"tx#{transaction_id}"
        if key in self.events:
            return False
        self.events[key] = {
            "eventKey": key,
            "transactionId": transaction_id,
            "webhookId": webhook_id,
            "createdAt": self.now,
        }
        self.mutation_count += 1
        return True

    def record_orphan_event(
        self,
        transaction_id: str,
        webhook_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        key = f"orphan#{transaction_id}"
        self.events[key] = {
            "eventKey": key,
            "status": "CHARGE_NOT_FOUND",
            "transactionId": transaction_id,
            "webhookId": webhook_id,
            "eventType": event_type,
            "payload": copy.deepcopy(payload),
            "createdAt": self.now,
        }
        self.mutation_count += 1

    def mark_paid_if_pending(self, charge_id: str, tx_id: str, date_paid: int) -> bool:
        item = self.charges.get(charge_id)
        if item is None or item.get("status") != "PENDING":
            return False
        item["status"] = "PAID"
        item["transactionId"] = tx_id
        item["datePaid"] = int(date_paid)
        item["updatedAt"] = self.now
        if "providerTxId" not in item:
            item["providerTxId"] = tx_id
        self.mutation_count += 1
        return True

    def mark_review_required(
        self,
        charge_id: str,
        reason: str,
        tx_id: str,
        date_paid: int,
    ) -> bool:
        item = self.charges.get(charge_id)
        if item is None or item.get("status") == "PAID":
            return False
        item["status"] = "REVIEW_REQUIRED"
        item["reviewReason"] = reason
        item["transactionId"] = tx_id
        item["datePaid"] = int(date_paid)
        item["updatedAt"] = self.now
        self.mutation_count += 1
        return True

    def append_anomaly(self, charge_id: str, anomaly: dict[str, Any]) -> None:
        item = self.charges.get(charge_id)
        if item is None:
            raise ValueError(f"Missing charge {charge_id}")
        item.setdefault("anomalies", []).append(copy.deepcopy(anomaly))
        item["updatedAt"] = self.now
        self.mutation_count += 1

    def record_callback_result(self, charge_id: str, success: bool, detail: str) -> None:
        item = self.charges.get(charge_id)
        if item is None:
            raise ValueError(f"Missing charge {charge_id}")
        item["callbackDelivered"] = bool(success)
        item["callbackDetail"] = str(detail)
        item["callbackUpdatedAt"] = self.now
        self.mutation_count += 1


def _signed_webhook_event(
    payload: dict[str, Any],
    webhook_id: str = "msg_wh_001",
    secret: str = WEBHOOK_SECRET,
    timestamp: int | None = None,
    base64_encode: bool = False,
) -> dict[str, Any]:
    now_dt = datetime.now(tz=timezone.utc) if timestamp is None else datetime.fromtimestamp(timestamp, tz=timezone.utc)
    raw = json.dumps(payload, separators=(",", ":"))
    sig = Webhook(secret).sign(webhook_id, now_dt, raw)
    body = base64.b64encode(raw.encode("utf-8")).decode("ascii") if base64_encode else raw
    return {
        "headers": {
            "Webhook-Id": webhook_id,
            "Webhook-Timestamp": str(int(now_dt.timestamp())),
            "Webhook-Signature": sig,
            "Content-Type": "application/json",
        },
        "body": body,
        "isBase64Encoded": base64_encode,
    }


def _seed_qr_charge(repo: FakeChargeRepository, charge_id: str = "chg-qr-1", num_ref: str = "101") -> dict[str, Any]:
    return repo.create_charge(
        {
            "chargeId": charge_id,
            "orderId": "order-101",
            "mode": "qr",
            "status": "PENDING",
            "amount": 0.01,
            "expectedAmountCents": 1,
            "concept": "Pedido order-101",
            "numRef": num_ref,
            "expiration": 600,
            "callbackUrl": CALLBACK_URL,
            "createdAt": FIXED_NOW,
            "expiresAt": FIXED_NOW + 600,
            "codiQrId": "codi_qr_001",
            "qrString": "000201010212...",
            "qrImage": "data:image/png;base64,iVBORw0KGgo=",
            "anomalies": [],
        }
    )


def _seed_pn_charge(repo: FakeChargeRepository, charge_id: str = "chg-pn-1", num_ref: str = "202") -> dict[str, Any]:
    return repo.create_charge(
        {
            "chargeId": charge_id,
            "orderId": "order-202",
            "mode": "pn",
            "status": "PENDING",
            "amount": 0.01,
            "expectedAmountCents": 1,
            "concept": "Pedido order-202",
            "numRef": num_ref,
            "expiration": 600,
            "phoneNumber": "5512345678",
            "callbackUrl": CALLBACK_URL,
            "createdAt": FIXED_NOW,
            "expiresAt": FIXED_NOW + 600,
            "providerTxId": "txn_pn_001",
            "codiId": "codi_pn_001",
            "anomalies": [],
        }
    )


def _verify_callback_request(req: Any, secret: str = CALLBACK_SECRET) -> dict[str, Any]:
    headers = {k.lower(): v for k, v in req.header_items()}
    assert req.full_url == CALLBACK_URL
    assert req.get_method() == "POST"
    assert headers["content-type"] == "application/json"
    ts = int(headers["x-codi-timestamp"])
    raw_body = req.data.decode("utf-8")
    expected_digest = hmac.new(
        secret.encode("utf-8"),
        f"{ts}.{raw_body}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert headers["x-codi-signature"] == f"sha256={expected_digest}"
    return json.loads(raw_body)


# ---------------------------------------------------------------------------
# 1-3: create_charge tests
# ---------------------------------------------------------------------------


def test_create_charge_rejects_missing_or_wrong_token() -> None:
    repo = FakeChargeRepository()
    pey = _FakePeyClient()
    valid_body = json.dumps(
        {
            "orderId": "1001",
            "mode": "qr",
            "amount": 0.01,
            "callbackUrl": CALLBACK_URL,
        }
    )

    # Missing header
    resp_missing = create_charge.handle_create_charge(
        {"headers": {}, "body": valid_body, "isBase64Encoded": False},
        repo=repo,
        pey_client=pey,
        gateway_token=GATEWAY_TOKEN,
    )
    assert resp_missing["statusCode"] == 401

    # Wrong token
    resp_wrong = create_charge.handle_create_charge(
        {
            "headers": {"X-Gateway-Token": "wrong-token"},
            "body": valid_body,
            "isBase64Encoded": False,
        },
        repo=repo,
        pey_client=pey,
        gateway_token=GATEWAY_TOKEN,
    )
    assert resp_wrong["statusCode"] == 401
    assert repo.mutation_count == 0
    assert pey.qr_calls == []


def test_create_charge_qr_and_pn_persists_and_returns_201() -> None:
    repo = FakeChargeRepository(now=FIXED_NOW)
    pey = _FakePeyClient()

    # QR mode with mixed-case header
    qr_event = {
        "headers": {"x-gateway-token": GATEWAY_TOKEN},
        "body": json.dumps(
            {
                "orderId": "1001",
                "mode": "qr",
                "amount": 0.01,
                "concept": "Test QR 0.01",
                "callbackUrl": CALLBACK_URL,
            }
        ),
        "isBase64Encoded": False,
    }
    qr_resp = create_charge.handle_create_charge(
        qr_event,
        repo=repo,
        pey_client=pey,
        gateway_token=GATEWAY_TOKEN,
        now_fn=lambda: FIXED_NOW,
    )
    assert qr_resp["statusCode"] == 201
    qr_body = json.loads(qr_resp["body"])
    assert qr_body["status"] == "PENDING"
    assert qr_body["expectedAmountCents"] == 1
    assert qr_body["numRef"]
    assert qr_body["codiQrId"] == "codi_qr_001"
    assert qr_body["qrImage"] == "data:image/png;base64,iVBORw0KGgo="
    assert qr_body["expiresAt"] == FIXED_NOW + 600
    # externalMetadata contract passed to Pey contains chargeId & orderId
    assert pey.qr_calls[0]["metadata"]["chargeId"] == qr_body["chargeId"]
    assert pey.qr_calls[0]["metadata"]["orderId"] == "1001"

    stored_qr = repo.get_charge_by_id(qr_body["chargeId"])
    assert stored_qr is not None
    assert stored_qr["status"] == "PENDING"
    assert stored_qr["expectedAmountCents"] == 1
    assert stored_qr["codiQrId"] == "codi_qr_001"

    # PN mode
    pn_event = {
        "headers": {"X-Gateway-Token": GATEWAY_TOKEN},
        "body": json.dumps(
            {
                "orderId": "1002",
                "mode": "pn",
                "amount": "0.01",
                "phoneNumber": "5512345678",
                "callbackUrl": CALLBACK_URL,
            }
        ),
        "isBase64Encoded": False,
    }
    pn_resp = create_charge.handle_create_charge(
        pn_event,
        repo=repo,
        pey_client=pey,
        gateway_token=GATEWAY_TOKEN,
        now_fn=lambda: FIXED_NOW,
    )
    assert pn_resp["statusCode"] == 201
    pn_body = json.loads(pn_resp["body"])
    assert pn_body["status"] == "PENDING"
    assert pn_body["expectedAmountCents"] == 1
    assert pn_body["numRef"]
    assert pn_body["providerTxId"] == "txn_pn_001"
    assert pn_body["codiId"] == "codi_pn_001"
    assert pey.pn_calls[0]["metadata"]["chargeId"] == pn_body["chargeId"]

    stored_pn = repo.get_charge_by_id(pn_body["chargeId"])
    assert stored_pn is not None
    assert stored_pn["providerTxId"] == "txn_pn_001"
    assert stored_pn["codiId"] == "codi_pn_001"


def test_create_charge_returns_400_on_validation_error() -> None:
    repo = FakeChargeRepository()
    pey = _FakePeyClient()

    bad_payloads = [
        "{not json",
        json.dumps({"orderId": "1003", "mode": "qr", "amount": 0, "callbackUrl": CALLBACK_URL}),
        json.dumps({"orderId": "1004", "mode": "pn", "amount": 10, "phoneNumber": "123", "callbackUrl": CALLBACK_URL}),
        json.dumps({"orderId": "1005", "mode": "qr", "amount": 10, "expiration": 100, "callbackUrl": CALLBACK_URL}),
    ]
    for raw_body in bad_payloads:
        resp = create_charge.handle_create_charge(
            {"headers": {"X-Gateway-Token": GATEWAY_TOKEN}, "body": raw_body, "isBase64Encoded": False},
            repo=repo,
            pey_client=pey,
            gateway_token=GATEWAY_TOKEN,
        )
        assert resp["statusCode"] == 400
    assert repo.mutation_count == 0


def test_create_charge_returns_502_on_pey_error() -> None:
    repo = FakeChargeRepository()
    pey = _FakePeyClient(error=PeyApiError(422, "Pey rejected request"))

    resp = create_charge.handle_create_charge(
        {
            "headers": {"X-Gateway-Token": GATEWAY_TOKEN},
            "body": json.dumps(
                {
                    "orderId": "1006",
                    "mode": "qr",
                    "amount": 10.0,
                    "callbackUrl": CALLBACK_URL,
                }
            ),
            "isBase64Encoded": False,
        },
        repo=repo,
        pey_client=pey,
        gateway_token=GATEWAY_TOKEN,
    )
    assert resp["statusCode"] == 502
    assert repo.mutation_count == 0


# ---------------------------------------------------------------------------
# 4-14: pey_webhook tests
# ---------------------------------------------------------------------------


def test_webhook_rejects_invalid_signature() -> None:
    repo = FakeChargeRepository()
    event = _signed_webhook_event(
        {"type": "codi.qr.payment_received", "transactionId": "tx_bad", "amount": 0.01},
        webhook_id="msg_bad_sig",
    )
    event["headers"]["Webhook-Signature"] = "v1,invalidSignatureBase64=="

    resp = pey_webhook.handle_pey_webhook(
        event,
        repo=repo,
        webhook_secret=WEBHOOK_SECRET,
        callback_hmac_secret=CALLBACK_SECRET,
    )
    assert resp["statusCode"] == 401
    assert repo.mutation_count == 0


def test_webhook_ignores_non_payment_events() -> None:
    repo = FakeChargeRepository()
    event = _signed_webhook_event(
        {"type": "bank_account.updated", "bankAccountId": "ba_123", "status": "ACTIVE"},
        webhook_id="msg_non_pay_001",
    )

    with patch("urllib.request.urlopen") as mock_urlopen:
        resp = pey_webhook.handle_pey_webhook(
            event,
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )

    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body == {"ignored": True, "type": "bank_account.updated"}
    assert repo.mutation_count == 0
    mock_urlopen.assert_not_called()


def test_webhook_confirms_qr_payment_and_sends_signed_callback() -> None:
    repo = FakeChargeRepository(now=FIXED_NOW)
    charge = _seed_qr_charge(repo)
    event = _signed_webhook_event(
        {
            "type": "codi.qr.payment_received",
            "transactionId": "tx_qr_paid_001",
            "codiQrId": "codi_qr_001",
            "amount": 0.01,
            "numRef": "101",
            "datePaid": FIXED_NOW + 60,
            "metadata": {"externalMetadata": {"chargeId": charge["chargeId"], "orderId": "order-101"}},
        },
        webhook_id="msg_qr_paid_001",
        base64_encode=True,
    )

    with patch("urllib.request.urlopen", return_value=_FakeHttpResponse(200, {"ok": True})) as mock_urlopen:
        resp = pey_webhook.handle_pey_webhook(
            event,
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
            now_fn=lambda: FIXED_NOW + 60,
        )

    assert resp["statusCode"] == 200
    updated = repo.get_charge_by_id(charge["chargeId"])
    assert updated is not None
    assert updated["status"] == "PAID"
    assert updated["transactionId"] == "tx_qr_paid_001"
    assert updated["datePaid"] == FIXED_NOW + 60
    assert updated["callbackDelivered"] is True

    mock_urlopen.assert_called_once()
    cb_payload = _verify_callback_request(mock_urlopen.call_args[0][0])
    assert cb_payload == {
        "event": "PAID",
        "chargeId": charge["chargeId"],
        "orderId": "order-101",
        "status": "PAID",
        "reason": None,
        "transactionId": "tx_qr_paid_001",
        "amount": 0.01,
        "numRef": "101",
        "datePaid": FIXED_NOW + 60,
    }


def test_webhook_confirms_pn_payment_by_provider_tx_id_fallback() -> None:
    repo = FakeChargeRepository(now=FIXED_NOW)
    charge = _seed_pn_charge(repo)
    event = _signed_webhook_event(
        {
            "type": "codi.pn.payment_received",
            "transactionId": "txn_pn_001",
            "amount": 0.01,
            "numRef": "202",
            "datePaid": FIXED_NOW + 120,
        },
        webhook_id="msg_pn_paid_001",
    )

    with patch("urllib.request.urlopen", return_value=_FakeHttpResponse(200, {"ok": True})) as mock_urlopen:
        resp = pey_webhook.handle_pey_webhook(
            event,
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
            now_fn=lambda: FIXED_NOW + 120,
        )

    assert resp["statusCode"] == 200
    updated = repo.get_charge_by_id(charge["chargeId"])
    assert updated is not None
    assert updated["status"] == "PAID"
    cb_payload = _verify_callback_request(mock_urlopen.call_args[0][0])
    assert cb_payload["event"] == "PAID"
    assert cb_payload["chargeId"] == charge["chargeId"]


def test_webhook_deduplicates_same_webhook_id_and_same_transaction_id() -> None:
    repo = FakeChargeRepository(now=FIXED_NOW)
    charge = _seed_qr_charge(repo)
    payload = {
        "type": "codi.qr.payment_received",
        "transactionId": "tx_dedup_001",
        "codiQrId": "codi_qr_001",
        "amount": 0.01,
        "numRef": "101",
        "datePaid": FIXED_NOW + 15,
        "metadata": {"externalMetadata": {"chargeId": charge["chargeId"]}},
    }

    with patch("urllib.request.urlopen", return_value=_FakeHttpResponse(200, {"ok": True})) as mock_urlopen:
        # 1st delivery
        r1 = pey_webhook.handle_pey_webhook(
            _signed_webhook_event(payload, webhook_id="msg_dedup_1"),
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )
        assert r1["statusCode"] == 200

        # 2nd delivery: exact same webhook-id
        r2 = pey_webhook.handle_pey_webhook(
            _signed_webhook_event(payload, webhook_id="msg_dedup_1"),
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )
        assert r2["statusCode"] == 200
        assert json.loads(r2["body"])["status"] == "duplicate_webhook"

        # 3rd delivery: new webhook-id, same transactionId
        r3 = pey_webhook.handle_pey_webhook(
            _signed_webhook_event(payload, webhook_id="msg_dedup_2"),
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )
        assert r3["statusCode"] == 200
        assert json.loads(r3["body"])["status"] == "duplicate_transaction"

        # Callback fired strictly once
        assert mock_urlopen.call_count == 1


def test_webhook_flags_amount_mismatch_as_review_required() -> None:
    repo = FakeChargeRepository(now=FIXED_NOW)
    charge = _seed_qr_charge(repo)
    event = _signed_webhook_event(
        {
            "type": "codi.qr.payment_received",
            "transactionId": "tx_amt_mismatch",
            "codiQrId": "codi_qr_001",
            "amount": 0.02,
            "numRef": "101",
            "datePaid": FIXED_NOW + 30,
            "metadata": {"externalMetadata": {"chargeId": charge["chargeId"]}},
        },
        webhook_id="msg_amt_mismatch",
    )

    with patch("urllib.request.urlopen", return_value=_FakeHttpResponse(200, {"ok": True})) as mock_urlopen:
        resp = pey_webhook.handle_pey_webhook(
            event,
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )

    assert resp["statusCode"] == 200
    updated = repo.get_charge_by_id(charge["chargeId"])
    assert updated is not None
    assert updated["status"] == "REVIEW_REQUIRED"
    assert updated["reviewReason"] == "AMOUNT_MISMATCH"
    cb_payload = _verify_callback_request(mock_urlopen.call_args[0][0])
    assert cb_payload["event"] == "REVIEW_REQUIRED"
    assert cb_payload["status"] == "REVIEW_REQUIRED"
    assert cb_payload["reason"] == "AMOUNT_MISMATCH"


def test_webhook_flags_reference_mismatch_as_review_required() -> None:
    repo = FakeChargeRepository(now=FIXED_NOW)
    charge = _seed_qr_charge(repo, num_ref="101")
    event = _signed_webhook_event(
        {
            "type": "codi.qr.payment_received",
            "transactionId": "tx_ref_mismatch",
            "codiQrId": "codi_qr_001",
            "amount": 0.01,
            "numRef": "999",
            "datePaid": FIXED_NOW + 30,
            "metadata": {"externalMetadata": {"chargeId": charge["chargeId"]}},
        },
        webhook_id="msg_ref_mismatch",
    )

    with patch("urllib.request.urlopen", return_value=_FakeHttpResponse(200, {"ok": True})) as mock_urlopen:
        resp = pey_webhook.handle_pey_webhook(
            event,
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )

    assert resp["statusCode"] == 200
    updated = repo.get_charge_by_id(charge["chargeId"])
    assert updated is not None
    assert updated["status"] == "REVIEW_REQUIRED"
    assert updated["reviewReason"] == "REFERENCE_MISMATCH"
    cb_payload = _verify_callback_request(mock_urlopen.call_args[0][0])
    assert cb_payload["event"] == "REVIEW_REQUIRED"
    assert cb_payload["reason"] == "REFERENCE_MISMATCH"


def test_webhook_flags_late_payment_after_60s_grace_as_review_required() -> None:
    repo = FakeChargeRepository(now=FIXED_NOW)

    # Boundary 1: datePaid == expiresAt + 60 -> PAID
    charge_within = _seed_qr_charge(repo, charge_id="chg-grace-ok", num_ref="101")
    with patch("urllib.request.urlopen", return_value=_FakeHttpResponse(200, {"ok": True})) as mock_urlopen:
        r_ok = pey_webhook.handle_pey_webhook(
            _signed_webhook_event(
                {
                    "type": "codi.qr.payment_received",
                    "transactionId": "tx_grace_ok",
                    "amount": 0.01,
                    "numRef": "101",
                    "datePaid": charge_within["expiresAt"] + 60,
                    "metadata": {"externalMetadata": {"chargeId": charge_within["chargeId"]}},
                },
                webhook_id="msg_grace_ok",
            ),
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )
    assert r_ok["statusCode"] == 200
    assert repo.get_charge_by_id("chg-grace-ok")["status"] == "PAID"  # type: ignore[index]
    assert _verify_callback_request(mock_urlopen.call_args[0][0])["event"] == "PAID"

    # Boundary 2: datePaid == expiresAt + 61 -> REVIEW_REQUIRED (PAID_AFTER_EXPIRATION)
    charge_late = _seed_qr_charge(repo, charge_id="chg-grace-late", num_ref="102")
    with patch("urllib.request.urlopen", return_value=_FakeHttpResponse(200, {"ok": True})) as mock_urlopen_late:
        r_late = pey_webhook.handle_pey_webhook(
            _signed_webhook_event(
                {
                    "type": "codi.qr.payment_received",
                    "transactionId": "tx_grace_late",
                    "amount": 0.01,
                    "numRef": "102",
                    "datePaid": charge_late["expiresAt"] + 61,
                    "metadata": {"externalMetadata": {"chargeId": charge_late["chargeId"]}},
                },
                webhook_id="msg_grace_late",
            ),
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )
    assert r_late["statusCode"] == 200
    updated_late = repo.get_charge_by_id("chg-grace-late")
    assert updated_late is not None
    assert updated_late["status"] == "REVIEW_REQUIRED"
    assert updated_late["reviewReason"] == "PAID_AFTER_EXPIRATION"
    cb_late = _verify_callback_request(mock_urlopen_late.call_args[0][0])
    assert cb_late["event"] == "REVIEW_REQUIRED"
    assert cb_late["reason"] == "PAID_AFTER_EXPIRATION"


def test_webhook_second_payment_on_paid_qr_preserves_paid_and_sends_duplicate_alert() -> None:
    repo = FakeChargeRepository(now=FIXED_NOW)
    charge = _seed_qr_charge(repo)

    with patch("urllib.request.urlopen", return_value=_FakeHttpResponse(200, {"ok": True})) as mock_urlopen:
        # First payment marks PAID
        r1 = pey_webhook.handle_pey_webhook(
            _signed_webhook_event(
                {
                    "type": "codi.qr.payment_received",
                    "transactionId": "tx_first_001",
                    "codiQrId": "codi_qr_001",
                    "amount": 0.01,
                    "numRef": "101",
                    "datePaid": FIXED_NOW + 20,
                    "metadata": {"externalMetadata": {"chargeId": charge["chargeId"]}},
                },
                webhook_id="msg_first_001",
            ),
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )
        assert r1["statusCode"] == 200

        # Second payment with new webhook-id & new transactionId
        r2 = pey_webhook.handle_pey_webhook(
            _signed_webhook_event(
                {
                    "type": "codi.qr.payment_received",
                    "transactionId": "tx_second_002",
                    "codiQrId": "codi_qr_001",
                    "amount": 0.01,
                    "numRef": "101",
                    "datePaid": FIXED_NOW + 45,
                    "metadata": {"externalMetadata": {"chargeId": charge["chargeId"]}},
                },
                webhook_id="msg_second_002",
            ),
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )
        assert r2["statusCode"] == 200

    updated = repo.get_charge_by_id(charge["chargeId"])
    assert updated is not None
    assert updated["status"] == "PAID"
    assert updated["transactionId"] == "tx_first_001"
    assert updated["anomalies"] == [
        {
            "reason": "DUPLICATE_PAYMENT_ON_QR",
            "transactionId": "tx_second_002",
            "amountCents": 1,
            "paidAt": FIXED_NOW + 45,
        }
    ]
    assert mock_urlopen.call_count == 2
    second_cb = _verify_callback_request(mock_urlopen.call_args_list[1][0][0])
    assert second_cb["event"] == "DUPLICATE_PAYMENT_ON_QR"
    assert second_cb["status"] == "PAID"
    assert second_cb["reason"] == "DUPLICATE_PAYMENT_ON_QR"
    assert second_cb["transactionId"] == "tx_second_002"


def test_webhook_records_orphan_when_charge_not_found() -> None:
    repo = FakeChargeRepository(now=FIXED_NOW)
    event = _signed_webhook_event(
        {
            "type": "codi.qr.payment_received",
            "transactionId": "tx_orphan_001",
            "codiQrId": "codi_qr_unknown",
            "amount": 0.01,
            "numRef": "7777777",
            "datePaid": FIXED_NOW + 10,
        },
        webhook_id="msg_orphan_001",
    )

    with patch("urllib.request.urlopen") as mock_urlopen:
        resp = pey_webhook.handle_pey_webhook(
            event,
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )

    assert resp["statusCode"] == 200
    assert "orphan#tx_orphan_001" in repo.events
    assert repo.events["orphan#tx_orphan_001"]["status"] == "CHARGE_NOT_FOUND"
    mock_urlopen.assert_not_called()


def test_webhook_returns_200_even_if_callback_delivery_fails() -> None:
    repo = FakeChargeRepository(now=FIXED_NOW)
    charge = _seed_qr_charge(repo)
    event = _signed_webhook_event(
        {
            "type": "codi.qr.payment_received",
            "transactionId": "tx_cb_fail",
            "codiQrId": "codi_qr_001",
            "amount": 0.01,
            "numRef": "101",
            "datePaid": FIXED_NOW + 10,
            "metadata": {"externalMetadata": {"chargeId": charge["chargeId"]}},
        },
        webhook_id="msg_cb_fail",
    )

    http_err = urllib.error.HTTPError(
        url=CALLBACK_URL,
        code=503,
        msg="Service Unavailable",
        hdrs=MagicMock(),
        fp=io.BytesIO(b"maintenance"),
    )
    with patch("urllib.request.urlopen", side_effect=http_err):
        resp = pey_webhook.handle_pey_webhook(
            event,
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )

    assert resp["statusCode"] == 200
    updated = repo.get_charge_by_id(charge["chargeId"])
    assert updated is not None
    assert updated["status"] == "PAID"
    assert updated["callbackDelivered"] is False
    assert "503" in updated["callbackDetail"]


# ---------------------------------------------------------------------------
# 15: get_charge tests
# ---------------------------------------------------------------------------


def test_get_charge_returns_status_and_expired_after_grace_window() -> None:
    repo = FakeChargeRepository(now=FIXED_NOW)
    charge = _seed_qr_charge(repo, charge_id="chg-poll-1")

    # 401 on bad token
    r_401 = get_charge.handle_get_charge(
        {"headers": {"X-Gateway-Token": "bad"}, "pathParameters": {"chargeId": "chg-poll-1"}},
        repo=repo,
        gateway_token=GATEWAY_TOKEN,
        now_fn=lambda: FIXED_NOW,
    )
    assert r_401["statusCode"] == 401

    # 404 on unknown charge
    r_404 = get_charge.handle_get_charge(
        {"headers": {"X-Gateway-Token": GATEWAY_TOKEN}, "pathParameters": {"chargeId": "does-not-exist"}},
        repo=repo,
        gateway_token=GATEWAY_TOKEN,
        now_fn=lambda: FIXED_NOW,
    )
    assert r_404["statusCode"] == 404

    # PENDING within grace window (now == expiresAt + 60)
    r_pending = get_charge.handle_get_charge(
        {"headers": {"x-gateway-token": GATEWAY_TOKEN}, "pathParameters": {"chargeId": "chg-poll-1"}},
        repo=repo,
        gateway_token=GATEWAY_TOKEN,
        now_fn=lambda: charge["expiresAt"] + 60,
    )
    assert r_pending["statusCode"] == 200
    assert json.loads(r_pending["body"])["status"] == "PENDING"

    # EXPIRED after grace window (now == expiresAt + 61)
    r_expired = get_charge.handle_get_charge(
        {"headers": {"X-Gateway-Token": GATEWAY_TOKEN}, "pathParameters": {"chargeId": "chg-poll-1"}},
        repo=repo,
        gateway_token=GATEWAY_TOKEN,
        now_fn=lambda: charge["expiresAt"] + 61,
    )
    assert r_expired["statusCode"] == 200
    assert json.loads(r_expired["body"])["status"] == "EXPIRED"

    # PAID stays PAID even well after expiration + grace
    assert repo.mark_paid_if_pending("chg-poll-1", "tx_poll_paid", FIXED_NOW + 10) is True
    r_paid = get_charge.handle_get_charge(
        {"headers": {"X-Gateway-Token": GATEWAY_TOKEN}, "pathParameters": {"chargeId": "chg-poll-1"}},
        repo=repo,
        gateway_token=GATEWAY_TOKEN,
        now_fn=lambda: charge["expiresAt"] + 5000,
    )
    assert r_paid["statusCode"] == 200
    assert json.loads(r_paid["body"])["status"] == "PAID"


# ---------------------------------------------------------------------------
# Additional unit tests for secrets_loader, storage.ChargeRepository, and handler()
# ---------------------------------------------------------------------------


def test_secrets_loader_caches_per_prefix_resets_and_supports_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    secrets_loader.reset_cache()
    monkeypatch.delenv("PEY_API_KEY", raising=False)
    monkeypatch.setenv("SSM_PARAM_PREFIX", "/codi-gateway")

    ssm = MagicMock()
    ssm.get_parameter.return_value = {"Parameter": {"Value": "ssm-secret-value"}}

    first = secrets_loader.get_secret("PEY_API_KEY", ssm_client=ssm)
    second = secrets_loader.get_secret("PEY_API_KEY", ssm_client=ssm)
    assert first == "ssm-secret-value"
    assert second == "ssm-secret-value"
    assert ssm.get_parameter.call_count == 1
    assert ssm.get_parameter.call_args.kwargs == {
        "Name": "/codi-gateway/pey-api-key",
        "WithDecryption": True,
    }

    # reset_cache forces re-fetch
    secrets_loader.reset_cache()
    secrets_loader.get_secret("PEY_API_KEY", ssm_client=ssm)
    assert ssm.get_parameter.call_count == 2

    # Env var override bypasses SSM
    monkeypatch.setenv("PEY_API_KEY", "env-override-key")
    assert secrets_loader.get_secret("PEY_API_KEY", ssm_client=ssm) == "env-override-key"
    assert ssm.get_parameter.call_count == 2


def test_storage_charge_repository_decimal_conversion_and_conditional_errors() -> None:
    charges_table = MagicMock()
    events_table = MagicMock()
    repo = storage.ChargeRepository(
        charges_table=charges_table,
        events_table=events_table,
        now_fn=lambda: FIXED_NOW,
    )

    # create_charge converts float -> Decimal and strips None GSI keys
    created = repo.create_charge(
        {
            "chargeId": "chg-ddb-1",
            "orderId": "ord-1",
            "mode": "qr",
            "status": "PENDING",
            "amount": 19.99,
            "expectedAmountCents": 1999,
            "numRef": "12345",
            "codiQrId": "qr_1",
            "providerTxId": None,
            "anomalies": [],
        }
    )
    put_item = charges_table.put_item.call_args.kwargs["Item"]
    assert isinstance(put_item["amount"], Decimal)
    assert put_item["amount"] == Decimal("19.99")
    assert "providerTxId" not in put_item
    assert created["amount"] == 19.99

    # get_charge_by_id converts Decimal -> int/float cleanly for JSON serialization
    charges_table.get_item.return_value = {
        "Item": {
            "chargeId": "chg-ddb-1",
            "amount": Decimal("19.99"),
            "expectedAmountCents": Decimal("1999"),
            "expiresAt": Decimal(str(FIXED_NOW + 600)),
            "status": "PENDING",
            "anomalies": [{"amountCents": Decimal("1999"), "paidAt": Decimal(str(FIXED_NOW))}],
        }
    }
    fetched = repo.get_charge_by_id("chg-ddb-1")
    assert fetched is not None
    assert type(fetched["expectedAmountCents"]) is int
    assert type(fetched["amount"]) is float
    assert type(fetched["anomalies"][0]["amountCents"]) is int
    json.dumps(fetched)  # Must be JSON-serializable without custom encoder

    # ConditionalCheckFailedException on record_webhook_if_new / mark_paid_if_pending returns False
    cond_err = ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "The conditional request failed"}},
        "PutItem",
    )
    events_table.put_item.side_effect = cond_err
    assert repo.record_webhook_if_new("wh_1", "codi.qr.payment_received") is False

    charges_table.update_item.side_effect = cond_err
    assert repo.mark_paid_if_pending("chg-ddb-1", "tx_1", FIXED_NOW) is False


def test_lambda_handler_entrypoints_use_env_and_secrets_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    secrets_loader.reset_cache()
    monkeypatch.setenv("CHARGES_TABLE_NAME", "CodiChargesTable")
    monkeypatch.setenv("EVENTS_TABLE_NAME", "WebhookEventsTable")
    monkeypatch.setenv("PEY_API_BASE_URL", "https://api.pey.mx")
    monkeypatch.setenv("GATEWAY_API_TOKEN", GATEWAY_TOKEN)
    monkeypatch.setenv("PEY_API_KEY", PEY_API_KEY)
    monkeypatch.setenv("PEY_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("CALLBACK_HMAC_SECRET", CALLBACK_SECRET)

    # All three Lambda handler() entrypoints reject unauthorized requests cleanly without touching AWS
    r_get = get_charge.handler(
        {"headers": {"X-Gateway-Token": "wrong"}, "pathParameters": {"chargeId": "x"}},
        None,
    )
    assert r_get["statusCode"] == 401

    r_create = create_charge.handler(
        {"headers": {"X-Gateway-Token": "wrong"}, "body": "{}"},
        None,
    )
    assert r_create["statusCode"] == 401

    r_wh = pey_webhook.handler(
        {
            "headers": {"Webhook-Id": "w1", "Webhook-Timestamp": "100", "Webhook-Signature": "v1,bad"},
            "body": "{}",
            "isBase64Encoded": False,
        },
        None,
    )
    assert r_wh["statusCode"] == 401


def test_webhook_fallback_lookups_nested_data_iso_date_and_race_condition() -> None:
    repo = FakeChargeRepository(now=FIXED_NOW)
    qr_charge = _seed_qr_charge(repo, charge_id="chg-qr-fallback", num_ref="303")
    pn_charge = _seed_pn_charge(repo, charge_id="chg-pn-numref", num_ref="404")

    # 1. codiQrId-index fallback with nested `data` and ISO-8601 datePaid
    iso_paid = datetime.fromtimestamp(FIXED_NOW + 30, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    ev_qr_fallback = _signed_webhook_event(
        {
            "type": "codi.qr.payment_received",
            "data": {
                "transactionId": "tx_qr_fallback",
                "codiQrId": "codi_qr_001",
                "amount": 0.01,
                "numRef": "303",
                "datePaid": iso_paid,
            },
        },
        webhook_id="msg_qr_fallback",
    )
    with patch("urllib.request.urlopen", return_value=_FakeHttpResponse(200, {"ok": True})):
        r_qr = pey_webhook.handle_pey_webhook(
            ev_qr_fallback,
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )
    assert r_qr["statusCode"] == 200
    assert repo.get_charge_by_id(qr_charge["chargeId"])["status"] == "PAID"  # type: ignore[index]

    # 2. numRef-index fallback when externalMetadata, codiQrId, and transactionId miss
    ev_numref_fallback = _signed_webhook_event(
        {
            "type": "codi.pn.payment_received",
            "transactionId": "tx_different_id",
            "amount": 0.01,
            "numRef": "404",
            "datePaid": FIXED_NOW + 40,
        },
        webhook_id="msg_numref_fallback",
    )
    with patch("urllib.request.urlopen", return_value=_FakeHttpResponse(200, {"ok": True})):
        r_nr = pey_webhook.handle_pey_webhook(
            ev_numref_fallback,
            repo=repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )
    assert r_nr["statusCode"] == 200
    assert repo.get_charge_by_id(pn_charge["chargeId"])["status"] == "PAID"  # type: ignore[index]

    # 3. Race condition: mark_paid_if_pending returns False after initial PENDING read -> treats as duplicate
    race_charge = _seed_qr_charge(repo, charge_id="chg-race", num_ref="505")
    race_charge_copy = copy.deepcopy(race_charge)
    race_charge_paid = copy.deepcopy(race_charge)
    race_charge_paid["status"] = "PAID"

    race_repo = FakeChargeRepository(now=FIXED_NOW)
    race_repo.charges[race_charge["chargeId"]] = race_charge_copy
    get_calls = {"count": 0}

    def _raced_get_by_id(cid: str) -> dict[str, Any] | None:
        get_calls["count"] += 1
        return copy.deepcopy(race_charge_copy if get_calls["count"] == 1 else race_charge_paid)

    race_repo.get_charge_by_id = _raced_get_by_id  # type: ignore[method-assign]
    race_repo.mark_paid_if_pending = lambda cid, tx, dp: False  # type: ignore[method-assign]

    ev_race = _signed_webhook_event(
        {
            "type": "codi.qr.payment_received",
            "transactionId": "tx_race_002",
            "amount": 0.01,
            "numRef": "505",
            "datePaid": FIXED_NOW + 50,
            "metadata": {"externalMetadata": {"chargeId": race_charge["chargeId"]}},
        },
        webhook_id="msg_race_002",
    )
    with patch("urllib.request.urlopen", return_value=_FakeHttpResponse(200, {"ok": True})) as mock_urlopen:
        r_race = pey_webhook.handle_pey_webhook(
            ev_race,
            repo=race_repo,
            webhook_secret=WEBHOOK_SECRET,
            callback_hmac_secret=CALLBACK_SECRET,
        )
    assert r_race["statusCode"] == 200
    cb_race = _verify_callback_request(mock_urlopen.call_args[0][0])
    assert cb_race["event"] == "DUPLICATE_PAYMENT_ON_QR"
    assert cb_race["status"] == "PAID"


def test_storage_charge_repository_gsi_queries_and_updates() -> None:
    charges_table = MagicMock()
    events_table = MagicMock()
    repo = storage.ChargeRepository(
        charges_table=charges_table,
        events_table=events_table,
        now_fn=lambda: FIXED_NOW,
    )

    charges_table.query.return_value = {
        "Items": [
            {"chargeId": "c1", "status": "EXPIRED", "createdAt": Decimal("100"), "numRef": "123"},
            {"chargeId": "c2", "status": "PENDING", "createdAt": Decimal("200"), "numRef": "123"},
        ]
    }
    by_qr = repo.get_charge_by_codi_qr_id("qr_1")
    assert by_qr is not None and by_qr["chargeId"] == "c1"
    assert charges_table.query.call_args.kwargs["IndexName"] == "codiQrId-index"

    by_tx = repo.get_charge_by_provider_tx_id("tx_1")
    assert by_tx is not None
    assert charges_table.query.call_args.kwargs["IndexName"] == "providerTxId-index"

    by_ref = repo.get_charge_by_num_ref("123")
    assert by_ref is not None and by_ref["chargeId"] == "c2"
    assert charges_table.query.call_args.kwargs["IndexName"] == "numRef-index"

    assert repo.record_transaction_if_new("tx_1", "wh_1") is True
    assert events_table.put_item.call_args.kwargs["Item"]["ttl"] == FIXED_NOW + 30 * 86400
    repo.record_orphan_event("tx_orp", "wh_orp", "codi.qr.payment_received", {"amount": 0.01})
    orphan_item = events_table.put_item.call_args.kwargs["Item"]
    assert orphan_item["payload"]["amount"] == Decimal("0.01")
    assert orphan_item["ttl"] == FIXED_NOW + 30 * 86400

    assert repo.mark_review_required("c2", "AMOUNT_MISMATCH", "tx_2", FIXED_NOW) is True
    repo.append_anomaly("c2", {"reason": "DUPLICATE_PAYMENT_ON_QR", "amountCents": 1})
    repo.record_callback_result("c2", False, "HTTP 500")
    assert charges_table.update_item.call_count == 3


def test_send_signed_callback_handles_http_exception() -> None:
    with patch("urllib.request.urlopen", side_effect=http.client.RemoteDisconnected("peer closed")):
        ok, detail = pey_webhook.send_signed_callback(
            CALLBACK_URL,
            {"event": "PAID"},
            CALLBACK_SECRET,
            timestamp=FIXED_NOW,
        )
    assert ok is False
    assert "peer closed" in detail
