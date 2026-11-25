"""SNS Publisher — publishes structured notifications to SNS topics.

Encapsulates all Amazon SNS publishing logic for the QuotaWarden pipeline.
Publishes JSON messages to two topics: health events (informational) and
alerts (action-required). Failures are logged but never interrupt the
pipeline.

Requirements: 2.1–2.4, 3.1–3.5, 4.1–4.6, 5.1–5.4, 6.1–6.4, 8.1–8.3
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)


class SNSPublisher:
    """Publish structured notification messages to SNS topics."""

    def __init__(self, health_topic_arn: str, alerts_topic_arn: str) -> None:
        """Initialize with topic ARNs.

        Creates a boto3 SNS client only if at least one ARN is non-empty.
        """
        self._health_topic_arn = health_topic_arn
        self._alerts_topic_arn = alerts_topic_arn
        self._client = None

        if health_topic_arn or alerts_topic_arn:
            self._client = boto3.client("sns")

    def publish(self, topic: str, message: dict, subject: str) -> dict:
        """Publish a notification message to the specified topic.

        Parameters
        ----------
        topic:
            ``"health"`` or ``"alerts"``.
        message:
            Notification_Message dict with required fields.
        subject:
            SNS message subject string.

        Returns
        -------
        dict
            ``{"status": "published"|"failed"|"skipped", "message_id": str|None}``
        """
        topic_arn = (
            self._health_topic_arn if topic == "health"
            else self._alerts_topic_arn
        )

        if not topic_arn:
            logger.debug(
                "SNS publish skipped — %s topic ARN is empty", topic
            )
            return {"status": "skipped", "message_id": None}

        if self._client is None:
            logger.debug("SNS client not initialised — skipping publish")
            return {"status": "skipped", "message_id": None}

        try:
            response = self._client.publish(
                TopicArn=topic_arn,
                Message=json.dumps(message),
                Subject=subject[:100],  # SNS subject max 100 chars
            )
            message_id = response.get("MessageId", "")
            logger.info(
                "SNS published to %s topic (MessageId=%s, event_type=%s, account=%s)",
                topic,
                message_id,
                message.get("event_type", ""),
                message.get("account_id", ""),
            )
            return {"status": "published", "message_id": message_id}

        except ClientError as exc:
            logger.error(
                "SNS ClientError publishing to %s topic (account=%s, event_type=%s): %s",
                topic,
                message.get("account_id", ""),
                message.get("event_type", ""),
                exc,
            )
            return {"status": "failed", "message_id": None}

        except Exception as exc:
            logger.error(
                "SNS unexpected error publishing to %s topic (account=%s, event_type=%s): %s",
                topic,
                message.get("account_id", ""),
                message.get("event_type", ""),
                exc,
            )
            return {"status": "failed", "message_id": None}

    @staticmethod
    def build_message(
        event_type: str,
        account_id: str,
        customer_name: str,
        service: str,
        quota_name: str,
        description: str,
        severity: str,
        region: str = "",
    ) -> dict:
        """Build a structured Notification_Message dict.

        Returns a dict with all required fields including an
        ISO 8601 UTC timestamp. Includes ``region`` when provided.
        """
        msg = {
            "event_type": event_type,
            "account_id": account_id,
            "customer_name": customer_name,
            "service": service,
            "quota_name": quota_name,
            "description": description,
            "timestamp": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "severity": severity,
        }
        if region:
            msg["region"] = region
        return msg

    @staticmethod
    def determine_topic(classification: str, event_context: str) -> str:
        """Map event classification to topic selector.

        Returns ``"health"`` or ``"alerts"``.
        """
        health_classifications = {
            ("happy_path", "resolved"),
            ("happy_path", "in_progress"),
            ("happy_path", ""),
            ("remediation", "am_re_enabled"),
            ("remediation", ""),
        }

        if (classification, event_context) in health_classifications:
            return "health"
        if classification in ("happy_path", "remediation"):
            return "health"

        return "alerts"

    @staticmethod
    def determine_severity(classification: str, event_context: str) -> str:
        """Map event classification to severity level.

        Returns ``"info"``, ``"warning"``, or ``"critical"``.
        """
        if classification in ("happy_path", "remediation"):
            return "info"
        if classification == "compliance" and event_context == "non_compliant":
            return "warning"
        # unhappy_path, adjustment_failure, etc.
        return "critical"
