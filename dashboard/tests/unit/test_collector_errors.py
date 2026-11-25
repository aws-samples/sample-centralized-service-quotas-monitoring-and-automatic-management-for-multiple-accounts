"""Error classes, follow-up messages and the completion fields."""
from __future__ import annotations

import json

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from moto import mock_aws

from tests.unit import collector_harness as h
from tests.unit.test_lambda_collector import handler  # noqa: F401  (fixture)


def _err(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "ListServiceQuotas")


@pytest.fixture
def aws(handler, monkeypatch):
    with mock_aws():
        queue = h.setup(handler, monkeypatch)
        monkeypatch.setattr(handler, "QUOTA_ALERTS_ENABLED", False)
        monkeypatch.setattr(handler, "SERVICE_API_ATTEMPTS", 1)
        monkeypatch.setattr(handler, "_is_direct", lambda a: True)
        handler.queue = queue
        yield handler


def _run(aws, monkeypatch, session, **body):
    monkeypatch.setattr(aws, "get_direct_session", lambda a: session)
    msg = {"account_id": h.ACCOUNT, "region": h.REGION, "job_id": "job-1"}
    msg.update(body)
    return aws.handler({"Records": [{"body": json.dumps(msg)}]}, None)


def test_classify_error(handler):
    assert handler.classify_error(_err("AccessDeniedException")) == "permanent"
    assert handler.classify_error(_err("OptInRequired")) == "permanent"
    assert handler.classify_error(_err("ValidationException")) == "permanent"
    assert handler.classify_error(_err("ThrottlingException")) == "transient"
    assert handler.classify_error(_err("ServiceUnavailable")) == "transient"
    assert handler.classify_error(EndpointConnectionError(endpoint_url="https://x")) == "transient"
    assert handler.classify_error(_err("SomethingNew")) == "unknown"
    assert handler.classify_error(RuntimeError("x")) == "unknown"


def test_access_denied_service_is_acknowledged_and_recorded(aws, monkeypatch):
    session = h.fake_customer({"ec2": [h.quota("L-A", usage=False)], "s3": [h.quota("L-B", usage=False)]},
                              errors={"ec2": _err("AccessDeniedException")})
    out = _run(aws, monkeypatch, session)
    assert out["statusCode"] == 200
    row = h.region_row()
    assert row["coverage_status"] == "incomplete"
    assert row["coverage_failed_services"] == ["ec2: AccessDenied"]
    assert row["coverage_job_id"] == "job-1" and "last_completed_at" in row
    assert h.queue_messages(aws.queue) == []
    assert [r["sk"] for r in h.scan("ServiceQuotas")] == ["s3#L-B"]


def test_scp_denied_region_is_failed_and_acknowledged(aws, monkeypatch):
    session = h.fake_customer({}, list_services_error=_err("AccessDeniedException"))
    out = _run(aws, monkeypatch, session)
    assert out["statusCode"] == 200
    row = h.region_row()
    assert row["coverage_status"] == "failed"
    assert row["coverage_failed_services"] == ["all services: AccessDenied"]
    assert h.queue_messages(aws.queue) == []


def test_throttled_service_gets_one_followup_with_only_that_service(aws, monkeypatch):
    h.table("QuotaWardenRegionConfig").update_item(
        Key={"account_id": h.ACCOUNT, "region": h.REGION},
        UpdateExpression="SET in_flight_until = :t", ExpressionAttributeValues={":t": 1})
    session = h.fake_customer({"ec2": [h.quota("L-A", usage=False)], "s3": [h.quota("L-B", usage=False)]},
                              errors={"ec2": _err("ThrottlingException")})
    _run(aws, monkeypatch, session)
    msgs = h.queue_messages(aws.queue)
    assert msgs == [{"account_id": h.ACCOUNT, "region": h.REGION, "job_id": "job-1#f1",
                     "services": ["ec2"], "attempt": 1}]
    row = h.region_row()
    assert row["coverage_status"] == "incomplete"
    # Still in flight while the follow-up is pending (delay 120 s + 1000 s).
    assert int(row["in_flight_until"]) >= aws.now_epoch() + 1100


def test_complete_job_removes_in_flight(aws, monkeypatch):
    h.table("QuotaWardenRegionConfig").update_item(
        Key={"account_id": h.ACCOUNT, "region": h.REGION},
        UpdateExpression="SET in_flight_until = :t", ExpressionAttributeValues={":t": 1})
    _run(aws, monkeypatch, h.fake_customer({"s3": [h.quota("L-B", usage=False)]}))
    row = h.region_row()
    assert row["coverage_status"] == "complete"
    assert "in_flight_until" not in row and row["last_completed_at"]


def test_attempt_three_sends_no_followup(aws, monkeypatch):
    session = h.fake_customer({"ec2": [h.quota("L-A", usage=False)]}, errors={"ec2": _err("ThrottlingException")})
    h.table("QuotaWardenRegionConfig").put_item(Item={
        "account_id": h.ACCOUNT, "region": h.REGION, "coverage_updated_at": "t",
        "coverage_failed_services": ["ec2: throttled"], "coverage_failed_services_total": 1})
    out = _run(aws, monkeypatch, session, job_id="job-1#f3", services=["ec2"], attempt=3)
    assert out["statusCode"] == 200
    assert h.queue_messages(aws.queue) == []
    row = h.region_row()
    assert row["coverage_status"] == "incomplete" and "in_flight_until" not in row


