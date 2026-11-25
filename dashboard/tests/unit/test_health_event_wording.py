"""Unknown utilization, failed-increase wording."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

from app.services.health_event_collector import HealthEventCollector
from app.services.quota_event_text import (
    CollectorReadings,
    action_text,
    extract_request_id,
    format_collector_reading,
    utilization_text,
)
from app.services.unhappy_path_processor import UnhappyPathProcessor

FAILED = "AWS_SERVICEQUOTAS_INCREASE_REQUEST_FAILED"
APPROACHING = "AWS_SERVICEQUOTAS_APPROACHING_THRESHOLD"


# --- 1. unknown utilization + collector reading -----------------------------

READING = {"value": Decimal("370"), "limit": Decimal("972"),
           "utilization_pct": Decimal("38.07"), "last_updated": "2026-09-02T10:00:00+00:00"}


def test_collector_reading_text():
    assert format_collector_reading(READING) == (
        "collector: 370 of 972 (38.1%) at 2026-09-02T10:00:00+00:00"
    )


def test_utilization_text_unknown_never_zero():
    assert utilization_text(None) == "unknown (not reported by AWS Health)"
    assert "collector: 370 of 972" in utilization_text(None, READING)
    assert utilization_text(Decimal("80.0"), READING) == "80.0%"


def _db_with_rows(rows):
    db = MagicMock()
    db.query_service_quotas.return_value = rows
    return db


def test_collector_readings_match_by_name_and_skip_unmeasured():
    rows = [
        {"quota_key": "ec2#L-1#eu-west-1", "service_code": "ec2", "quota_name": "Running Instances",
         "region": "eu-west-1", "value": Decimal("370"), "limit": Decimal("972"),
         "utilization_pct": Decimal("38.07"), "level": "ok", "last_updated": "2026-09-02T10:00:00"},
        # unmeasured row: value 0, no utilization -> not a reading
        {"quota_key": "ec2#L-2#eu-west-1", "service_code": "ec2", "quota_name": "Elastic IPs",
         "region": "eu-west-1", "value": Decimal("0"), "limit": Decimal("5"), "level": "unknown"},
    ]
    readings = CollectorReadings(_db_with_rows(rows), "123456789012")
    r = readings.find("EC2", "running instances", "eu-west-1")
    assert r["value"] == Decimal("370") and r["quota_code"] == "L-1"
    assert readings.find("ec2", "Elastic IPs", "eu-west-1") is None
    assert readings.find("ec2", "Running Instances", "us-east-1") is None
    assert readings.find("ec2", "unidentified", "eu-west-1") is None


def test_collector_readings_survive_bad_query():
    db = MagicMock()
    db.query_service_quotas.side_effect = RuntimeError("boom")
    assert CollectorReadings(db, "123456789012").find("ec2", "x", "eu-west-1") is None


def test_messages_show_unknown_plus_reading():
    msg = UnhappyPathProcessor.build_slack_message(
        "123456789012", "Acme", "ec2", "Running Instances", None,
        region="eu-west-1", type_code=APPROACHING, collector_reading=READING,
    )["text"]
    assert "0%" not in msg and "0.0%" not in msg
    assert "unknown (not reported by AWS Health; collector: 370 of 972 (38.1%)" in msg
    desc = UnhappyPathProcessor.build_jira_description(
        "123456789012", "Acme", "ec2", "Running Instances", None, "arn:x",
        type_code=APPROACHING, collector_reading=READING,
    )
    assert "Utilization: unknown (not reported by AWS Health; collector: 370 of 972" in desc


def test_record_keeps_reading_only_when_health_has_none():
    db = MagicMock()
    db.get_item.return_value = None
    proc = UnhappyPathProcessor(db, "", None)
    event = {
        "event_arn": "arn:e1", "region": "eu-west-1", "type_code": APPROACHING,
        "affected_entities": [{"service_code": "ec2", "quota_name": "Running Instances",
                               "utilization_pct": None}],
        "collector_reading": READING,
    }
    rec = proc.process_event("123456789012", event, "Acme", notify=False)
    assert rec["utilization_pct"] is None
    assert rec["collector_reading"] == READING
    event["affected_entities"][0]["utilization_pct"] = Decimal("81")
    rec = proc.process_event("123456789012", event, "Acme", notify=False)
    assert rec["collector_reading"] is None


# --- 2. failed AWS-initiated increase wording -----------------------------------

def test_request_id_parsed_from_entity_and_description():
    parsed = HealthEventCollector._parse_entity_value(
        "Service: ec2 | Quota Name: Running Instances | Request ID: 0a1b2c3d4e5f6a7b8c9d"
    )
    assert parsed["request_id"] == "0a1b2c3d4e5f6a7b8c9d"
    assert parsed["utilization_pct"] is None
    assert extract_request_id("Your quota increase request (Request ID: abc123def456) failed.") == "abc123def456"
    assert extract_request_id("No identifier here") is None
    details = HealthEventCollector.parse_event_details({
        "region": "eu-west-1", "description": "request id abc123def456 failed",
        "affected_entities": [{"service_code": "ec2", "quota_name": "Running Instances"}],
    })
    assert details["request_id"] == "abc123def456"


def test_failed_increase_ticket_is_not_a_threshold_alert():
    summary = UnhappyPathProcessor.build_jira_summary(
        "ec2", "Running Instances", "123456789012", region="eu-west-1", type_code=FAILED,
    )
    assert summary.startswith("[QuotaWarden] AWS-initiated quota increase failed:")
    desc = UnhappyPathProcessor.build_jira_description(
        "123456789012", "Acme", "ec2", "Running Instances", None, "arn:x",
        region="eu-west-1", type_code=FAILED, request_id="abc123def456",
    )
    assert "threshold alert that requires" not in desc
    assert "AWS-initiated quota increase request failed" in desc
    assert "Request ID: abc123def456" in desc
    assert "before filing a new request" in desc
    slack = UnhappyPathProcessor.build_slack_message(
        "123456789012", "Acme", "ec2", "Running Instances", None,
        type_code=FAILED, request_id=None,
    )["text"]
    assert "AWS-initiated quota increase request failed" in slack
    assert "Request ID:* not reported by AWS Health" in slack


def test_threshold_wording_unchanged_for_threshold_events():
    summary = UnhappyPathProcessor.build_jira_summary("ec2", "q", "123456789012", type_code=APPROACHING)
    assert "Quota increase required" in summary
    assert "Request an increase" in action_text(APPROACHING)


def test_orchestrator_sns_text_for_failed_increase():
    from app.services.quotawarden_orchestrator import QuotaWardenOrchestrator
    text = QuotaWardenOrchestrator._sns_description(
        {"type_code": FAILED}, {"utilization_pct": None, "request_id": "abc123def456"},
        "Quota requires manual intervention — not auto-adjustable",
    )
    assert text.startswith("AWS-initiated quota increase request failed.")
    assert "abc123def456" in text and "manual intervention" not in text


# --- orchestrator wiring ------------------------------------------------------

def _orch():
    from app.services.quotawarden_orchestrator import QuotaWardenOrchestrator
    cfg = MagicMock()
    cfg.QUOTAWARDEN_MAX_EVENT_AGE_DAYS = 7
    M = MagicMock
    orch = QuotaWardenOrchestrator(
        db_client=M(), config=cfg,
        health_event_collector=M(), happy_path_processor=M(),
        unhappy_path_processor=M(), support_level_detector=M(),
        sns_publisher=M(),
    )
    orch._get_customer_name = lambda a: "Acme"
    return orch


def _summary():
    return {"events_collected": 0, "happy_path_count": 0, "unhappy_path_count": 0,
            "errors": [], "sns_published_count": 0, "sns_failed_count": 0}


def _event(type_code, util=None):
    return {
        "event_arn": "arn:aws:health:global::event/SERVICEQUOTAS/x/1",
        "type_code": type_code, "status_code": "open", "region": "eu-west-1",
        "description": "Quota alert", "last_updated_time": datetime.now(timezone.utc).isoformat(),
        "affected_entities": [{"service_code": "ec2", "quota_name": "Running Instances",
                               "utilization_pct": util}],
    }


def _route(orch, events):
    orch._health_event_collector.collect_events.return_value = events
    orch._db_client.claim_notification.return_value = True
    orch._db_client.get_item.return_value = {}
    orch._db_client.query_service_quotas.return_value = [
        {"quota_key": "ec2#L-1#eu-west-1", "service_code": "ec2", "quota_name": "Running Instances",
         "region": "eu-west-1", "value": Decimal("370"), "limit": Decimal("972"),
         "utilization_pct": Decimal("38.07"), "level": "ok", "last_updated": "2026-09-02T10:00:00"}]
    orch._unhappy_path_processor.process_event.return_value = {
        "service_name": "ec2", "quota_name": "Running Instances", "path_status": "unhappy_path_alert"}
    orch._publish_sns = MagicMock(return_value={"status": "published", "message_id": "m"})
    orch._route_events("123456789012", MagicMock(), _summary())


def test_orchestrator_attaches_collector_reading_and_failed_context():
    orch = _orch()
    _route(orch, [_event(FAILED)])
    passed = orch._unhappy_path_processor.process_event.call_args.args[1]
    assert passed["collector_reading"]["value"] == Decimal("370")
    args = orch._publish_sns.call_args.args
    assert args[1] == "increase_request_failed"
    assert "collector: 370 of 972" in args[6]


def test_orchestrator_skips_reading_when_health_has_utilization():
    orch = _orch()
    _route(orch, [_event(APPROACHING, util=Decimal("85"))])
    passed = orch._unhappy_path_processor.process_event.call_args.args[1]
    assert "collector_reading" not in passed
    orch._db_client.query_service_quotas.assert_not_called()
    assert orch._publish_sns.call_args.args[1] == "manual_intervention"
