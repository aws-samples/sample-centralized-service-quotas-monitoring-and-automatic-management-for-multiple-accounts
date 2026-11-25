"""The monthly AM-coverage assessment runs in the collector."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from tests.unit import collector_harness as h
from tests.unit.test_lambda_collector import handler  # noqa: F401  (fixture)

QUOTAS = {
    "ecs": [h.quota("L-ADJ", adjustable=True), h.quota("L-FIX", adjustable=False)],
    "glue": [h.quota("L-G", usage=False)],
}


@pytest.fixture
def aws(handler, monkeypatch):
    with mock_aws():
        h.setup(handler, monkeypatch, regions=("us-east-1", "eu-west-1"))
        monkeypatch.setattr(handler, "QUOTA_ALERTS_ENABLED", False)
        h.table("QuotaWardenAccountConfig").put_item(Item={"account_id": h.ACCOUNT})
        for region in ("us-east-1", "eu-west-1"):
            h.table("QuotaWardenRegionConfig").put_item(Item={
                "account_id": h.ACCOUNT, "region": region, "am_status": "enabled",
                "am_mode": "NotifyAndAdjust", "coverage_updated_at": "t"})
        yield handler


def _session(errors=None, usage_services=("ECS",)):
    session = h.fake_customer(QUOTAS, {"L-ADJ": 1}, errors=errors)
    cw = session.client("cloudwatch")
    base = cw.get_paginator.side_effect

    def paginator(name):
        p = base(name)
        if name == "list_metrics":
            def paginate(**kw):
                if kw.get("Namespace") == "AWS/Usage" and usage_services is None:
                    raise ClientError({"Error": {"Code": "AccessDenied", "Message": "x"}}, "ListMetrics")
                metrics = [{"MetricName": "ResourceCount", "Dimensions": [{"Name": "Service", "Value": s}]}
                           for s in usage_services or ()]
                if kw.get("Namespace") == "AWS/Usage":
                    return [{"Metrics": metrics + [{"MetricName": "ResourceCount", "Dimensions": [
                        {"Name": "Resource", "Value": "L-ADJ"}, {"Name": "Type", "Value": "Resource"}]}]}]
                return []
            p.paginate.side_effect = paginate
        return p
    cw.get_paginator.side_effect = paginator
    return session


def _run(aws, session, region="us-east-1", **kw):
    return aws.collect_account_quotas(session, h.ACCOUNT, [region], **kw)


def test_due_assessment_writes_items_and_account_fields(aws):
    _run(aws, _session())
    items = {i["quota_key"]: i for i in h.scan("QuotaWardenAssessments")}
    assert {k: i["scenario"] for k, i in items.items()} == {
        "ecs#L-ADJ": "managed_auto_adjust", "ecs#L-FIX": "managed_notify_only", "glue#L-G": "unmanaged_unused"}
    item = items["ecs#L-ADJ"]
    assert item["account_id"] == h.ACCOUNT and item["service_code"] == "ecs" and item["quota_code"] == "L-ADJ"
    assert item["has_usage_metric"] is True and item["is_adjustable"] is True
    assert item["am_status"] == "enabled" and item["am_mode"] == "NotifyAndAdjust" and item["last_assessed"]
    config = h.table("QuotaWardenAccountConfig").get_item(Key={"account_id": h.ACCOUNT})["Item"]
    assert config["assessment_status"] == "complete" and config["assessment_issues"] == ""
    assert config["assessment_total"] == "3"
    assert config["assessment_managed_auto_adjust"] == "1"
    assert config["assessment_managed_notify_only"] == "1"
    assert config["assessment_unmanaged"] == "1" and config["assessment_unmanaged_unused"] == "1"
    assert config["assessment_unmanaged_in_use"] == "0"
    assert config["last_assessment_date"]
    assert h.region_row()["coverage_assessed_at"] == config["last_assessment_date"]


def test_not_due_writes_nothing(aws):
    recent = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    h.table("QuotaWardenRegionConfig").update_item(
        Key={"account_id": h.ACCOUNT, "region": "us-east-1"},
        UpdateExpression="SET coverage_assessed_at = :a", ExpressionAttributeValues={":a": recent})
    _run(aws, _session())
    assert h.scan("QuotaWardenAssessments") == []
    assert "assessment_status" not in h.table("QuotaWardenAccountConfig").get_item(
        Key={"account_id": h.ACCOUNT})["Item"]
    assert h.region_row()["coverage_assessed_at"] == recent


def test_old_assessment_is_due_again(aws):
    old = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
    h.table("QuotaWardenRegionConfig").update_item(
        Key={"account_id": h.ACCOUNT, "region": "us-east-1"},
        UpdateExpression="SET coverage_assessed_at = :a", ExpressionAttributeValues={":a": old})
    _run(aws, _session())
    assert len(h.scan("QuotaWardenAssessments")) == 3


def test_partial_assessment_records_issues_and_the_date(aws):
    denied = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "x"}}, "ListServiceQuotas")
    _run(aws, _session(errors={"glue": denied}, usage_services=None))
    config = h.table("QuotaWardenAccountConfig").get_item(Key={"account_id": h.ACCOUNT})["Item"]
    assert config["assessment_status"] == "partial"
    assert "1 service error(s)" in config["assessment_issues"]
    assert "usage list unavailable" in config["assessment_issues"]
    assert config["last_assessment_date"] and config["assessment_total"] == "2"
    assert h.region_row()["coverage_assessed_at"]


def test_followup_never_assesses(aws):
    _run(aws, _session(), services=["ecs"], attempt=1)
    assert h.scan("QuotaWardenAssessments") == []
    assert "coverage_assessed_at" not in h.region_row()


def test_other_regions_never_assess(aws):
    _run(aws, _session(), region="eu-west-1")
    assert h.scan("QuotaWardenAssessments") == []
    assert "coverage_assessed_at" not in h.region_row("eu-west-1")


def test_assessment_region_rule(handler, monkeypatch):
    monkeypatch.setattr(handler, "AWS_REGION", "us-east-1")
    monkeypatch.setattr(handler, "REGION_ALLOWLIST", frozenset({"eu-west-1", "ap-south-1"}))
    assert handler.assessment_region() == "ap-south-1"
    monkeypatch.setattr(handler, "REGION_ALLOWLIST", frozenset({"eu-west-1", "us-east-1"}))
    assert handler.assessment_region() == "us-east-1"
    monkeypatch.setattr(handler, "REGION_ALLOWLIST", frozenset())
    assert handler.assessment_region() is None


def test_missing_account_config_row_never_fails_the_job(aws):
    h.table("QuotaWardenAccountConfig").delete_item(Key={"account_id": h.ACCOUNT})
    result = _run(aws, _session())
    assert result["records_collected"] == 3
    assert "coverage_assessed_at" not in h.region_row()
