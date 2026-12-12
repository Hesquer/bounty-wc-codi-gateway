import base64
import hashlib
import hmac
import io
import json
import re
import urllib.error
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from standardwebhooks.webhooks import Webhook

from lambdas.codi_core import (
    PeyApiClient,
    PeyApiError,
    extract_raw_body,
    generate_num_ref,
    mxn_to_cents,
    normalize_headers,
    sign_callback_payload,
    validate_charge_request,
    verify_pey_webhook,
)


class _FakeHttpResponse:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def getcode(self) -> int:
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


def test_mxn_to_cents_handles_floats_and_strings():
    assert mxn_to_cents(0.01) == 1
    assert mxn_to_cents(0.010000000000000002) == 1
    assert mxn_to_cents(19.99) == 1999
    assert mxn_to_cents("150.00") == 15000
    assert mxn_to_cents(Decimal("250.50")) == 25050
    assert mxn_to_cents(100) == 10000
    assert mxn_to_cents(0.01) != mxn_to_cents(0.02)

    for bad in (0, 0.0, "0", -1, -0.01, "abc", "", None, True, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            mxn_to_cents(bad)  # type: ignore[arg-type]


def test_generate_num_ref_matches_banxico_7_digits():
    for order_id in ("42", "ORD-999999999", "550e8400-e29b-41d4-a716-446655440000", "0"):
        ref = generate_num_ref(order_id)
        assert re.fullmatch(r"[0-9]{1,7}", ref), f"Invalid numRef {ref!r} for {order_id!r}"
        assert ref != "0"

    # Entropy produces distinct references for retries on the same order
    ref_a = generate_num_ref("42", entropy="attempt-1")
    ref_b = generate_num_ref("42", entropy="attempt-2")
    assert re.fullmatch(r"[0-9]{1,7}", ref_a) and ref_a != "0"
    assert re.fullmatch(r"[0-9]{1,7}", ref_b) and ref_b != "0"
    assert ref_a != ref_b

    with pytest.raises(ValueError):
        generate_num_ref("")


def test_validate_charge_request_qr_and_pn():
    qr_valid = validate_charge_request(
        {
            "orderId": "101",
            "mode": "qr",
            "amount": 19.99,
            "concept": "A" * 60,
            "callbackUrl": "https://shop.example.com/wc-api/pey_codi",
        }
    )
    assert qr_valid["orderId"] == "101"
    assert qr_valid["mode"] == "qr"
    assert qr_valid["expiration"] == 600
    assert len(qr_valid["concept"]) == 40
    assert qr_valid["expectedAmountCents"] == 1999
    assert qr_valid["phoneNumber"] is None

    # Default concept when omitted
    qr_default_concept = validate_charge_request(
        {
            "orderId": "102",
            "mode": "qr",
            "amount": "150.00",
            "callbackUrl": "https://shop.example.com/hook",
        }
    )
    assert qr_default_concept["concept"] == "Pedido 102"
    assert qr_default_concept["expectedAmountCents"] == 15000

    # Valid push notification request
    pn_valid = validate_charge_request(
        {
            "orderId": "103",
            "mode": "pn",
            "amount": 500,
            "concept": "Pago orden 103",
            "expiration": 360,
            "phoneNumber": "5512345678",
            "callbackUrl": "https://shop.example.com/hook",
        }
    )
    assert pn_valid["mode"] == "pn"
    assert pn_valid["expiration"] == 360
    assert pn_valid["phoneNumber"] == "5512345678"
    assert pn_valid["expectedAmountCents"] == 50000

    # Reject expiration < 360
    with pytest.raises(ValueError):
        validate_charge_request(
            {
                "orderId": "104",
                "mode": "qr",
                "amount": 10,
                "expiration": 359,
                "callbackUrl": "https://shop.example.com/hook",
            }
        )

    # Reject 9-digit phoneNumber on mode == "pn"
    with pytest.raises(ValueError):
        validate_charge_request(
            {
                "orderId": "105",
                "mode": "pn",
                "amount": 10,
                "phoneNumber": "551234567",
                "callbackUrl": "https://shop.example.com/hook",
            }
        )

    # Reject non-HTTPS callbackUrl
    with pytest.raises(ValueError):
        validate_charge_request(
            {
                "orderId": "106",
                "mode": "qr",
                "amount": 10,
                "callbackUrl": "http://shop.example.com/hook",
            }
        )

    # Reject amount == 0 and amount > 1000000
    for bad_amount in (0, 1000000.01):
        with pytest.raises(ValueError):
            validate_charge_request(
                {
                    "orderId": "107",
                    "mode": "qr",
                    "amount": bad_amount,
                    "callbackUrl": "https://shop.example.com/hook",
                }
            )

    # Reject empty orderId, unknown mode, bool/float expiration, and hostless https URL
    for bad_body in (
        {"orderId": "", "mode": "qr", "amount": 10, "callbackUrl": "https://shop.example.com/hook"},
        {"orderId": "108", "mode": "card", "amount": 10, "callbackUrl": "https://shop.example.com/hook"},
        {"orderId": "109", "mode": "qr", "amount": 10, "expiration": True, "callbackUrl": "https://shop.example.com/hook"},
        {"orderId": "110", "mode": "qr", "amount": 10, "expiration": 360.5, "callbackUrl": "https://shop.example.com/hook"},
        {"orderId": "111", "mode": "qr", "amount": 10, "callbackUrl": "https://"},
    ):
        with pytest.raises(ValueError):
            validate_charge_request(bad_body)


def test_verify_pey_webhook_handles_mixed_case_headers_and_base64():
    raw_secret_bytes = b"super-secret-pey-webhook-key-32b"
    secret = "whsec_" + base64.b64encode(raw_secret_bytes).decode("ascii")
    payload_dict = {
        "event": "codi.paid",
        "data": {"id": "codi_123", "amount": 19.99, "status": "PAID"},
    }
    raw_payload = json.dumps(payload_dict, separators=(",", ":"))
    msg_id = "msg_test_001"
    now = datetime.now(tz=timezone.utc)
    timestamp_str = str(int(now.timestamp()))

    signature = Webhook(secret).sign(msg_id, now, raw_payload)
    event = {
        "headers": {
            "Webhook-Id": msg_id,
            "Webhook-Signature": signature,
            "Webhook-Timestamp": timestamp_str,
            "Content-Type": "application/json",
        },
        "body": base64.b64encode(raw_payload.encode("utf-8")).decode("ascii"),
        "isBase64Encoded": True,
    }

    assert normalize_headers(event["headers"])["webhook-id"] == msg_id
    assert normalize_headers(None) == {}

    extracted = extract_raw_body(event)
    assert extracted == raw_payload

    verified = verify_pey_webhook(extracted, event["headers"], secret)
    assert verified == payload_dict

    # Tampered body must fail verification with ValueError
    tampered = raw_payload.replace("19.99", "0.01")
    with pytest.raises(ValueError):
        verify_pey_webhook(tampered, event["headers"], secret)

    # Signed malformed JSON and non-object JSON must raise ValueError
    for bad_json in ("{not-valid-json", "[1, 2, 3]"):
        bad_sig = Webhook(secret).sign(msg_id, now, bad_json)
        bad_headers = {
            "Webhook-Id": msg_id,
            "Webhook-Signature": bad_sig,
            "Webhook-Timestamp": timestamp_str,
        }
        with pytest.raises(ValueError):
            verify_pey_webhook(bad_json, bad_headers, secret)

    # Invalid base64 body raises ValueError
    with pytest.raises(ValueError):
        extract_raw_body({"body": "!!!not-base64!!!", "isBase64Encoded": True})

    # Plain non-base64 event body
    plain_event = {"body": raw_payload, "isBase64Encoded": False}
    assert extract_raw_body(plain_event) == raw_payload


def test_sign_callback_payload_deterministic_hmac():
    raw_body = '{"orderId":"42","status":"paid","amount":19.99}'
    timestamp = 1765574400
    secret = "cb_secret_123"

    expected_digest = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.{raw_body}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    sig = sign_callback_payload(raw_body, timestamp, secret)

    assert sig == f"sha256={expected_digest}"
    assert sig.startswith("sha256=")
    assert len(sig) == len("sha256=") + 64


def test_pey_api_client_sends_bearer_and_expected_payloads():
    client = PeyApiClient(api_key="pey_live_test_key", base_url="https://api.pey.mx", timeout=10)

    qr_response_data = {
        "id": "codi_qr_001",
        "qrString": "000201010212...",
        "qrImage": "data:image/png;base64,iVBORw0KGgo=",
    }
    pn_response_data = {
        "transactionId": "txn_pn_001",
        "codiId": "codi_pn_001",
    }

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.return_value = _FakeHttpResponse(201, qr_response_data)
        qr_res = client.create_qr(
            amount=19.99,
            concept="Pedido 42",
            expiration=600,
            num_ref="42",
            metadata={"orderId": "42"},
        )
        assert qr_res == qr_response_data

        req = mock_urlopen.call_args[0][0]
        assert req.full_url == "https://api.pey.mx/codi/qr"
        assert req.get_method() == "POST"
        assert req.get_header("Authorization") == "Bearer pey_live_test_key"
        assert req.get_header("Content-type") == "application/json"
        sent_qr = json.loads(req.data.decode("utf-8"))
        assert sent_qr == {
            "amount": 19.99,
            "concept": "Pedido 42",
            "expiration": 600,
            "numRef": "42",
            "generateImage": True,
            "metadata": {"orderId": "42"},
        }

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.return_value = _FakeHttpResponse(200, pn_response_data)
        pn_res = client.create_push_notification(
            amount=150.0,
            phone_number="5512345678",
            concept="Pedido 43",
            expiration=600,
            num_ref="43",
            metadata={"orderId": "43"},
        )
        assert pn_res == pn_response_data

        req = mock_urlopen.call_args[0][0]
        assert req.full_url == "https://api.pey.mx/codi/pn"
        assert req.get_method() == "POST"
        assert req.get_header("Authorization") == "Bearer pey_live_test_key"
        sent_pn = json.loads(req.data.decode("utf-8"))
        assert sent_pn == {
            "amount": 150.0,
            "phoneNumber": "5512345678",
            "concept": "Pedido 43",
            "expiration": 600,
            "numRef": "43",
            "metadata": {"orderId": "43"},
        }

    # HTTPError handling raises PeyApiError with status_code and message
    http_err = urllib.error.HTTPError(
        url="https://api.pey.mx/codi/qr",
        code=422,
        msg="Unprocessable Entity",
        hdrs=MagicMock(),
        fp=io.BytesIO(b'{"error":"invalid numRef"}'),
    )
    with patch("urllib.request.urlopen", side_effect=http_err):
        with pytest.raises(PeyApiError) as exc_info:
            client.create_qr(19.99, "Pedido 42", 600, "42")
        assert exc_info.value.status_code == 422
        assert "invalid numRef" in exc_info.value.message

    # URLError / network failure raises PeyApiError
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("timed out")):
        with pytest.raises(PeyApiError) as net_exc:
            client.create_push_notification(150.0, "5512345678", "Pedido 43", 600, "43")
        assert net_exc.value.status_code == 0
        assert "timed out" in net_exc.value.message
