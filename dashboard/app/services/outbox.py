"""Outbox: notifications queued for the hourly digest.

Every SNS, Slack and Jira notification from the scheduler (and the quota
collector's ``quota_alert`` / ``baseline`` items) becomes one item in the
``Outbox`` table. ``digest_sender.send_digests`` sends them once an hour,
one message per channel (per SNS topic), so a fleet-wide event never turns
into thousands of messages.

Item shape: ``pk = "channel#<sns|slack|jira>"``,
``sk = "<iso created_at>#<uuid4>"``, ``severity``, ``account_id``,
``region``, ``kind``, ``payload``, ``sent`` (bool), ``expires_ttl`` (+7 days).
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from app.services.sns_publisher import SNSPublisher

logger = logging.getLogger(__name__)

TABLE = "Outbox"
CHANNELS = ("sns", "slack", "jira")
TTL_SECONDS = 7 * 86400


def _pk(channel: str) -> str:
    if channel not in CHANNELS:
        raise ValueError(f"unknown Outbox channel: {channel!r}")
    return f"channel#{channel}"


def enqueue(
    db,
    channel: str,
    *,
    severity: str,
    account_id: str = "",
    region: str = "",
    kind: str,
    payload: dict,
) -> str:
    """Write one unsent item and return its sort key. Raises on failure."""
    now = datetime.now(timezone.utc)
    sk = f"{now.isoformat()}#{uuid.uuid4()}"
    db.put_item(TABLE, {
        "pk": _pk(channel),
        "sk": sk,
        "severity": severity or "",
        "account_id": account_id or "",
        "region": region or "",
        "kind": kind,
        "payload": payload,
        "sent": False,
        "expires_ttl": int(now.timestamp()) + TTL_SECONDS,
    })
    return sk


def unsent(db, channel: str, limit: int = 1000) -> list[dict]:
    """Unsent items of *channel*, oldest first, at most *limit*."""
    table = db._table(TABLE)
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("pk").eq(_pk(channel)),
        "FilterExpression": Attr("sent").eq(False),
        "ScanIndexForward": True,
    }
    items: list[dict] = []
    while len(items) < limit:
        resp = table.query(**kwargs)
        items.extend(resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return items[:limit]


def mark_sent(db, channel: str, sks, *, result: str = "sent") -> int:
    """Mark items sent (never recreates an expired item). Returns the count."""
    table = db._table(TABLE)
    now = datetime.now(timezone.utc).isoformat()
    marked = 0
    for sk in sks:
        try:
            table.update_item(
                Key={"pk": _pk(channel), "sk": sk},
                UpdateExpression="SET #s = :t, sent_at = :now, send_result = :r",
                ConditionExpression="attribute_exists(pk)",
                ExpressionAttributeNames={"#s": "sent"},
                ExpressionAttributeValues={":t": True, ":now": now, ":r": result},
            )
            marked += 1
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
    return marked


class OutboxSNSPublisher(SNSPublisher):
    """``SNSPublisher`` whose ``publish`` enqueues instead of sending.

    Same return shape: ``published`` (``message_id = "outbox:<sk>"``) once
    the item is written, ``skipped`` when the topic is not configured,
    ``failed`` when the enqueue raised. The static message helpers are
    inherited.
    """

    def __init__(self, db, health_topic_arn: str, alerts_topic_arn: str) -> None:
        # No SNS client: the digest sender owns it.
        self._db = db
        self._health_topic_arn = health_topic_arn
        self._alerts_topic_arn = alerts_topic_arn
        self._client = None

    def publish(self, topic: str, message: dict, subject: str) -> dict:
        topic_arn = self._health_topic_arn if topic == "health" else self._alerts_topic_arn
        if not topic_arn:
            return {"status": "skipped", "message_id": None}
        try:
            sk = enqueue(
                self._db, "sns",
                severity=str(message.get("severity", "")),
                account_id=str(message.get("account_id", "")),
                region=str(message.get("region", "")),
                kind=str(message.get("event_type", "") or "event"),
                payload={"topic": "health" if topic == "health" else "alerts",
                         "subject": subject[:100], "message": message},
            )
        except Exception as exc:
            logger.error("Outbox enqueue failed for the %s topic (account=%s): %s",
                         topic, message.get("account_id", ""), exc)
            return {"status": "failed", "message_id": None}
        return {"status": "published", "message_id": f"outbox:{sk}"}
