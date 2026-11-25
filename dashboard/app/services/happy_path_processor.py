"""Happy Path Processor — processes auto-adjustable quota Health events.

When AWS Service Quotas Automatic Management successfully auto-adjusts
(or is in the process of auto-adjusting) a quota, this processor creates
or updates a ``QuotaWardenRecord`` in DynamoDB with the appropriate happy
path status.

Status mapping:
- event_status ``"closed"`` → ``"happy_path_resolved"``
- event_status ``"open"`` + ``APPROACHING_THRESHOLD`` or
  ``THRESHOLD_BREACH`` → ``"happy_path_in_progress"``

Requirements: 5.1, 5.2, 5.3, 5.4
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal

from app.models.db_client import DynamoDBClient
from app.services.health_event_collector import HealthEventCollector

logger = logging.getLogger(__name__)


class HappyPathProcessor:
    """Process happy-path (auto-adjustable) quota Health events."""

    def __init__(self, db_client: DynamoDBClient) -> None:
        self._db_client = db_client

    def process_event(
        self,
        account_id: str,
        event: dict,
        *,
        notified_version: str | None = None,
    ) -> dict:
        """Create or update a QuotaWardenRecord with happy path status.

        ``notified_version`` is carried into the record so
        the orchestrator's atomic notification claim survives this write.

        Uses :meth:`HealthEventCollector.parse_event_details` to extract
        structured fields from the raw Health event, then persists the
        record in the ``QuotaWardenRecords`` DynamoDB table.

        Parameters
        ----------
        account_id:
            The AWS account ID the event belongs to.
        event:
            A Health event dict (as stored in DynamoDB or returned by
            the Health API).

        Returns
        -------
        dict
            The stored QuotaWardenRecord as a plain dict.
        """
        now = datetime.now(timezone.utc).isoformat()

        details = HealthEventCollector.parse_event_details(event)

        event_status = (
            event.get("status_code", "") or event.get("statusCode", "")
        )
        event_type_code = (
            event.get("type_code", "") or event.get("eventTypeCode", "")
        )

        path_status = self.determine_path_status(event_status, event_type_code)

        service_code = details["service_code"]
        region = details["region"]
        quota_name = details["quota_name"]

        # Build the composite sort key
        quota_key = f"{service_code}#{quota_name}#{region}"

        record: dict = {
            "account_id": account_id,
            "quota_key": quota_key,
            "service_code": service_code,
            "service_name": service_code,
            "quota_name": quota_name,
            "region": region,
            "utilization_pct": (Decimal(str(details["utilization_pct"])) if details["utilization_pct"] is not None else None),
            "path_status": path_status,
            "event_arn": event.get("event_arn", "") or event.get("arn", ""),
            "event_type": event_type_code,
            # Latest collector reading when Health gave none.
            "collector_reading": (
                event.get("collector_reading") if details["utilization_pct"] is None else None
            ),
            "jira_ticket_key": None,
            "slack_message_ts": None,
            "last_event_time": (
                event.get("last_updated_time", "")
                or event.get("start_time", "")
                or event.get("startTime", "")
                or now
            ),
            "last_updated": now,
        }
        if notified_version is not None:
            record["notified_version"] = notified_version

        self._db_client.merge_item(
            "QuotaWardenRecords", {"account_id": account_id, "quota_key": quota_key}, record
        )

        logger.info(
            "Happy path record stored for account %s, quota %s — status: %s",
            account_id,
            quota_key,
            path_status,
        )

        return record

    @staticmethod
    def determine_path_status(event_status: str, event_type_code: str) -> str:
        """Map event status and type code to a happy-path status string.

        This is a **pure function** — no side-effects, no API calls.

        Rules:
        - ``event_status`` is ``"closed"`` → ``"happy_path_resolved"``
        - ``event_status`` is ``"open"`` and ``event_type_code`` is
          ``APPROACHING_THRESHOLD`` or ``THRESHOLD_BREACH``
          → ``"happy_path_in_progress"``

        Parameters
        ----------
        event_status:
            The Health event status (e.g. ``"open"``, ``"closed"``).
        event_type_code:
            The Health event type code (e.g.
            ``"AWS_SERVICEQUOTAS_APPROACHING_THRESHOLD"``).

        Returns
        -------
        str
            ``"happy_path_resolved"`` or ``"happy_path_in_progress"``.
        """
        if event_status == "closed":
            return "happy_path_resolved"

        if event_type_code in (
            "AWS_SERVICEQUOTAS_APPROACHING_THRESHOLD",
            "AWS_SERVICEQUOTAS_THRESHOLD_BREACH",
        ):
            return "happy_path_in_progress"

        # Fallback for open events with unrecognised type codes
        return "happy_path_in_progress"
