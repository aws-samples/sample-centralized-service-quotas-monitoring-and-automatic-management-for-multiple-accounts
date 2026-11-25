"""Tests for the Lambda quota collector (deploy/lambda/quota_collector)."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_LAMBDA_DIR = Path(__file__).resolve().parents[3] / "deploy" / "lambda" / "quota_collector"


@pytest.fixture
def handler(monkeypatch):
    """Import the Lambda handler with its bundled modules on sys.path."""
    monkeypatch.syspath_prepend(str(_LAMBDA_DIR))
    for name in ("handler", "direct_role_mapping", "quota_insights", "bedrock_usage"):
        sys.modules.pop(name, None)
    module = importlib.import_module("handler")
    yield module
    for name in ("handler", "direct_role_mapping", "quota_insights", "bedrock_usage"):
        sys.modules.pop(name, None)


def list_usage_metrics(cw, quotas):
    """Make ListMetrics on the fake CloudWatch client return the usage
    metrics of *quotas*, so the collector queries them."""
    from unittest.mock import MagicMock
    metrics = [{"MetricName": q["UsageMetric"]["MetricName"],
                "Dimensions": [{"Name": k, "Value": v}
                               for k, v in q["UsageMetric"].get("MetricDimensions", {}).items()]}
               for q in quotas if q.get("UsageMetric")]
    cw.get_paginator.side_effect = lambda name: MagicMock(
        paginate=MagicMock(return_value=[{"Metrics": metrics}] if name == "list_metrics" else []))
    return cw


# --- Region gate ------------------------------------------

def _sqs_event(body: dict) -> dict:
    import json
    return {"Records": [{"body": json.dumps(body)}]}


def test_unregistered_account_acknowledged_before_credentials(handler, monkeypatch):
    # Not retried into the DLQ (bulk removals), and no credentials requested.
    monkeypatch.setattr(handler, "REGION_ALLOWLIST", frozenset({"us-east-1"}))
    monkeypatch.setattr(handler, "_is_direct", lambda account_id: False)
    with patch.object(handler, "get_direct_session") as direct, \
            patch.object(handler, "_emit_metric") as metric:
        out = handler.handler(_sqs_event({"account_id": "111111111111", "region": "us-east-1"}), None)
        direct.assert_not_called()
    assert out["statusCode"] == 200 and out["skipped"] == "not_registered"
    metric.assert_called_once_with("QuotaCollectionDropped", "111111111111")


def test_registry_read_error_is_retried(handler, monkeypatch):
    monkeypatch.setattr(handler, "REGION_ALLOWLIST", frozenset({"us-east-1"}))

    def boom(account_id):
        raise RuntimeError("DynamoDB unavailable")
    monkeypatch.setattr(handler, "_is_direct", boom)
    with patch.object(handler, "get_direct_session") as direct, \
            patch.object(handler, "_emit_metric"):
        with pytest.raises(RuntimeError, match="DynamoDB unavailable"):
            handler.handler(_sqs_event({"account_id": "111111111111", "region": "us-east-1"}), None)
        direct.assert_not_called()


def test_region_less_message_rejected_before_credentials(handler, monkeypatch):
    monkeypatch.setattr(handler, "REGION_ALLOWLIST", frozenset({"us-east-1"}))
    monkeypatch.setattr(handler, "_is_direct", lambda account_id: True)
    with patch.object(handler, "get_direct_session") as direct, \
            patch.object(handler, "_emit_metric"):
        with pytest.raises(RuntimeError, match="no region"):
            handler.handler(_sqs_event({"account_id": "111111111111"}), None)
        direct.assert_not_called()


def test_empty_region_allowlist_rejects_job(handler, monkeypatch):
    monkeypatch.setattr(handler, "REGION_ALLOWLIST", frozenset())
    monkeypatch.setattr(handler, "_is_direct", lambda account_id: True)
    with patch.object(handler, "get_direct_session") as direct, \
            patch.object(handler, "_emit_metric"):
        with pytest.raises(RuntimeError, match="not in REGION_ALLOWLIST"):
            handler.handler(
                _sqs_event({"account_id": "111111111111", "region": "us-east-1"}),
                None,
            )
        direct.assert_not_called()


# --- Metric failure never stores zero usage ---------------

def test_metric_failure_sends_followup_and_writes_no_zero_record(handler, monkeypatch):
    from unittest.mock import MagicMock

    sq = MagicMock()
    sq.get_paginator.side_effect = lambda name: MagicMock(paginate=MagicMock(
        return_value=(
            [{"Services": [{"ServiceCode": "ec2"}]}] if name == "list_services"
            else [{"Quotas": [{
                "QuotaCode": "L-1", "QuotaName": "Q", "Value": 10,
                "UsageMetric": {
                    "MetricNamespace": "AWS/Usage", "MetricName": "ResourceCount",
                    "MetricDimensions": {"Service": "EC2"},
                },
            }]}]
        )
    ))
    cw = MagicMock()
    list_usage_metrics(cw, [{"UsageMetric": {"MetricName": "ResourceCount",
                                             "MetricDimensions": {"Service": "EC2"}}}])
    cw.get_metric_data.side_effect = Exception("boom")
    session = MagicMock()
    session.client.side_effect = lambda svc, **kw: sq if svc == "service-quotas" else cw

    table = MagicMock()
    writer = table.batch_writer.return_value.__enter__.return_value
    monkeypatch.setattr(handler, "QUEUE_URL", "https://sqs/q")
    with patch.object(handler, "boto3") as mb:
        mb.resource.return_value.Table.return_value = table
        # Acknowledged; only the failed service is retried in a follow-up.
        result = handler.collect_account_quotas(session, "111111111111", ["us-east-1"], job_id="j1")
    writer.put_item.assert_not_called()
    assert result["followups"] == [{"region": "us-east-1", "services": ["ec2"]}]
    sent = mb.client.return_value.send_message.call_args.kwargs
    assert json.loads(sent["MessageBody"]) == {"account_id": "111111111111", "region": "us-east-1",
                                               "job_id": "j1#f1", "services": ["ec2"], "attempt": 1}
    assert sent["DelaySeconds"] == 120
    coverage = table.update_item.call_args.kwargs["ExpressionAttributeValues"]
    assert coverage[":coverage_status"] == "incomplete"


# ---------------------------------------------------------------------------
# Per-service throttling retry (SERVICE_API_ATTEMPTS)
# ---------------------------------------------------------------------------

def _throttling_session(throttles_before_success: int):
    """Service Quotas fake: ListServiceQuotas throttles N times, then returns one quota."""
    from unittest.mock import MagicMock

    from botocore.exceptions import ClientError

    calls = {"list_service_quotas": 0}

    def _paginate_quotas(**_kw):
        calls["list_service_quotas"] += 1
        if calls["list_service_quotas"] <= throttles_before_success:
            raise ClientError(
                {"Error": {"Code": "TooManyRequestsException", "Message": "Rate exceeded"}},
                "ListServiceQuotas",
            )
        # No UsageMetric -> no CloudWatch lookup needed.
        return [{"Quotas": [{"QuotaCode": "L-1", "QuotaName": "Fleets", "Value": 50}]}]

    def _paginator(name):
        if name == "list_services":
            return MagicMock(paginate=MagicMock(
                return_value=[{"Services": [{"ServiceCode": "appstream2"}]}]
            ))
        return MagicMock(paginate=MagicMock(side_effect=_paginate_quotas))

    sq = MagicMock()
    sq.get_paginator.side_effect = _paginator
    cw = MagicMock()
    session = MagicMock()
    session.client.side_effect = lambda svc, **kw: sq if svc == "service-quotas" else cw
    return session, calls


def _collect(handler, session):
    from unittest.mock import MagicMock

    table = MagicMock()
    writer = table.batch_writer.return_value.__enter__.return_value
    with patch.object(handler, "boto3") as mb, patch.object(handler.time, "sleep") as sleep:
        mb.resource.return_value.Table.return_value = table
        result = handler.collect_account_quotas(session, "111111111111", ["us-east-1"])
    return result, writer, sleep


def test_default_is_five_attempts(handler):
    assert handler.SERVICE_API_ATTEMPTS == 5


def test_throttled_four_times_then_succeeds_with_five_attempts(handler, monkeypatch, caplog):
    monkeypatch.setattr(handler, "SERVICE_API_ATTEMPTS", 5)
    session, calls = _throttling_session(throttles_before_success=4)
    with caplog.at_level("WARNING"):
        result, writer, sleep = _collect(handler, session)
    assert calls["list_service_quotas"] == 5
    assert result["records_collected"] >= 1
    writer.put_item.assert_called()
    assert "throttled on attempt 4/5" in caplog.text
    # Backoff grows 1, 2, 4, 8s plus < 1s jitter.
    delays = [c.args[0] for c in sleep.call_args_list]
    assert len(delays) == 4
    for expected, actual in zip([1, 2, 4, 8], delays):
        assert expected <= actual < expected + 1


def test_same_throttling_is_retried_in_a_followup_with_three_attempts(handler, monkeypatch):
    monkeypatch.setattr(handler, "SERVICE_API_ATTEMPTS", 3)
    monkeypatch.setattr(handler, "QUEUE_URL", "https://sqs/q")
    session, calls = _throttling_session(throttles_before_success=4)
    result, writer, _ = _collect(handler, session)
    assert calls["list_service_quotas"] == 3
    assert result["followups"] == [{"region": "us-east-1", "services": ["appstream2"]}]
    assert "Throttling exhausted for appstream2" in result["errors"][0]


def test_always_throttled_sends_a_followup_after_five_and_writes_nothing(handler, monkeypatch):
    from unittest.mock import MagicMock

    monkeypatch.setattr(handler, "SERVICE_API_ATTEMPTS", 5)
    monkeypatch.setattr(handler, "QUEUE_URL", "https://sqs/q")
    session, calls = _throttling_session(throttles_before_success=99)
    table = MagicMock()
    writer = table.batch_writer.return_value.__enter__.return_value
    with patch.object(handler, "boto3") as mb, patch.object(handler.time, "sleep"):
        mb.resource.return_value.Table.return_value = table
        result = handler.collect_account_quotas(session, "111111111111", ["us-east-1"], job_id="j")
    assert calls["list_service_quotas"] == 5
    writer.put_item.assert_not_called()
    assert "after 5 attempts" in result["errors"][0]
    assert mb.client.return_value.send_message.call_count == 1
    body = json.loads(mb.client.return_value.send_message.call_args.kwargs["MessageBody"])
    assert body["services"] == ["appstream2"] and body["attempt"] == 1
