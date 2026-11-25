"""Outbox and hourly digest sender (moto DynamoDB + SNS; urllib patched)."""
from __future__ import annotations

import io
import urllib.error
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

from app.models.db_client import DynamoDBClient
from app.services import outbox
from app.services.digest_sender import build_lines, send_digests
from app.services.outbox import OutboxSNSPublisher
from app.services.unhappy_path_processor import UnhappyPathProcessor
from tests.unit.test_unhappy_path_processor import _make_event

A1, A2 = "111111111111", "222222222222"
SLACK = "https://hooks.slack.com/services/test"
MORE = "See the QuotaWarden dashboard."


@pytest.fixture
def env():
    with mock_aws():
        db = DynamoDBClient(profile_name=None, region="us-east-1")
        db.create_tables()
        sns = boto3.client("sns", region_name="us-east-1")
        health = sns.create_topic(Name="qg-health")["TopicArn"]
        alerts = sns.create_topic(Name="qg-alerts")["TopicArn"]
        yield db, sns, health, alerts


def _send(db, sns=None, health="", alerts="", **kw):
    kw.setdefault("max_items", 50)
    return send_digests(db, sns_client=sns, health_topic_arn=health, alerts_topic_arn=alerts,
                        slack_webhook_url=kw.pop("slack", ""), jira_client=kw.pop("jira", None),
                        **kw)


def _sns_item(db, topic="alerts", account=A1, desc="AM non-compliant"):
    pub = OutboxSNSPublisher(db, "arn:health", "arn:alerts")
    message = pub.build_message("compliance_non_compliant", account, "Example", "AWS Config",
                                "AM Compliance Rule", desc, "warning", region="us-east-1")
    return pub.publish(topic, message, "QuotaWarden: compliance")


def _alert(i, level="warning"):
    return {"service_code": "ec2", "service_name": "Amazon EC2", "quota_code": f"L-{i}",
            "quota_name": f"Quota {i}", "value": 90, "limit": 100,
            "utilization_pct": "90", "level": level}


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_429(retry_after="2"):
    return urllib.error.HTTPError(SLACK, 429, "Too Many Requests", {"Retry-After": retry_after}, None)


def _unsent(db, channel):
    return outbox.unsent(db, channel)


# --- Outbox and the SNS publisher ----------------------------------------------------

def test_publisher_enqueues_instead_of_sending(env):
    db, *_ = env
    with patch("boto3.client", side_effect=AssertionError("no SNS client")):
        result = _sns_item(db)
    assert result["status"] == "published" and result["message_id"].startswith("outbox:")
    [item] = _unsent(db, "sns")
    assert result["message_id"] == f"outbox:{item['sk']}"
    assert item["pk"] == "channel#sns" and item["sent"] is False and item["expires_ttl"] > 0
    assert item["payload"]["topic"] == "alerts" and item["account_id"] == A1


def test_publisher_skipped_and_failed():
    db = MagicMock()
    assert OutboxSNSPublisher(db, "", "")._client is None
    assert OutboxSNSPublisher(db, "", "").publish("alerts", {}, "s")["status"] == "skipped"
    db.put_item.side_effect = RuntimeError("down")
    assert OutboxSNSPublisher(db, "h", "a").publish("alerts", {}, "s")["status"] == "failed"


# --- SNS digest ----------------------------------------------------------------------

def test_one_sns_message_per_topic_per_window(env):
    db, sns, health, alerts = env
    for _ in range(3):
        _sns_item(db, "alerts")
    for _ in range(2):
        _sns_item(db, "health")
    with patch.object(sns, "publish", wraps=sns.publish) as publish:
        result = _send(db, sns, health, alerts)
        assert publish.call_count == 2
        assert {c.kwargs["TopicArn"] for c in publish.call_args_list} == {health, alerts}
        assert result["sns"] == {"alerts": 3, "health": 2}
        # Everything was marked sent: a second window sends nothing.
        _send(db, sns, health, alerts)
        assert publish.call_count == 2
    assert _unsent(db, "sns") == []


