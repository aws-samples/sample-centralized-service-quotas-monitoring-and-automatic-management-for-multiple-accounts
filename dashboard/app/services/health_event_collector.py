"""Health Event Collector — collects AWS_SERVICEQUOTAS_* Health events.

Assumes into customer accounts via a provided boto3 Session (obtained
with the customer role) and calls the AWS Health API in us-east-1
to retrieve quota-related Health events.  Each event is stored in
DynamoDB (HealthEvents table) using the event ARN as a natural
deduplication key (upsert semantics).

Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 5.1, 5.3, 6.1, 6.2
"""

from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

from app.models.db_client import DynamoDBClient

from app.services.quota_event_text import extract_request_id

logger = logging.getLogger(__name__)

# "auto-adjust", "auto adjust", "Automatic Management", "automatically
# increased" and the other forms AWS Health uses for the same words.
_AUTO_ADJUST_TEXT = re.compile(r"\bauto\w*[- ](?:adjust|management|increase)")


class HealthEventCollector:
    """Collect quota-related AWS Health events from customer accounts."""

    QUOTA_EVENT_TYPE_CODES = [
        "AWS_SERVICEQUOTAS_APPROACHING_THRESHOLD",
        "AWS_SERVICEQUOTAS_THRESHOLD_BREACH",
        "AWS_SERVICEQUOTAS_INCREASE_REQUEST_FAILED",
    ]

    # HealthEvents items expire 90 days after they were last stored.
    EVENT_TTL_SECONDS = 90 * 86400

    def __init__(self, db_client: DynamoDBClient) -> None:
        self._db_client = db_client
        # Per thread: the orchestrator processes accounts in parallel.
        self._local = threading.local()

    @property
    def last_collect_ok(self) -> bool:
        """True when this thread's last collect_events call had no API error."""
        local = getattr(self, "_local", None)
        return bool(getattr(local, "ok", False))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def collect_events(
        self, account_id: str, session: boto3.Session, since: datetime | None = None
    ) -> list[dict]:
        """Collect quota-related Health events for one account.

        Uses the AWS Health API in **us-east-1** (global service).
        Deduplicates by upserting on ``event_arn`` in the HealthEvents
        DynamoDB table.

        Parameters
        ----------
        account_id:
            The AWS account ID being queried.
        session:
            A boto3 Session already assumed into the target account.
        since:
            When set, only events updated after ``since - 1 hour`` are
            requested (``lastUpdatedTimes``); None reads every open event.
            :attr:`last_collect_ok` tells the caller whether the poll had no
            API error, so it can move its ``since`` forward.

        Returns
        -------
        list[dict]
            The collected event dicts (one per Health event).
        """
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        expires_ttl = int(now_dt.timestamp()) + self.EVENT_TTL_SECONDS
        collected: list[dict] = []
        api_error = False
        if not hasattr(self, "_local"):
            self._local = threading.local()
        self._local.ok = False

        try:
            health_client = session.client("health", region_name="us-east-1")

            # Fetch events filtered to SERVICE_QUOTAS type codes
            events: list[dict] = []
            paginator = health_client.get_paginator("describe_events")
            event_filter: dict = {
                "eventTypeCategories": ["accountNotification"],
                "services": ["SERVICEQUOTAS"],
            }
            if since is not None:
                event_filter["lastUpdatedTimes"] = [{"from": since - timedelta(hours=1)}]
            for page in paginator.paginate(filter=event_filter):
                events.extend(page.get("events", []))

            # Keep only the type codes we care about
            quota_events = [
                e for e in events
                if e.get("eventTypeCode", "") in self.QUOTA_EVENT_TYPE_CODES
            ]

            # Fetch descriptions for the filtered events
            event_arns = [e["arn"] for e in quota_events if "arn" in e]
            descriptions: dict[str, str] = {}
            affected_entities: dict[str, list[dict]] = {}
            entity_errors: dict[str, str] = {}
            if event_arns:
                try:
                    # describe_event_details accepts max 10 ARNs at a time
                    for i in range(0, len(event_arns), 10):
                        batch = event_arns[i : i + 10]
                        detail_resp = health_client.describe_event_details(
                            eventArns=batch
                        )
                        for detail in detail_resp.get("successfulSet", []):
                            arn = detail.get("event", {}).get("arn", "")
                            desc = detail.get("eventDescription", {}).get(
                                "latestDescription", ""
                            )
                            if arn:
                                descriptions[arn] = desc
                except ClientError as exc:
                    api_error = True
                    logger.warning(
                        "Error fetching Health event details for account %s: %s",
                        account_id,
                        exc,
                    )

                # Fetch affected entities for each event — contains the REAL
                # quota name, service, and utilization percentage
                try:
                    for i in range(0, len(event_arns), 10):
                        batch = event_arns[i : i + 10]
                        for arn in batch:
                            # Read every page, and
                            # remember a failed read instead of ignoring it.
                            try:
                                entities = []
                                paginator = health_client.get_paginator("describe_affected_entities")
                                for page in paginator.paginate(filter={"eventArns": [arn]}):
                                    entities.extend(page.get("entities", []))
                                if entities:
                                    affected_entities[arn] = entities
                            except ClientError as exc:
                                entity_errors[arn] = exc.response.get("Error", {}).get("Code", "") or "error"
                                logger.warning(
                                    "Account %s: affected entities unavailable for %s (%s)",
                                    account_id, arn, entity_errors[arn],
                                )
                except ClientError as exc:
                    api_error = True
                    logger.warning(
                        "Error fetching affected entities for account %s: %s",
                        account_id,
                        exc,
                    )

            # Store each event in DynamoDB (upsert by event_arn)
            for event in quota_events:
                event_arn = event.get("arn", "")
                start_time = event.get("startTime")
                end_time = event.get("endTime")

                # Parse affected entities for real quota details
                entities = affected_entities.get(event_arn, [])
                parsed_entities = []
                for entity in entities:
                    entity_value = entity.get("entityValue", "")
                    parsed = self._parse_entity_value(entity_value)
                    if parsed:
                        parsed["entity_url"] = entity.get("entityUrl", "")
                        parsed["aws_account_id"] = entity.get("awsAccountId", account_id)
                        parsed_entities.append(parsed)

                last_updated_time = event.get("lastUpdatedTime")
                item: dict = {
                    "event_arn": event_arn,
                    "account_id": account_id,
                    # Health's own change time, used for the
                    # notification version and max-age cutoff.
                    "last_updated_time": (
                        last_updated_time.isoformat()
                        if hasattr(last_updated_time, "isoformat")
                        else (last_updated_time or "")
                    ),
                    "description": descriptions.get(
                        event_arn, event.get("eventTypeCode", "")
                    ),
                    "service": event.get("service", ""),
                    "region": event.get("region", ""),
                    "type_code": event.get("eventTypeCode", ""),
                    "status_code": event.get("statusCode", ""),
                    "start_time": (
                        start_time.isoformat() if start_time else ""
                    ),
                    "end_time": end_time.isoformat() if end_time else "",
                    "affected_entities": parsed_entities,
                    "entities_status": (
                        "failed" if event_arn in entity_errors
                        else "ok" if parsed_entities else "none"
                    ),
                    "last_updated": now,
                    "expires_ttl": expires_ttl,
                }
                self._db_client.put_health_event(item)
                collected.append(item)

            logger.info(
                "Collected %d quota Health events for account %s",
                len(collected),
                account_id,
            )
            self._local.ok = not api_error and not entity_errors

        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code", "")
            if error_code == "SubscriptionRequiredException":
                logger.info(
                    "Account %s lacks Business/Enterprise support — "
                    "skipping Health event collection",
                    account_id,
                )
            else:
                logger.error(
                    "Health API error for account %s: %s", account_id, exc
                )
        except Exception as exc:
            logger.error(
                "Unexpected error collecting Health events for account %s: %s",
                account_id,
                exc,
            )

        return collected

    # ------------------------------------------------------------------
    # Static helpers
    # ------------------------------------------------------------------

    @staticmethod
    def is_auto_adjustable(event: dict) -> bool:
        """Determine if the quota referenced in a Health event is auto-adjustable.

        Heuristic:
        - ``INCREASE_REQUEST_FAILED`` → the auto-adjust was attempted but
          failed, so the quota *was* auto-adjustable.  Return ``True``.
        - ``APPROACHING_THRESHOLD`` / ``THRESHOLD_BREACH`` → check if the
          event description mentions auto-adjust, Automatic Management or an
          automatic increase, in any spelling that starts with "auto"
          (``_AUTO_ADJUST_TEXT``).

        Parameters
        ----------
        event:
            A Health event dict (as stored in DynamoDB or returned by the
            Health API).

        Returns
        -------
        bool
        """
        type_code = event.get("type_code", "") or event.get("eventTypeCode", "")

        if type_code == "AWS_SERVICEQUOTAS_INCREASE_REQUEST_FAILED":
            return True

        description = (event.get("description", "") or "").lower()
        return bool(_AUTO_ADJUST_TEXT.search(description))

    @staticmethod
    def parse_event_details(event: dict) -> dict:
        """Extract structured fields from a Health event.

        First checks ``affected_entities`` for real quota data from the
        AWS Health affected-entities API.  Falls back to regex parsing
        of the event description if no affected entities are available.

        Parameters
        ----------
        event:
            A Health event dict (with optional ``affected_entities`` list).

        Returns
        -------
        dict
            Keys: ``service_code``, ``quota_name``, ``utilization_pct``,
            ``region``, ``parser_status``.
            ``parser_status`` is ``"resolved"`` when real data was found,
            or ``"needs_investigation"`` when only fallback parsing was used.
        """
        region = event.get("region", "") or ""

        # PREFERRED: Use affected entities (real data from AWS Health API)
        entities = event.get("affected_entities", [])
        if entities:
            # Use the first entity with valid parsed data
            for entity in entities:
                if entity.get("service_code") and entity.get("quota_name"):
                    return {
                        "service_code": entity["service_code"],
                        "quota_name": entity["quota_name"],
                        # None = not reported, which is not the same as 0%.
                        "utilization_pct": entity.get("utilization_pct"),
                        "region": region,
                        "parser_status": "resolved",
                        "request_id": entity.get("request_id")
                        or extract_request_id(event.get("description", "") or ""),
                    }

        # FALLBACK: Parse from description (may produce invalid names)
        service_code = (
            event.get("service", "") or event.get("service_code", "")
        ).lower()
        if service_code == "servicequotas":
            service_code = "servicequotas"

        description = event.get("description", "") or ""
        quota_name = ""
        utilization_pct = None

        # Try to extract quota name from description
        quota_match = re.search(
            r"(?:quota|limit)\s+['\"]?([^'\",.]+)['\"]?", description, re.IGNORECASE
        )
        if quota_match:
            quota_name = quota_match.group(1).strip()

        # Try to extract utilization percentage
        pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", description)
        if pct_match:
            utilization_pct = Decimal(pct_match.group(1))

        # Detect invalid/non-actionable quota names
        invalid_names = [
            "name | utilization percentage",
            "utilization percentage",
            "quota name",
        ]
        # A quota read from the free-text
        # description is never confirmed. Only affected entities confirm it.
        parser_status = "needs_investigation"
        if not quota_name or quota_name.lower() in invalid_names or "|" in quota_name:
            quota_name = quota_name if quota_name and "|" not in quota_name else "unidentified"

        return {
            "service_code": service_code,
            "quota_name": quota_name,
            "utilization_pct": utilization_pct,
            "region": region,
            "parser_status": parser_status,
            "request_id": extract_request_id(description),
        }

    @staticmethod
    def _parse_entity_value(entity_value: str) -> dict | None:
        """Parse an AWS Health affected entity value string.

        Expected format:
            ``Service: rds | Quota Name: Subnets per DB subnet group | Utilization: 80.0%``

        Returns
        -------
        dict | None
            Dict with ``service_code``, ``quota_name``, ``utilization_pct``
            or None if parsing fails.
        """
        if not entity_value:
            return None

        try:
            # Parse "Service: X | Quota Name: Y | Utilization: Z%"
            service_match = re.search(r"Service:\s*([^|]+)", entity_value)
            quota_match = re.search(r"Quota Name:\s*([^|]+)", entity_value)
            util_match = re.search(r"Utilization:\s*([\d.]+)%?", entity_value)

            if service_match and quota_match:
                return {
                    "service_code": service_match.group(1).strip().lower(),
                    "quota_name": quota_match.group(1).strip(),
                    "utilization_pct": Decimal(util_match.group(1)) if util_match else None,
                    # Kept for INCREASE_REQUEST_FAILED events.
                    "request_id": extract_request_id(entity_value),
                }
        except (ValueError, AttributeError):
            pass

        return None

    @staticmethod
    def classify_event(type_code: str, is_auto_adjustable: bool) -> str:
        """Classify a Health event as happy or unhappy path.

        This is a **pure function** — no side-effects, no API calls.

        Rules:
        - ``APPROACHING_THRESHOLD`` or ``THRESHOLD_BREACH`` + auto-adjustable
          → ``"happy_path"``
        - ``APPROACHING_THRESHOLD`` or ``THRESHOLD_BREACH`` + NOT
          auto-adjustable → ``"unhappy_path"``
        - ``INCREASE_REQUEST_FAILED`` (regardless) → ``"unhappy_path"``

        Parameters
        ----------
        type_code:
            The Health event type code (e.g.
            ``"AWS_SERVICEQUOTAS_APPROACHING_THRESHOLD"``).
        is_auto_adjustable:
            Whether the quota is auto-adjustable.

        Returns
        -------
        str
            ``"happy_path"`` or ``"unhappy_path"``.
        """
        if type_code == "AWS_SERVICEQUOTAS_INCREASE_REQUEST_FAILED":
            return "unhappy_path"

        if type_code in (
            "AWS_SERVICEQUOTAS_APPROACHING_THRESHOLD",
            "AWS_SERVICEQUOTAS_THRESHOLD_BREACH",
        ):
            return "happy_path" if is_auto_adjustable else "unhappy_path"

        # Fallback for unknown type codes
        return "unhappy_path"