def test_unknown_exception_still_raises(aws, monkeypatch):
    session = h.fake_customer({"ec2": [h.quota("L-A", usage=False)]}, errors={"ec2": _err("Weird")})
    with pytest.raises(RuntimeError, match="incomplete"):
        _run(aws, monkeypatch, session)
    row = h.region_row()
    assert "coverage_job_id" not in row and "last_completed_at" not in row


def test_followup_skips_discovery_and_merges_coverage(aws, monkeypatch):
    h.table("QuotaWardenRegionConfig").put_item(Item={
        "account_id": h.ACCOUNT, "region": h.REGION, "coverage_updated_at": "t",
        "coverage_status": "incomplete", "coverage_services_discovered": 3,
        "coverage_services_succeeded": 1, "coverage_quotas_collected": 4,
        "coverage_services_throttled": 1,
        "coverage_failed_services": ["ec2: throttled", "iam: AccessDenied", "vpc: throttled"],
        "coverage_failed_services_total": 3,
        "coverage_missing_key_quotas": ["EC2 Running On-Demand Standard instances (vCPUs)", "VPCs per Region"]})
    session = h.fake_customer(
        {"ec2": [h.quota("L-1216C47A", usage=False)], "vpc": [h.quota("L-X", usage=False)]},
        errors={"vpc": _err("ThrottlingException")})
    _run(aws, monkeypatch, session, job_id="job-1#f1", services=["ec2", "vpc"], attempt=1)
    assert session.calls["list_service_quotas"] == ["ec2", "vpc"]
    row = h.region_row()
    assert row["coverage_failed_services"] == ["iam: AccessDenied", "vpc: throttled"]
    assert row["coverage_failed_services_total"] == 2
    assert row["coverage_missing_key_quotas"] == ["VPCs per Region"]  # vpc failed again
    assert row["coverage_services_discovered"] == 3
    assert row["coverage_services_succeeded"] == 2 and row["coverage_quotas_collected"] == 5
    assert row["coverage_services_throttled"] == 1
    assert row["coverage_status"] == "incomplete"
    msgs = h.queue_messages(aws.queue)
    assert msgs == [{"account_id": h.ACCOUNT, "region": h.REGION, "job_id": "job-1#f2",
                     "services": ["vpc"], "attempt": 2}]
    assert len(msgs) == 1


def test_followup_delay_grows_and_is_capped(handler, monkeypatch):
    from unittest.mock import MagicMock, patch
    monkeypatch.setattr(handler, "QUEUE_URL", "https://sqs/q")
    with patch.object(handler.boto3, "client") as client:
        assert handler.send_followup("1", "r", "j", ["s"], 0) == 120
        assert handler.send_followup("1", "r", "j#f1", ["s"], 1) == 240
        assert handler.send_followup("1", "r", "j#f2", ["s"], 2) == 360
        assert handler.send_followup("1", "r", "j#f3", ["s"], 3) is None
    assert client.return_value.send_message.call_count == 3
    assert isinstance(client, MagicMock)


def test_transient_failure_still_alerts_collected_quotas(aws, monkeypatch):
    """B1: a throttled service must not hold back the alerts of the others."""
    monkeypatch.setattr(aws, "QUOTA_ALERTS_ENABLED", True)
    h.table("QuotaWardenRegionConfig").put_item(Item={
        "account_id": h.ACCOUNT, "region": h.REGION, "coverage_updated_at": "t"})
    session = h.fake_customer({"ec2": [h.quota("L-E", 10)], "s3": [h.quota("L-S", 10)]},
                              {"L-S": 9.9, "L-E": 9}, errors={"ec2": _err("ThrottlingException")})
    _run(aws, monkeypatch, session)
    alerts = [i for i in h.scan("Outbox") if i["kind"] == "quota_alert"]
    assert len(alerts) == 1 and alerts[0]["severity"] == "critical"
    assert [a["quota_code"] for a in alerts[0]["payload"]["alerts"]] == ["L-S"]
    rows = {r["sk"]: r for r in h.scan("ServiceQuotas")}
    assert rows["s3#L-S"]["alerted_level"] == "critical"
    assert h.queue_messages(aws.queue)[0]["services"] == ["ec2"]
    # The follow-up alerts only the retried service's quota.
    session = h.fake_customer({"ec2": [h.quota("L-E", 10)], "s3": [h.quota("L-S", 10)]},
                              {"L-S": 9.9, "L-E": 9})
    _run(aws, monkeypatch, session, job_id="job-1#f1", services=["ec2"], attempt=1)
    alerts = sorted((i for i in h.scan("Outbox") if i["kind"] == "quota_alert"), key=lambda i: i["sk"])
    assert len(alerts) == 2
    codes = [[a["quota_code"] for a in i["payload"]["alerts"]] for i in alerts]
    assert sorted(codes) == [["L-E"], ["L-S"]]
    assert {r["sk"]: r for r in h.scan("ServiceQuotas")}["ec2#L-E"]["alerted_level"] == "warning"
