"""Unhappy Path Processor — processes non-auto-adjustable quota Health events.

When a quota threshold alert fires for a quota that cannot be auto-adjusted,
this processor:
1. Creates a ``QuotaWardenRecord`` in DynamoDB with status ``"unhappy_path_alert"``.
2. Sends a Slack notification via webhook.
3. Creates a Jira ticket for manual follow-up.
4. Stores the Slack message timestamp and Jira ticket key in the record.

Which events notify is decided per quota by the orchestrator
(``notification_gate.decide``); a channel already delivered for a version is
not sent again. ``notify_record`` sends reminders and retries from the
stored record.

Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal

from app.clients.jira_client import JiraClient
from app.models.db_client import DynamoDBClient
from app.services.health_event_collector import HealthEventCollector
from app.services.quota_event_text import action_text, event_kind, headline, utilization_text
logger = logging.getLogger(__name__)


def _pct_text(value) -> str:
    """"unknown" when Health didn't report utilization (not 0%)."""
    return "unknown" if value is None else f"{value}%"

# Placeholder tokens used in example parameter files that must be treated
# as "not configured" rather than a real destination.
_PLACEHOLDER_TOKENS = frozenset({"placeholder", "todo", "changeme", "none", "n/a"})


def _clean_notification_url(url: str | None) -> str:
    """Return a usable webhook URL, or "" if unset/placeholder/non-URL.

    Example parameter files ship literal values like "placeholder"; posting to
    those on startup produces noisy failures. Only an https URL is treated as
    configured: a webhook URL is a credential and never goes over plain HTTP.
    """
    value = (url or "").strip()
    if not value or value.lower() in _PLACEHOLDER_TOKENS:
        return ""
    if not value.lower().startswith("https://"):
        return ""
    return value


def require_https(url: str) -> str:
    """Return *url* if its scheme is https, else raise ValueError.

    Guards every urlopen call: no file:, ftp: or plain-http URL is ever opened.
    """
    if urllib.parse.urlsplit(str(url or "")).scheme.lower() != "https":
        raise ValueError("Refusing a non-https URL")
    return url


# Slack HTTP 429 handling: wait Retry-After (capped), at most 3 attempts.
SLACK_MAX_ATTEMPTS = 3
SLACK_MAX_RETRY_AFTER = 60
SLACK_5XX_RETRIES = 2


def _slack_ref(resp) -> str:
    """The Slack ``ts`` when the response is JSON with one, else the body."""
    body = resp.read().decode()
    try:
        data = json.loads(body)
        if isinstance(data, dict):
            return str(data.get("ts", body))
    except (json.JSONDecodeError, ValueError):
        pass
    return body


def post_slack(url: str, payload: dict, *, sleep=None) -> str | None:
    """POST *payload* to a Slack webhook.

    Returns the response reference (``ts`` or body, possibly "") when Slack
    accepted it, None when it did not. HTTP 429 waits ``Retry-After``
    seconds (at most 60) and tries again, at most 3 attempts in all; other
    4xx are not retried; 5xx are retried twice after 2 s.
    """
    sleep = sleep or time.sleep
    try:
        require_https(url)
    except ValueError:
        logger.error("Slack webhook URL is not https; not sent")
        return None
    data = json.dumps(payload, default=str).encode()
    attempts_429 = 0
    retries_5xx = 0
    while True:
        try:
            req = urllib.request.Request(
                require_https(url), data=data, headers={"Content-Type": "application/json"},
                method="POST",
            )
            # B310 reviewed: require_https() above allows only the https scheme.
            with urllib.request.urlopen(req, timeout=10) as resp:  # nosec B310
                return _slack_ref(resp)
        except urllib.error.HTTPError as exc:
            status = exc.code
            if status == 429:
                attempts_429 += 1
                if attempts_429 >= SLACK_MAX_ATTEMPTS:
                    logger.error("Slack webhook rate limited %d times; giving up", attempts_429)
                    return None
                try:
                    wait = int((exc.headers or {}).get("Retry-After") or 1)
                except (TypeError, ValueError):
                    wait = 1
                wait = max(0, min(wait, SLACK_MAX_RETRY_AFTER))
                logger.warning("Slack webhook HTTP 429; retrying in %d s", wait)
                sleep(wait)
                continue
            if 400 <= status < 500:
                logger.error("Slack webhook HTTP %d error — not retrying: %s", status, exc)
                return None
            if retries_5xx < SLACK_5XX_RETRIES:
                retries_5xx += 1
                logger.warning(
                    "Slack webhook HTTP %d error — retrying (attempt %d/%d)",
                    status, retries_5xx, SLACK_5XX_RETRIES,
                )
                sleep(2)
                continue
            logger.error("Slack webhook failed after retries: %s", exc)
            return None
        except (urllib.error.URLError, OSError) as exc:
            if retries_5xx and retries_5xx < SLACK_5XX_RETRIES:
                retries_5xx += 1
                sleep(2)
                continue
            logger.error("Slack webhook connection error: %s", exc)
            return None


