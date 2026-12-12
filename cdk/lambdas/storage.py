"""DynamoDB storage repository for CoDi charges and webhook idempotency events."""

from __future__ import annotations

import math
import os
import time
from decimal import Decimal
from typing import Any, Callable

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError


def to_dynamodb(value: Any) -> Any:
    """Recursively convert floats to Decimal for safe DynamoDB serialization."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Cannot store non-finite float in DynamoDB")
        return Decimal(str(value))
    if isinstance(value, dict):
        return {str(k): to_dynamodb(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_dynamodb(v) for v in value]
    return value


def from_dynamodb(value: Any) -> Any:
    """Recursively convert DynamoDB Decimal numbers back to int or float."""
    if isinstance(value, Decimal):
        if value.is_finite() and value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, dict):
        return {k: from_dynamodb(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_dynamodb(v) for v in value]
    if isinstance(value, set):
        return [from_dynamodb(v) for v in value]
    return value


def _strip_none_top_level(item: dict[str, Any]) -> dict[str, Any]:
    """Omit top-level None attributes so sparse DynamoDB GSI keys remain valid."""
    return {k: v for k, v in item.items() if v is not None}


def _is_conditional_check_failed(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


class ChargeRepository:
    """Persistence wrapper around DynamoDB CodiChargesTable and WebhookEventsTable."""

    def __init__(
        self,
        charges_table: Any | None = None,
        events_table: Any | None = None,
        charges_table_name: str | None = None,
        events_table_name: str | None = None,
        dynamodb_resource: Any | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self._charges = charges_table
        self._events = events_table
        self._charges_table_name = charges_table_name
        self._events_table_name = events_table_name
        self._dynamodb = dynamodb_resource
        self._now_fn = now_fn or time.time

    def _get_dynamodb(self) -> Any:
        if self._dynamodb is None:
            self._dynamodb = boto3.resource("dynamodb")
        return self._dynamodb

    def _charges_table(self) -> Any:
        if self._charges is None:
            name = self._charges_table_name or os.environ.get("CHARGES_TABLE_NAME", "")
            if not name:
                raise RuntimeError("CHARGES_TABLE_NAME environment variable is not set")
            self._charges = self._get_dynamodb().Table(name)
        return self._charges

    def _events_table(self) -> Any:
        if self._events is None:
            name = self._events_table_name or os.environ.get("EVENTS_TABLE_NAME", "")
            if not name:
                raise RuntimeError("EVENTS_TABLE_NAME environment variable is not set")
            self._events = self._get_dynamodb().Table(name)
        return self._events

    def _now(self) -> int:
        return int(self._now_fn())

    def _query_first(self, index_name: str, key_name: str, key_value: str) -> dict[str, Any] | None:
        resp = self._charges_table().query(
            IndexName=index_name,
            KeyConditionExpression=Key(key_name).eq(key_value),
            Limit=1,
        )
        items = resp.get("Items") or []
        return from_dynamodb(items[0]) if items else None

    def create_charge(self, charge: dict[str, Any]) -> dict[str, Any]:
        """Persist a new charge item, omitting None top-level sparse GSI keys."""
        item = _strip_none_top_level(to_dynamodb(charge))
        self._charges_table().put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(chargeId)",
        )
        return from_dynamodb(item)

    def get_charge_by_id(self, charge_id: str) -> dict[str, Any] | None:
        """Fetch a charge by primary key using strongly consistent read."""
        resp = self._charges_table().get_item(
            Key={"chargeId": charge_id},
            ConsistentRead=True,
        )
        item = resp.get("Item")
        return from_dynamodb(item) if item is not None else None

    def get_charge_by_codi_qr_id(self, codi_qr_id: str) -> dict[str, Any] | None:
        """Lookup a charge via the codiQrId-index GSI."""
        return self._query_first("codiQrId-index", "codiQrId", codi_qr_id)

    def get_charge_by_provider_tx_id(self, provider_tx_id: str) -> dict[str, Any] | None:
        """Lookup a charge via the providerTxId-index GSI."""
        return self._query_first("providerTxId-index", "providerTxId", provider_tx_id)

    def get_charge_by_num_ref(self, num_ref: str) -> dict[str, Any] | None:
        """Lookup a charge via numRef-index, preferring the newest PENDING match."""
        resp = self._charges_table().query(
            IndexName="numRef-index",
            KeyConditionExpression=Key("numRef").eq(str(num_ref)),
        )
        items = [from_dynamodb(item) for item in (resp.get("Items") or [])]
        if not items:
            return None
        items.sort(
            key=lambda c: (c.get("status") == "PENDING", int(c.get("createdAt", 0))),
            reverse=True,
        )
        return items[0]

    def _put_event_if_new(self, item: dict[str, Any]) -> bool:
        try:
            self._events_table().put_item(
                Item=to_dynamodb(item),
                ConditionExpression="attribute_not_exists(eventKey)",
            )
            return True
        except ClientError as exc:
            if _is_conditional_check_failed(exc):
                return False
            raise

    def record_webhook_if_new(self, webhook_id: str, event_type: str) -> bool:
        """Insert wh#<webhook_id> idempotency guard; returns False on duplicate."""
        now = self._now()
        return self._put_event_if_new(
            {
                "eventKey": f"wh#{webhook_id}",
                "webhookId": webhook_id,
                "eventType": event_type,
                "createdAt": now,
                "expiresAt": now + 30 * 86400,
            }
        )

    def record_transaction_if_new(self, transaction_id: str, webhook_id: str) -> bool:
        """Insert tx#<transaction_id> idempotency guard; returns False on duplicate."""
        now = self._now()
        return self._put_event_if_new(
            {
                "eventKey": f"tx#{transaction_id}",
                "transactionId": transaction_id,
                "webhookId": webhook_id,
                "createdAt": now,
                "expiresAt": now + 30 * 86400,
            }
        )

    def record_orphan_event(
        self,
        transaction_id: str,
        webhook_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        """Record an unmatched payment event in WebhookEventsTable."""
        now = self._now()
        item = to_dynamodb(
            {
                "eventKey": f"orphan#{transaction_id}",
                "status": "CHARGE_NOT_FOUND",
                "transactionId": transaction_id,
                "webhookId": webhook_id,
                "eventType": event_type,
                "payload": payload,
                "createdAt": now,
                "expiresAt": now + 30 * 86400,
            }
        )
        self._events_table().put_item(Item=item)

    def mark_paid_if_pending(self, charge_id: str, tx_id: str, date_paid: int) -> bool:
        """Conditionally transition a PENDING charge to PAID; returns False on race."""
        now = self._now()
        try:
            self._charges_table().update_item(
                Key={"chargeId": charge_id},
                UpdateExpression=(
                    "SET #s = :paid, transactionId = :tx, datePaid = :dp, "
                    "updatedAt = :now, providerTxId = if_not_exists(providerTxId, :tx)"
                ),
                ConditionExpression="#s = :pending",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":paid": "PAID",
                    ":pending": "PENDING",
                    ":tx": tx_id,
                    ":dp": int(date_paid),
                    ":now": now,
                },
            )
            return True
        except ClientError as exc:
            if _is_conditional_check_failed(exc):
                return False
            raise

    def mark_review_required(
        self,
        charge_id: str,
        reason: str,
        tx_id: str,
        date_paid: int,
    ) -> bool:
        """Flag a non-PAID charge as REVIEW_REQUIRED without overwriting PAID status."""
        now = self._now()
        try:
            self._charges_table().update_item(
                Key={"chargeId": charge_id},
                UpdateExpression=(
                    "SET #s = :review, reviewReason = :reason, "
                    "transactionId = :tx, datePaid = :dp, updatedAt = :now"
                ),
                ConditionExpression="attribute_exists(chargeId) AND #s <> :paid",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":review": "REVIEW_REQUIRED",
                    ":paid": "PAID",
                    ":reason": reason,
                    ":tx": tx_id,
                    ":dp": int(date_paid),
                    ":now": now,
                },
            )
            return True
        except ClientError as exc:
            if _is_conditional_check_failed(exc):
                return False
            raise

    def append_anomaly(self, charge_id: str, anomaly: dict[str, Any]) -> None:
        """Append an anomaly entry to charge.anomalies without altering status."""
        now = self._now()
        self._charges_table().update_item(
            Key={"chargeId": charge_id},
            UpdateExpression=(
                "SET anomalies = list_append(if_not_exists(anomalies, :empty), :item), "
                "updatedAt = :now"
            ),
            ConditionExpression="attribute_exists(chargeId)",
            ExpressionAttributeValues={
                ":empty": [],
                ":item": [to_dynamodb(anomaly)],
                ":now": now,
            },
        )

    def record_callback_result(self, charge_id: str, success: bool, detail: str) -> None:
        """Persist the latest merchant callback delivery outcome on the charge."""
        now = self._now()
        self._charges_table().update_item(
            Key={"chargeId": charge_id},
            UpdateExpression=(
                "SET callbackDelivered = :ok, callbackDetail = :detail, "
                "callbackUpdatedAt = :now"
            ),
            ConditionExpression="attribute_exists(chargeId)",
            ExpressionAttributeValues={
                ":ok": bool(success),
                ":detail": str(detail)[:1000],
                ":now": now,
            },
        )