def test_failed_sns_publish_leaves_items_unsent(env):
    db, sns, health, alerts = env
    _sns_item(db)
    with patch.object(sns, "publish", side_effect=RuntimeError("throttled")):
        assert _send(db, sns, health, alerts)["sns"] == {"alerts": "failed"}
    assert len(_unsent(db, "sns")) == 1


def test_cap_and_more_line(env):
    db, sns, health, alerts = env
    for i in range(60):
        _sns_item(db, desc=f"event {i}")
    with patch.object(sns, "publish", wraps=sns.publish) as publish:
        _send(db, sns, health, alerts, max_items=50)
    import json
    lines = json.loads(publish.call_args.kwargs["Message"])["lines"]
    assert len(lines) == 51 and lines[-1] == f"... and 10 more. {MORE}"
    assert _unsent(db, "sns") == []


def test_baseline_folds_into_one_line():
    items = [{"kind": "baseline", "payload": {"topic": "alerts", "critical": 1, "warning": 2},
              "account_id": a, "region": "us-east-1"} for a in (A1, A2, A1)]
    assert build_lines(items, 50) == [
        "Baseline recorded for 3 account-region(s): 3 critical, 6 warning; "
        "no alerts were sent for them."]


def test_quota_alert_expands_to_its_alert_lines():
    item = {"kind": "quota_alert", "account_id": A1, "region": "eu-west-1",
            "payload": {"topic": "alerts", "total": 5,
                        "alerts": [_alert(1, "critical"), _alert(2)]}}
    lines = build_lines([item], 50)
    assert lines[0].startswith(f"CRITICAL {A1} eu-west-1: Amazon EC2 / Quota 1 at 90%")
    assert lines[1].startswith("WARNING ")
    assert lines[2] == f"{A1} eu-west-1: 3 more quota(s) above threshold"


def test_collector_items_go_out_in_the_alerts_digest(env):
    db, sns, health, alerts = env
    outbox.enqueue(db, "sns", severity="ok", account_id=A1, region="us-east-1",
                   kind="baseline", payload={"topic": "alerts", "critical": 0, "warning": 1})
    outbox.enqueue(db, "sns", severity="critical", account_id=A2, region="us-east-1",
                   kind="quota_alert",
                   payload={"topic": "alerts", "total": 1, "alerts": [_alert(1, "critical")]})
    with patch.object(sns, "publish", wraps=sns.publish) as publish:
        _send(db, sns, health, alerts)
    assert publish.call_count == 1
    assert "Baseline recorded for 1 account-region(s)" in publish.call_args.kwargs["Message"]


def test_unconfigured_topic_retires_items(env):
    db, sns, *_ = env
    _sns_item(db)
    with patch.object(sns, "publish") as publish:
        assert _send(db, sns, "", "")["sns"] == {"alerts": "not_configured"}
    publish.assert_not_called()
    assert _unsent(db, "sns") == []


# --- Slack ---------------------------------------------------------------------------

def _slack_items(db, n=2):
    for i in range(n):
        outbox.enqueue(db, "slack", severity="warning", account_id=A1, region="us-east-1",
                       kind="unhappy_path", payload={"line": f"event {i}", "text": "t"})


def test_slack_one_message_and_retry_after(env):
    db, *_ = env
    _slack_items(db, 3)
    with patch("urllib.request.urlopen", side_effect=[_http_429("2"), _Resp(b"ok")]) as urlopen, \
            patch("app.services.unhappy_path_processor.time.sleep") as sleep:
        assert _send(db, slack=SLACK)["slack"] == 3
    sleep.assert_called_once_with(2)
    assert urlopen.call_count == 2
    assert _unsent(db, "slack") == []
    with patch("urllib.request.urlopen") as urlopen:
        _send(db, slack=SLACK)
    urlopen.assert_not_called()


def test_retry_after_is_capped_at_60_seconds(env):
    db, *_ = env
    _slack_items(db, 1)
    with patch("urllib.request.urlopen", side_effect=[_http_429("600"), _Resp(b"ok")]), \
            patch("app.services.unhappy_path_processor.time.sleep") as sleep:
        _send(db, slack=SLACK)
    sleep.assert_called_once_with(60)