class UnhappyPathProcessor:
    """Process unhappy-path (non-auto-adjustable) quota Health events."""

    def __init__(
        self,
        db_client: DynamoDBClient,
        slack_webhook_url: str,
        jira_client: JiraClient,
        outbox=None,
    ) -> None:
        self._db_client = db_client
        # With an outbox (a DynamoDBClient), Slack and Jira sends are
        # queued for the hourly digest and return "outbox:<sk>" references.
        self._outbox = outbox
        # Treat placeholder / non-URL values as "disabled" so a restart
        # with example parameters does not attempt to POST to a bogus endpoint.
        self._slack_webhook_url = _clean_notification_url(slack_webhook_url)
        self._jira_client = jira_client

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def process_event(
        self,
        account_id: str,
        event: dict,
        customer_name: str,
        *,
        notify: bool = True,
        notified_version: str | None = None,
        channels: set[str] | None = None,
    ) -> dict:
        """Create a QuotaWardenRecord, send Slack notification, create Jira ticket.

        Deduplicates by checking whether an existing record for this
        event ARN already has ``slack_message_ts`` or ``jira_ticket_key``
        populated.

        When ``notify`` is False (unchanged event, lost the
        atomic claim, or older than the max event age) the record is refreshed
        but no Slack/Jira notification is attempted. ``notified_version`` is
        written into the record so the orchestrator's claim marker survives
        this full-item write.

        Parameters
        ----------
        account_id:
            The AWS account ID the event belongs to.
        event:
            A Health event dict.
        customer_name:
            Human-readable customer name for notifications.

        Returns
        -------
        dict
            The stored QuotaWardenRecord as a plain dict.
        """
        now = datetime.now(timezone.utc).isoformat()

        # ``channels`` lists what to send. A new
        # version sends everything; a retry sends only channels that failed.
        if channels is None:
            channels = {"slack", "jira"} if notify else set()
        notify = bool(channels)
        details = HealthEventCollector.parse_event_details(event)
        event_arn = event.get("event_arn", "") or event.get("arn", "")

        service_code = details["service_code"]
        service_name = service_code
        quota_name = details["quota_name"]
        region = details["region"]
        utilization_pct = details["utilization_pct"]
        parser_status = details.get("parser_status", "resolved")
        quota_key = f"{service_code}#{quota_name}#{region}"
        # Event type, request ID and the collector's reading.
        type_code = event.get("type_code", "") or event.get("eventTypeCode", "")
        request_id = details.get("request_id")
        collector_reading = event.get("collector_reading") if utilization_pct is None else None

        # Check for existing record to support deduplication
        existing = self._db_client.get_item(
            "QuotaWardenRecords",
            {"account_id": account_id, "quota_key": quota_key},
        )

        already_has_slack = bool(
            existing and existing.get("slack_message_ts")
        )
        already_has_jira = bool(
            existing and existing.get("jira_ticket_key")
        )
        # A stored Slack/Jira reference only means
        # "already sent" for the version it was sent for. A new version of the
        # event posts to Slack again and comments on the existing Jira ticket.
        existing_ticket = existing.get("jira_ticket_key") if already_has_jira else None
        existing_slack = existing.get("slack_message_ts") if already_has_slack else None
        if notified_version is not None:
            already_has_slack = self._delivered(existing, "slack", notified_version)
            already_has_jira = self._delivered(existing, "jira", notified_version)

        # STEP 1: Write the QuotaWardenRecords row FIRST (always succeeds)
        # Notifications are best-effort side effects — record must persist
        # regardless of Slack/Jira availability.
        record: dict = {
            "account_id": account_id,
            "quota_key": quota_key,
            "service_code": service_code,
            "service_name": service_name,
            "quota_name": quota_name,
            "region": region,
            "utilization_pct": Decimal(str(utilization_pct)) if utilization_pct is not None else None,
            "path_status": "needs_investigation" if parser_status == "needs_investigation" else "unhappy_path_alert",
            "parser_status": parser_status,
            "event_arn": event_arn,
            "event_type": type_code,
            "request_id": request_id,
            "collector_reading": collector_reading,
            "jira_ticket_key": existing_ticket,
            "slack_message_ts": (existing or {}).get("slack_message_ts"),
            "notification_status": (
                "pending" if notify
                else (existing or {}).get("notification_status") or "suppressed"
            ),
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

        # Manual resolution from the dashboard holds while AWS keeps returning
        # the same version of the event. A new version (status change or a new
        # AWS update) reopens the record as unhappy_path_alert.
        if (
            existing
            and existing.get("path_status") == "unhappy_path_resolved"
            and existing.get("resolved_version")
            and existing.get("resolved_version") == (notified_version or existing.get("notified_version"))
            and record["path_status"] == "unhappy_path_alert"
        ):
            record["path_status"] = "unhappy_path_resolved"
            notify = False
            channels = set()
        elif existing and existing.get("resolved_version"):
            record["resolved_version"] = None
            record["reopened_at"] = now

        record_key = {"account_id": account_id, "quota_key": quota_key}
        self._db_client.merge_item("QuotaWardenRecords", record_key, record)

        if not notify:
            logger.info(
                "Unhappy path record refreshed without notification for "
                "account %s, quota %s (unchanged or older than max age)",
                account_id, quota_key,
            )
            return record

        logger.info(
            "Unhappy path record stored for account %s, quota %s (parser_status=%s)",
            account_id, quota_key, parser_status,
        )

        # STEP 2: Send Slack notification (best-effort)
        # Skip notifications entirely if parser couldn't identify the real quota
        slack_message_ts: str | None = record.get("slack_message_ts")
        if parser_status == "needs_investigation":
            logger.info(
                "Skipping notifications for %s — parser could not identify real quota",
                event_arn,
            )
            record["notification_status"] = "skipped_needs_investigation"
            self._db_client.merge_item("QuotaWardenRecords", record_key, record)
            return record

        if "slack" in channels and not already_has_slack:
            slack_message_ts = None
            try:
                if self._outbox is not None:
                    slack_message_ts = self._enqueue_slack(
                        account_id, customer_name, service_name, quota_name, utilization_pct,
                        region=region, type_code=type_code, request_id=request_id,
                        collector_reading=collector_reading,
                    )
                else:
                    slack_message_ts = self._send_slack_notification(
                        account_id,
                        customer_name,
                        service_name,
                        quota_name,
                        utilization_pct,
                        region=region,
                        type_code=type_code,
                        request_id=request_id,
                        collector_reading=collector_reading,
                    )
            except Exception as exc:
                logger.warning("Slack notification failed (best-effort): %s", exc)
                slack_message_ts = None

        # STEP 3: Create Jira ticket (best-effort)
        jira_ticket_key: str | None = record.get("jira_ticket_key")
        if "jira" in channels and not already_has_jira:
            try:
                if self._jira_client:
                    summary = self.build_jira_summary(
                        service_name, quota_name, account_id, region=region,
                        type_code=type_code,
                    )
                    description = self.build_jira_description(
                        account_id,
                        customer_name,
                        service_name,
                        quota_name,
                        utilization_pct,
                        event_arn,
                        region=region,
                        event_time=record.get("last_event_time", ""),
                        type_code=type_code,
                        request_id=request_id,
                        collector_reading=collector_reading,
                    )
                    if self._outbox is not None:
                        # One digest ticket per account, sent hourly.
                        jira_ticket_key = self._enqueue(
                            "jira", account_id, region, type_code,
                            {"line": summary, "description": description},
                        )
                    elif existing_ticket:
                        # New version of the same quota event.
                        ok = self._jira_client.add_comment(
                            existing_ticket,
                            f"Updated AWS Health event (version {notified_version or 'new'}).\n\n"
                            + description,
                        )
                        jira_ticket_key = existing_ticket if ok else None
                    else:
                        jira_ticket_key = self._jira_client.create_issue(
                            summary, description
                        )
                    if not jira_ticket_key:
                        jira_ticket_key = None
                else:
                    logger.info("Jira client not configured — skipping ticket creation")
                    jira_ticket_key = None
            except Exception as exc:
                logger.warning("Jira ticket creation failed (best-effort): %s", exc)
                jira_ticket_key = None

        # STEP 4: Update record with notification results
        notification_status = "delivered"
        if not slack_message_ts and not jira_ticket_key:
            notification_status = "not_configured" if not self._slack_webhook_url and not self._jira_client else "failed"
        elif not slack_message_ts or not jira_ticket_key:
            notification_status = "partial"

        record["slack_message_ts"] = slack_message_ts or existing_slack
        record["jira_ticket_key"] = jira_ticket_key or existing_ticket
        record["notification_status"] = notification_status

        self._db_client.merge_item("QuotaWardenRecords", record_key, record)
        if notified_version:
            self._record_channel(record_key, notified_version, channels, "slack",
                                 bool(self._slack_webhook_url), slack_message_ts, already_has_slack)
            self._record_channel(record_key, notified_version, channels, "jira",
                                 bool(self._jira_client), jira_ticket_key, already_has_jira)

        logger.info(
            "Unhappy path notifications complete: account=%s, quota=%s "
            "(jira=%s, slack_ts=%s, status=%s)",
            account_id, quota_key,
            jira_ticket_key, slack_message_ts, notification_status,
        )

        return record

    def notify_record(
        self,
        record_key: dict,
        record: dict,
        customer_name: str,
        *,
        channels: set[str],
        version: str,
        reminder_days: int = 0,
    ) -> dict:
        """Send Slack and/or Jira for a stored Action required record.

        Used for a reminder (``reminder_days`` > 0: "still open" wording) and
        for a retry of a channel that failed. Jira never gets a new ticket for
        a reminder: with the Outbox the line goes to the account's digest
        ticket, without it a comment is added to the record's ticket. Each
        channel's outcome is stored for *version*. Returns {channel: ref}.
        """
        account_id = record_key["account_id"]
        service_name = record.get("service_name") or record.get("service_code", "")
        quota_name = record.get("quota_name", "")
        region = record.get("region", "")
        type_code = record.get("event_type", "") or ""
        request_id = record.get("request_id")
        utilization_pct = record.get("utilization_pct")
        collector_reading = record.get("collector_reading")
        lead = f"Reminder: still open after {reminder_days} days. " if reminder_days else ""
        results: dict[str, str | None] = {}
        if "slack" in channels:
            ref = None
            try:
                if not self._slack_webhook_url:
                    ref = None
                elif self._outbox is not None:
                    line = (
                        f"{lead}{headline(type_code)}: {customer_name} ({account_id})"
                        + (f" {region}" if region else "")
                        + f" {service_name} / {quota_name}, utilization "
                        + utilization_text(utilization_pct, collector_reading)
                    )
                    text = lead + self.build_slack_message(
                        account_id, customer_name, service_name, quota_name, utilization_pct,
                        region=region, type_code=type_code, request_id=request_id,
                        collector_reading=collector_reading,
                    )["text"]
                    ref = self._enqueue("slack", account_id, region, type_code,
                                        {"line": line, "text": text})
                else:
                    payload = self.build_slack_message(
                        account_id, customer_name, service_name, quota_name, utilization_pct,
                        region=region, type_code=type_code, request_id=request_id,
                        collector_reading=collector_reading,
                    )
                    if lead:
                        payload["text"] = lead + payload["text"]
                        payload["blocks"][0]["text"]["text"] = payload["text"]
                    ref = self._post_slack(payload) or None
            except Exception as exc:
                logger.warning("Slack notification failed (best-effort): %s", exc)
                ref = None
            results["slack"] = ref
            self._record_channel(record_key, version, channels, "slack",
                                 bool(self._slack_webhook_url), ref, False)
        if "jira" in channels:
            ref = None
            try:
                if self._jira_client:
                    summary = self.build_jira_summary(service_name, quota_name, account_id,
                                                      region=region, type_code=type_code)
                    description = lead + self.build_jira_description(
                        account_id, customer_name, service_name, quota_name, utilization_pct,
                        record.get("event_arn", ""), region=region,
                        event_time=record.get("last_event_time", ""), type_code=type_code,
                        request_id=request_id, collector_reading=collector_reading,
                    )
                    ticket = record.get("jira_ticket_key")
                    if self._outbox is not None:
                        ref = self._enqueue("jira", account_id, region, type_code,
                                            {"line": lead + summary, "description": description})
                    elif ticket and not str(ticket).startswith("outbox:"):
                        ref = ticket if self._jira_client.add_comment(ticket, description) else None
                    elif not reminder_days:
                        ref = self._jira_client.create_issue(summary, description) or None
            except Exception as exc:
                logger.warning("Jira notification failed (best-effort): %s", exc)
                ref = None
            results["jira"] = ref
            self._record_channel(record_key, version, channels, "jira",
                                 bool(self._jira_client), ref, False)
        return results

    def post_text(self, text: str) -> bool | None:
        """Post a plain message to the Slack webhook.

        Returns None when Slack isn't configured, else whether it was accepted.
        """
        if not self._slack_webhook_url:
            return None
        try:
            return self._post_slack({"text": text}) is not None
        except Exception as exc:
            logger.warning("Slack message failed: %s", exc)
            return False

    def _post_slack(self, payload: dict) -> str | None:
        """POST to the webhook (429 Retry-After and 5xx retries); see post_slack."""
        return post_slack(self._slack_webhook_url, payload)

    def _enqueue(self, channel: str, account_id: str, region: str, type_code: str,
                 payload: dict) -> str:
        from app.services import outbox

        severity = "critical" if event_kind(type_code) == "increase_request_failed" else "warning"
        sk = outbox.enqueue(
            self._outbox, channel, severity=severity, account_id=account_id,
            region=region, kind="unhappy_path", payload=payload,
        )
        return f"outbox:{sk}"

    def _enqueue_slack(
        self, account_id: str, customer_name: str, service_name: str, quota_name: str,
        utilization_pct, *, region: str = "", type_code: str = "",
        request_id: str | None = None, collector_reading: dict | None = None,
    ) -> str | None:
        """Queue the Slack message for the digest; None when Slack is off."""
        if not self._slack_webhook_url:
            logger.warning("Slack webhook URL not configured — skipping notification")
            return None
        text = self.build_slack_message(
            account_id, customer_name, service_name, quota_name, utilization_pct,
            region=region, type_code=type_code, request_id=request_id,
            collector_reading=collector_reading,
        )["text"]
        line = (
            f"{headline(type_code)}: {customer_name} ({account_id})"
            + (f" {region}" if region else "")
            + f" {service_name} / {quota_name}, utilization "
            + utilization_text(utilization_pct, collector_reading)
        )
        return self._enqueue("slack", account_id, region, type_code,
                             {"line": line, "text": text})

    @staticmethod
    def _delivered(existing: dict | None, channel: str, version: str) -> bool:
        """True when ``channel`` already delivered this exact event version."""
        entry = (existing or {}).get(f"delivery_{channel}") or {}
        return entry.get("version") == version and entry.get("status") == "delivered"

    def _record_channel(self, record_key: dict, version: str, channels: set[str], channel: str,
                        configured: bool, ref: str | None, already_sent: bool) -> None:
        """Store this channel's outcome so a failed send is retried next cycle."""
        if channel not in channels:
            return
        if already_sent or ref:
            status = "delivered"
        elif not configured:
            status = "not_configured"
        else:
            status = "failed"
        try:
            self._db_client.record_delivery("QuotaWardenRecords", record_key, channel, version,
                                            status, str(ref) if ref else None)
        except Exception:
            logger.warning("Could not record %s delivery for %s", channel, record_key, exc_info=True)

    def resolve_event(self, account_id: str, quota_key: str) -> dict:
        """Close the Jira ticket and mark the record as resolved.

        Parameters
        ----------
        account_id:
            The AWS account ID.
        quota_key:
            The composite sort key (``service_code#quota_name#region``).

        Returns
        -------
        dict
            The updated QuotaWardenRecord, or ``{}`` if not found.
        """
        now = datetime.now(timezone.utc).isoformat()

        existing = self._db_client.get_item(
            "QuotaWardenRecords",
            {"account_id": account_id, "quota_key": quota_key},
        )
        if not existing:
            logger.warning(
                "No QuotaWardenRecord found for account %s, quota %s",
                account_id,
                quota_key,
            )
            return {}

        jira_key = existing.get("jira_ticket_key")
        # An "outbox:" reference is a queued digest line, not a ticket.
        if jira_key and not str(jira_key).startswith("outbox:"):
            self._jira_client.close_issue(
                jira_key,
                "Quota event resolved — Health event closed.",
            )

        existing["path_status"] = "unhappy_path_resolved"
        existing["last_updated"] = now

        self._db_client.merge_item(
            "QuotaWardenRecords", {"account_id": account_id, "quota_key": quota_key}, existing
        )

        logger.info(
            "Resolved unhappy path record for account %s, quota %s",
            account_id,
            quota_key,
        )

        return existing

    # ------------------------------------------------------------------
    # Static helpers (pure functions)
    # ------------------------------------------------------------------

    @staticmethod
    def build_slack_message(
        account_id: str,
        customer_name: str,
        service_name: str,
        quota_name: str,
        utilization_pct: float,
        *,
        region: str = "",
        type_code: str = "",
        request_id: str | None = None,
        collector_reading: dict | None = None,
    ) -> dict:
        """Build a Slack Block Kit message payload.

        The title and the action depend on the event type,
        so a failed AWS-initiated increase does not read like a threshold alert.
        Missing utilization shows "unknown" plus the latest collector reading.
        """
        failed = event_kind(type_code) == "increase_request_failed"
        icon = ":x:" if failed else ":warning:"
        text = (
            f"{icon} *QuotaWarden: {headline(type_code)}*\n"
            f"*Customer:* {customer_name}\n"
            f"*Account:* {account_id}\n"
            f"*Service:* {service_name}\n"
            f"*Quota:* {quota_name}\n"
            + (f"*Region:* {region}\n" if region else "")
            + (f"*Request ID:* {request_id or 'not reported by AWS Health'}\n" if failed else "")
            + f"*Utilization:* {utilization_text(utilization_pct, collector_reading)}\n"
            + action_text(type_code, request_id=request_id)
        )
        return {
            "blocks": [
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": text},
                }
            ],
            "text": text,
        }

    @staticmethod
    def build_jira_summary(
        service_name: str, quota_name: str, account_id: str, *, region: str = "",
        type_code: str = "",
    ) -> str:
        """Build the Jira ticket summary line.

        ``[QuotaWarden] Quota increase required: ...`` for threshold events and
        ``[QuotaWarden] AWS-initiated quota increase failed: ...`` for a failed
        AWS-initiated request. The region is included so alerts for the same
        quota in different regions are distinguishable.
        """
        suffix = f" ({region})" if region else ""
        lead = (
            "AWS-initiated quota increase failed"
            if event_kind(type_code) == "increase_request_failed"
            else "Quota increase required"
        )
        return f"[QuotaWarden] {lead}: {service_name} - {quota_name} in account {account_id}{suffix}"

    @staticmethod
    def build_jira_description(
        account_id: str,
        customer_name: str,
        service_name: str,
        quota_name: str,
        utilization_pct: float,
        event_arn: str,
        *,
        region: str = "",
        event_time: str = "",
        type_code: str = "",
        request_id: str | None = None,
        collector_reading: dict | None = None,
    ) -> str:
        """Build the Jira ticket description with all event details."""
        failed = event_kind(type_code) == "increase_request_failed"
        intro = (
            "AWS Health reports that an AWS-initiated quota increase request failed. "
            "This is not a threshold alert."
            if failed
            else "QuotaWarden has detected a quota threshold alert that requires manual action."
        )
        return (
            f"{intro}\n\n"
            f"Event type: {headline(type_code)}"
            + (f" ({type_code})" if type_code else "") + "\n"
            f"Customer: {customer_name}\n"
            f"Account ID: {account_id}\n"
            f"Service: {service_name}\n"
            f"Quota: {quota_name}\n"
            + (f"Region: {region}\n" if region else "")
            + (f"Request ID: {request_id or 'not reported by AWS Health'}\n" if failed else "")
            + f"Utilization: {utilization_text(utilization_pct, collector_reading)}\n"
            + (f"Event time: {event_time}\n" if event_time else "")
            + f"Event ARN: {event_arn}\n\n"
            + action_text(type_code, request_id=request_id)
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _send_slack_notification(
        self,
        account_id: str,
        customer_name: str,
        service_name: str,
        quota_name: str,
        utilization_pct: float,
        *,
        region: str = "",
        type_code: str = "",
        request_id: str | None = None,
        collector_reading: dict | None = None,
    ) -> str | None:
        """POST a Slack Block Kit message to the configured webhook URL.

        Returns the Slack ``message_ts`` on success, or ``None`` on failure.
        """
        if not self._slack_webhook_url:
            logger.warning("Slack webhook URL not configured — skipping notification")
            return None

        payload = self.build_slack_message(
            account_id, customer_name, service_name, quota_name, utilization_pct,
            region=region, type_code=type_code, request_id=request_id,
            collector_reading=collector_reading,
        )

        return self._post_slack(payload) or None
