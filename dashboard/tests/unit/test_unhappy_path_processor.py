"""Unit tests for UnhappyPathProcessor.

Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from app.services.unhappy_path_processor import UnhappyPathProcessor


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_processor(
    slack_url: str = "https://hooks.slack.com/test",
    existing_record: dict | None = None,
) -> tuple[UnhappyPathProcessor, MagicMock, MagicMock]:
    """Create an UnhappyPathProcessor with mocked dependencies."""
    db_client = MagicMock()
    db_client.get_item.return_value = existing_record
    db_client.put_item.return_value = None

    jira_client = MagicMock()
    jira_client.create_issue.return_value = "QUOT-42"
    jira_client.close_issue.return_value = True

    processor = UnhappyPathProcessor(
        db_client=db_client,
        slack_webhook_url=slack_url,
        jira_client=jira_client,
    )
    return processor, db_client, jira_client


def _make_event(
    event_arn: str = "arn:aws:health:us-east-1::event/SQ/123",
    type_code: str = "AWS_SERVICEQUOTAS_THRESHOLD_ALERT",
    service_code: str = "ec2",
    quota_name: str = "Running On-Demand Instances",
    region: str = "us-east-1",
    utilization_pct: float = 85.0,
) -> dict:
    """Create a mock Health event."""
    return {
        "event_arn": event_arn,
        "type_code": type_code,
        "service": "Service Quotas",
        "description": f"Quota {quota_name} in {service_code} at {utilization_pct}%",
        "start_time": "2026-05-01T10:00:00Z",
        "eventTypeCode": type_code,
        "service_code": service_code,
        "quota_name": quota_name,
        "region": region,
        "utilization_pct": utilization_pct,
        # Only affected entities confirm a quota (description text alone
        # is needs_investigation).
        "affected_entities": [{
            "service_code": service_code, "quota_name": quota_name,
            "utilization_pct": utilization_pct,
        }],
    }


# ---------------------------------------------------------------------------
# Tests — process_event
# ---------------------------------------------------------------------------

class TestProcessEvent:
    """Tests for UnhappyPathProcessor.process_event."""

    @patch("app.services.unhappy_path_processor.urllib.request.urlopen")
    def test_creates_record_with_slack_and_jira(self, mock_urlopen):
        """New event creates a record, sends Slack, creates Jira ticket."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"ok"
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_resp

        processor, db_client, jira_client = _make_processor()
        event = _make_event()

        record = processor.process_event("123456789012", event, "Acme Corp")

        assert record["account_id"] == "123456789012"
        assert record["path_status"] == "unhappy_path_alert"
        assert record["jira_ticket_key"] == "QUOT-42"
        assert record["slack_message_ts"] == "ok"
        # Record is written first (so it persists even if Slack/Jira fail),
        # then updated with the notification results.
        assert db_client.merge_item.call_count == 2
        final = db_client.merge_item.call_args_list[-1].args[2]
        assert final["jira_ticket_key"] == "QUOT-42"
        assert final["notification_status"] == "delivered"
        jira_client.create_issue.assert_called_once()

    @patch("app.services.unhappy_path_processor.urllib.request.urlopen")
    def test_deduplicates_slack_and_jira(self, mock_urlopen):
        """Existing record with same event ARN skips Slack and Jira."""
        existing = {
            "account_id": "123456789012",
            "quota_key": "ec2#Running On-Demand Instances#us-east-1",
            "event_arn": "arn:aws:health:us-east-1::event/SQ/123",
            "slack_message_ts": "existing-ts",
            "jira_ticket_key": "QUOT-1",
        }
        processor, db_client, jira_client = _make_processor(existing_record=existing)
        event = _make_event()

        record = processor.process_event("123456789012", event, "Acme Corp")

        # Should reuse existing values, not create new ones
        assert record["slack_message_ts"] == "existing-ts"
        assert record["jira_ticket_key"] == "QUOT-1"
        mock_urlopen.assert_not_called()
        jira_client.create_issue.assert_not_called()

    @patch("app.services.unhappy_path_processor.urllib.request.urlopen")
    def test_no_slack_url_skips_notification(self, mock_urlopen):
        """No Slack webhook URL configured — skips Slack, still creates Jira."""
        processor, db_client, jira_client = _make_processor(slack_url="")
        event = _make_event()

        record = processor.process_event("123456789012", event, "Acme Corp")

        assert record["slack_message_ts"] is None
        assert record["jira_ticket_key"] == "QUOT-42"
        mock_urlopen.assert_not_called()

    @patch("app.services.unhappy_path_processor.urllib.request.urlopen")
    def test_utilization_stored_as_decimal(self, mock_urlopen):
        """Utilization percentage is stored as Decimal for DynamoDB."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"ok"
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = mock_resp

        processor, db_client, jira_client = _make_processor()
        event = _make_event(utilization_pct=92.5)

        record = processor.process_event("123456789012", event, "Acme Corp")

        assert isinstance(record["utilization_pct"], Decimal)
        assert record["utilization_pct"] == Decimal("92.5")


# ---------------------------------------------------------------------------
# Tests — resolve_event
# ---------------------------------------------------------------------------

class TestResolveEvent:
    """Tests for UnhappyPathProcessor.resolve_event."""

    def test_resolves_existing_record(self):
        """Resolving an existing record closes Jira and updates status."""
        existing = {
            "account_id": "123456789012",
            "quota_key": "ec2#Instances#us-east-1",
            "path_status": "unhappy_path_alert",
            "jira_ticket_key": "QUOT-5",
        }
        processor, db_client, jira_client = _make_processor(existing_record=existing)

        result = processor.resolve_event("123456789012", "ec2#Instances#us-east-1")

        assert result["path_status"] == "unhappy_path_resolved"
        jira_client.close_issue.assert_called_once_with(
            "QUOT-5", "Quota event resolved — Health event closed."
        )
        db_client.merge_item.assert_called_once()

    def test_resolve_nonexistent_returns_empty(self):
        """Resolving a non-existent record returns empty dict."""
        processor, db_client, jira_client = _make_processor(existing_record=None)

        result = processor.resolve_event("123456789012", "nonexistent#key")

        assert result == {}
        jira_client.close_issue.assert_not_called()


# ---------------------------------------------------------------------------
# Tests — static helpers
# ---------------------------------------------------------------------------

class TestStaticHelpers:
    """Tests for pure static helper methods."""

    def test_build_slack_message_contains_all_fields(self):
        msg = UnhappyPathProcessor.build_slack_message(
            "111222333444", "TestCo", "Lambda", "Concurrent Executions", 88.0
        )
        text = msg["text"]
        assert "111222333444" in text
        assert "TestCo" in text
        assert "Lambda" in text
        assert "Concurrent Executions" in text
        assert "88.0%" in text
        assert "blocks" in msg

    def test_build_jira_summary_format(self):
        summary = UnhappyPathProcessor.build_jira_summary(
            "EC2", "vCPU Limit", "999888777666"
        )
        assert "[QuotaWarden]" in summary
        assert "EC2" in summary
        assert "vCPU Limit" in summary
        assert "999888777666" in summary

    def test_build_jira_description_contains_event_arn(self):
        desc = UnhappyPathProcessor.build_jira_description(
            "111222333444", "Acme", "S3", "Buckets", 95.0, "arn:aws:health:event/1"
        )
        assert "arn:aws:health:event/1" in desc
        assert "95.0%" in desc
        assert "Acme" in desc