def test_three_429s_leave_items_unsent(env):
    db, *_ = env
    _slack_items(db, 2)
    with patch("urllib.request.urlopen", side_effect=[_http_429(), _http_429(), _http_429()]) as urlopen, \
            patch("app.services.unhappy_path_processor.time.sleep"):
        assert _send(db, slack=SLACK)["slack"] == "failed"
    assert urlopen.call_count == 3
    assert len(_unsent(db, "slack")) == 2


# --- Jira ----------------------------------------------------------------------------

def _jira_items(db):
    for acct in (A1, A1, A2):
        outbox.enqueue(db, "jira", severity="warning", account_id=acct, region="us-east-1",
                       kind="unhappy_path", payload={"line": f"quota event {acct}", "description": "d"})


def test_jira_one_ticket_per_account_then_comments(env):
    db, *_ = env
    jira = MagicMock()
    jira.create_issue.side_effect = ["QW-1", "QW-2"]
    jira.add_comment.return_value = True
    _jira_items(db)
    assert _send(db, jira=jira)["jira"] == {A1: 2, A2: 1}
    assert jira.create_issue.call_count == 2
    keys = {db.get_item("QuotaWardenAccountConfig", {"account_id": a})["jira_digest_ticket_key"]
            for a in (A1, A2)}
    assert keys == {"QW-1", "QW-2"}

    _jira_items(db)
    _send(db, jira=jira)
    assert jira.create_issue.call_count == 2
    assert sorted(c.args[0] for c in jira.add_comment.call_args_list) == ["QW-1", "QW-2"]
    assert _unsent(db, "jira") == []


def test_jira_failure_leaves_items_unsent(env):
    db, *_ = env
    jira = MagicMock()
    jira.create_issue.return_value = None
    _jira_items(db)
    assert _send(db, jira=jira)["jira"] == {A1: "failed", A2: "failed"}
    assert len(_unsent(db, "jira")) == 3


def test_send_digests_never_raises():
    db = MagicMock()
    db._table.side_effect = RuntimeError("dynamodb down")
    assert _send(db) == {"sns": "error", "slack": "error", "jira": "error"}


# --- UnhappyPathProcessor with an outbox ---------------------------------------------

def test_processor_with_outbox_enqueues_slack_and_jira(env):
    db, *_ = env
    jira = MagicMock()
    processor = UnhappyPathProcessor(db, SLACK, jira, outbox=db)
    with patch("urllib.request.urlopen", side_effect=AssertionError("no direct Slack")):
        record = processor.process_event(A1, _make_event(), "Example Corp")
    assert record["slack_message_ts"].startswith("outbox:")
    assert record["jira_ticket_key"].startswith("outbox:")
    assert record["notification_status"] == "delivered"
    jira.create_issue.assert_not_called()
    jira.add_comment.assert_not_called()
    assert len(_unsent(db, "slack")) == 1 and len(_unsent(db, "jira")) == 1


def test_direct_slack_honours_retry_after():
    processor = UnhappyPathProcessor(MagicMock(), SLACK, None)
    with patch("urllib.request.urlopen", side_effect=[_http_429("3"), _Resp(b"ok")]), \
            patch("app.services.unhappy_path_processor.time.sleep") as sleep:
        assert processor.post_text("hello") is True
    sleep.assert_called_once_with(3)


# --- scheduler wiring ----------------------------------------------------------------

def test_scheduler_wires_the_outbox_and_the_digest():
    from app.services import scheduler
    with patch.object(scheduler.Config, "ENABLE_SCHEDULER", True), \
            patch.object(scheduler.Config, "SQS_QUEUE_URL", ""), \
            patch.object(scheduler, "DynamoDBClient") as db_cls, \
            patch("app.services.quotawarden_orchestrator.QuotaWardenOrchestrator") as orch, \
            patch.object(scheduler.threading, "Thread") as thread:
        scheduler.start_quotawarden_scheduler(MagicMock())
    kwargs = orch.call_args.kwargs
    assert isinstance(kwargs["sns_publisher"], OutboxSNSPublisher)
    assert kwargs["unhappy_path_processor"]._outbox is db_cls.return_value
    digest = thread.call_args.kwargs["kwargs"]["digest"]
    assert digest.func is send_digests and digest.keywords["max_items"] == 50
