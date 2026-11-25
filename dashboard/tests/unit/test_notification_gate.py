"""Notify once per event version, never for old events,
atomic claim, region in titles."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from botocore.exceptions import ClientError

from app.services.notification_gate import event_version, is_too_old
from app.services.unhappy_path_processor import UnhappyPathProcessor

NOW = datetime(2026, 9, 27, tzinfo=timezone.utc)


def _event(**kw):
    base = {
        "event_arn": "arn:aws:health:us-east-1::event/SQ/1",
        "status_code": "open",
        "start_time": (NOW - timedelta(days=1)).isoformat(),
        "last_updated_time": (NOW - timedelta(hours=2)).isoformat(),
    }
    base.update(kw)
    return base


# --- version / age -----------------------------------------------------------

def test_version_changes_when_status_or_update_time_changes():
    v1 = event_version(_event())
    assert v1 == event_version(_event())
    assert v1 != event_version(_event(status_code="closed"))
    assert v1 != event_version(_event(last_updated_time=NOW.isoformat()))


def test_recent_event_not_too_old():
    assert not is_too_old(_event(), 7, now=NOW)


def test_months_old_event_is_too_old():
    old = (NOW - timedelta(days=120)).isoformat()
    assert is_too_old(_event(start_time=old, last_updated_time=old), 7, now=NOW)


def test_old_event_updated_recently_is_not_too_old():
    old = (NOW - timedelta(days=120)).isoformat()
    assert not is_too_old(_event(start_time=old), 7, now=NOW)


def test_zero_disables_cutoff():
    old = (NOW - timedelta(days=400)).isoformat()
    assert not is_too_old(_event(start_time=old, last_updated_time=old), 0, now=NOW)


# --- atomic claim ------------------------------------------------------------

def test_claim_notification_true_then_false():
    from app.models.db_client import DynamoDBClient

    db = DynamoDBClient.__new__(DynamoDBClient)
    table = MagicMock()
    db._table = lambda name: table
    assert db.claim_notification("QuotaWardenRecords", {"k": 1}, "v1") is True
    kw = table.update_item.call_args.kwargs
    assert "attribute_not_exists(notified_version)" in kw["ConditionExpression"]

    table.update_item.side_effect = ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem"
    )
    assert db.claim_notification("QuotaWardenRecords", {"k": 1}, "v1") is False


# --- unhappy processor honours notify=False ----------------------------------

def _quota_event():
    return {
        "event_arn": "arn:aws:health:us-east-1::event/SQ/1",
        "type_code": "AWS_SERVICEQUOTAS_THRESHOLD_BREACH",
        "status_code": "open",
        "region": "eu-west-1",
        "start_time": "2026-09-26T10:00:00+00:00",
        "affected_entities": [{
            "service_code": "elasticloadbalancing",
            "quota_name": "Condition Values per Rule",
            "utilization_pct": 80.0,
            "region": "eu-west-1",
        }],
    }


def test_notify_false_sends_nothing():
    db = MagicMock()
    db.get_item.return_value = None
    jira = MagicMock()
    proc = UnhappyPathProcessor(db, "https://hooks.slack.com/x", jira)
    proc._send_slack_notification = MagicMock()

    record = proc.process_event(
        "123456789012", _quota_event(), "Acme", notify=False, notified_version="v1"
    )

    proc._send_slack_notification.assert_not_called()
    jira.create_issue.assert_not_called()
    assert record["notified_version"] == "v1"


def test_jira_summary_and_slack_include_region():
    summary = UnhappyPathProcessor.build_jira_summary(
        "elasticloadbalancing", "Condition Values per Rule", "123456789012",
        region="eu-west-1",
    )
    assert summary.endswith("(eu-west-1)")
    msg = UnhappyPathProcessor.build_slack_message(
        "123456789012", "Acme", "elb", "Condition Values per Rule", 80.0,
        region="eu-west-1",
    )
    assert "*Region:* eu-west-1" in msg["text"]


# --- orchestrator: republish only on new/changed version ---------------------

def _orch():
    from app.services.quotawarden_orchestrator import QuotaWardenOrchestrator

    cfg = MagicMock()
    cfg.QUOTAWARDEN_MAX_EVENT_AGE_DAYS = 7
    M = MagicMock
    return QuotaWardenOrchestrator(
        db_client=M(), config=cfg,
        health_event_collector=M(), happy_path_processor=M(),
        unhappy_path_processor=M(), support_level_detector=M(),
        sns_publisher=M(),
    )


def _run_events(orch, events, claimed):
    orch._health_event_collector.collect_events.return_value = events
    orch._db_client.claim_notification.return_value = claimed
    orch._db_client.get_item.return_value = {"sns_delivery_status": "published"}
    orch._get_customer_name = lambda a: "Acme"
    orch._unhappy_path_processor.process_event.return_value = {
        "service_name": "elb", "quota_name": "q"}
    orch._publish_sns = MagicMock(return_value={"status": "published", "message_id": "m"})


def test_unchanged_event_is_not_republished():
    orch = _orch()
    ev = _quota_event()
    ev["last_updated_time"] = datetime.now(timezone.utc).isoformat()
    _run_events(orch, [ev], claimed=False)
    orch._route_events("123456789012", MagicMock(), {"events_collected": 0,
                       "happy_path_count": 0, "unhappy_path_count": 0,
                       "errors": [], "sns_published_count": 0,
                       "sns_failed_count": 0})
    orch._publish_sns.assert_not_called()
    kw = orch._unhappy_path_processor.process_event.call_args.kwargs
    assert kw["notify"] is False


def test_new_event_is_published_once_with_region():
    orch = _orch()
    ev = _quota_event()
    ev["last_updated_time"] = datetime.now(timezone.utc).isoformat()
    _run_events(orch, [ev], claimed=True)
    orch._route_events("123456789012", MagicMock(), {"events_collected": 0,
                       "happy_path_count": 0, "unhappy_path_count": 0,
                       "errors": [], "sns_published_count": 0,
                       "sns_failed_count": 0})
    orch._publish_sns.assert_called_once()
    assert orch._publish_sns.call_args.kwargs["region"] == "eu-west-1"
    assert orch._unhappy_path_processor.process_event.call_args.kwargs["notify"] is True


def test_old_new_event_is_recorded_not_notified():
    orch = _orch()
    ev = _quota_event()
    ev["start_time"] = ev["last_updated_time"] = "2026-01-01T00:00:00+00:00"
    _run_events(orch, [ev], claimed=True)
    orch._route_events("123456789012", MagicMock(), {"events_collected": 0,
                       "happy_path_count": 0, "unhappy_path_count": 0,
                       "errors": [], "sns_published_count": 0,
                       "sns_failed_count": 0})
    orch._publish_sns.assert_not_called()
    assert orch._unhappy_path_processor.process_event.call_args.kwargs["notify"] is False
