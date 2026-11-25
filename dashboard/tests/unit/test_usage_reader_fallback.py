"""Usage reader fallbacks and JSON serialisation of sets.

1. Collection failed with AccessDenied on cloudwatch:GetMetricData
   because older customer roles only allow GetMetricStatistics. The
   collector now falls back to GetMetricStatistics, and only queries usage
   metrics that ListMetrics reports (fewer billed metric requests).
2. The account records API returned HTTP 500 for records with
   notified_versions (a DynamoDB string set).
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from tests.unit.test_lambda_collector import handler, list_usage_metrics  # noqa: F401  (fixture)


def _denied(op="GetMetricData"):
    return ClientError({"Error": {"Code": "AccessDenied", "Message": "not authorized"}}, op)


def _metric(resource="vCPU"):
    return {"MetricNamespace": "AWS/Usage", "MetricName": "ResourceCount",
            "MetricDimensions": {"Type": "Resource", "Resource": resource}}


def _specs(handler, *resources):
    return {f"L-{r}": handler.usage_query_spec("ec2", _metric(r)) for r in resources}


def _listing(cw, *resources):
    list_usage_metrics(cw, [{"UsageMetric": _metric(r)} for r in resources])
    return cw


# --- UsageReader: only existing metrics are queried --------------------------------

def test_reader_queries_only_listed_metrics(handler):
    cw = _listing(MagicMock(), "vCPU")
    cw.get_metric_data.return_value = {"MetricDataResults": [
        {"Id": "q0", "Values": [7.0], "StatusCode": "Complete"}]}
    reader = handler.UsageReader(cw)
    peaks = reader.peaks(_specs(handler, "vCPU", "Unused1", "Unused2"))
    assert peaks == {"L-vCPU": Decimal("7.0"), "L-Unused1": None, "L-Unused2": None}
    queries = cw.get_metric_data.call_args.kwargs["MetricDataQueries"]
    assert len(queries) == 1 and reader.metrics_requested == 1


def test_reader_lists_each_namespace_once_per_region(handler):
    cw = _listing(MagicMock(), "vCPU")
    cw.get_metric_data.return_value = {"MetricDataResults": [
        {"Id": "q0", "Values": [1.0], "StatusCode": "Complete"}]}
    reader = handler.UsageReader(cw)
    reader.peaks(_specs(handler, "vCPU"))
    reader.peaks(_specs(handler, "vCPU"))
    assert [c.args[0] for c in cw.get_paginator.call_args_list] == ["list_metrics"]


def test_reader_without_any_listed_metric_makes_no_metric_call(handler):
    cw = _listing(MagicMock())
    reader = handler.UsageReader(cw)
    assert reader.peaks(_specs(handler, "vCPU")) == {"L-vCPU": None}
    cw.get_metric_data.assert_not_called()
    cw.get_metric_statistics.assert_not_called()


def test_reader_queries_everything_when_listmetrics_is_denied(handler):
    cw = MagicMock()
    cw.get_paginator.return_value.paginate.side_effect = _denied("ListMetrics")
    cw.get_metric_data.return_value = {"MetricDataResults": [
        {"Id": "q0", "Values": [2.0], "StatusCode": "Complete"},
        {"Id": "q1", "Values": [], "StatusCode": "Complete"}]}
    reader = handler.UsageReader(cw)
    peaks = reader.peaks(_specs(handler, "A", "B"))
    assert peaks == {"L-A": Decimal("2.0"), "L-B": None}
    assert "cloudwatch:ListMetrics" in reader.needs_role_update


# --- UsageReader: GetMetricStatistics fallback ---------------------------------------

def test_reader_falls_back_to_statistics_when_getmetricdata_denied(handler):
    cw = _listing(MagicMock(), "vCPU", "Other")
    cw.get_metric_data.side_effect = _denied()
    cw.get_metric_statistics.side_effect = lambda **kw: {"Datapoints": (
        [{"Maximum": 3.0}, {"Maximum": 41.0}] if kw["Dimensions"][0]["Value"] == "vCPU" else [])}
    reader = handler.UsageReader(cw)
    peaks = reader.peaks(_specs(handler, "vCPU", "Other"))
    assert peaks == {"L-vCPU": Decimal("41.0"), "L-Other": None}
    assert reader.use_statistics is True
    assert reader.needs_role_update == {"cloudwatch:GetMetricData"}
    kw = cw.get_metric_statistics.call_args.kwargs
    assert kw["Period"] == 3600 and kw["Statistics"] == ["Maximum"]
    assert (kw["EndTime"] - kw["StartTime"]).total_seconds() == handler.USAGE_LOOKBACK_HOURS * 3600


def test_reader_stays_on_statistics_after_first_denial(handler):
    cw = _listing(MagicMock(), "vCPU")
    cw.get_metric_data.side_effect = _denied()
    cw.get_metric_statistics.return_value = {"Datapoints": [{"Maximum": 5.0}]}
    reader = handler.UsageReader(cw)
    reader.peaks(_specs(handler, "vCPU"))
    reader.peaks(_specs(handler, "vCPU"))
    assert cw.get_metric_data.call_count == 1
    assert cw.get_metric_statistics.call_count == 2


def test_statistics_failure_still_raises(handler):
    cw = _listing(MagicMock(), "vCPU")
    cw.get_metric_data.side_effect = _denied()
    cw.get_metric_statistics.side_effect = _denied("GetMetricStatistics")
    with pytest.raises(ClientError):
        handler.UsageReader(cw).peaks(_specs(handler, "vCPU"))


def test_other_getmetricdata_errors_are_not_masked(handler):
    cw = _listing(MagicMock(), "vCPU")
    cw.get_metric_data.side_effect = ClientError(
        {"Error": {"Code": "InternalServiceError", "Message": "x"}}, "GetMetricData")
    with pytest.raises(ClientError):
        handler.UsageReader(cw).peaks(_specs(handler, "vCPU"))
    cw.get_metric_statistics.assert_not_called()


# --- end to end: an old customer role (no GetMetricData) collects -----------------------

def _session(quotas, cw):
    sq = MagicMock()
    sq.get_paginator.side_effect = lambda name: MagicMock(paginate=MagicMock(return_value=(
        [{"Services": [{"ServiceCode": "ec2"}]}] if name == "list_services" else [{"Quotas": quotas}])))
    session = MagicMock()
    session.client.side_effect = lambda svc, **kw: sq if svc == "service-quotas" else cw
    return session


def test_collect_succeeds_with_statistics_only_role(handler):
    # L-1216C47A is a key quota, so coverage is only complete if it was written.
    quotas = [{"QuotaCode": "L-1216C47A", "QuotaName": "vCPU", "Value": 100, "UsageMetric": _metric("vCPU")},
              {"QuotaCode": "L-IDLE", "QuotaName": "Idle", "Value": 10, "UsageMetric": _metric("Idle")}]
    cw = _listing(MagicMock(), "vCPU")
    cw.get_metric_data.side_effect = _denied()
    cw.get_metric_statistics.return_value = {"Datapoints": [{"Maximum": 64.0}]}
    table = MagicMock()
    writer = table.batch_writer.return_value.__enter__.return_value
    with patch.object(handler, "boto3") as mb:
        mb.resource.return_value.Table.return_value = table
        result = handler.collect_account_quotas(_session(quotas, cw), "111111111111", ["us-east-1"])
    assert result["records_collected"] == 2
    items = {c.kwargs["Item"]["quota_key"].split("#")[1]: c.kwargs["Item"]
             for c in writer.put_item.call_args_list}
    assert items["L-1216C47A"]["value"] == Decimal("64.0")
    assert cw.get_metric_statistics.call_count == 1  # L-IDLE has no metric data: not queried
    coverage = table.update_item.call_args.kwargs["ExpressionAttributeValues"]
    assert coverage[":coverage_status"] == "complete"
    assert coverage[":coverage_needs_role_update"] == ["cloudwatch:GetMetricData"]
    assert coverage[":coverage_metrics_requested"] == 1


# --- records API: sets serialize as lists ---------------------------------------------

def test_json_provider_serializes_sets_as_sorted_lists():
    from app import create_app

    app = create_app()
    with app.app_context():
        body = app.json.dumps({"notified_versions": {"v2", "v1"}, "n": {Decimal("2"), Decimal("1")},
                               "f": frozenset({"b", "a"})})
    import json
    data = json.loads(body)
    assert data["notified_versions"] == ["v1", "v2"]
    assert data["n"] == [1, 2] or data["n"] == ["1", "2"]
    assert data["f"] == ["a", "b"]


def test_account_records_endpoint_returns_200_with_notified_versions(monkeypatch):
    from app import create_app
    from tests import fixtures_scale as fx
    from tests.unit.test_internal_api_auth import TestConfig, _make_session_cookie

    record = {"account_id": "111111111111", "quota_key": "ec2#L-1#us-east-1",
              "path_status": "unhappy_path", "last_updated": "2026-10-25T00:00:00+00:00",
              "notified_version": "v2", "notified_versions": {"v1", "v2"}}
    client = create_app(TestConfig).test_client()
    client.set_cookie("cognito_session", _make_session_cookie(), domain="localhost")
    with fx.scale_env(monkeypatch) as res:
        fx.register(res, "111111111111")
        fx.put(res, "QuotaWardenRecords", record)
        client.application.config["READ_MODEL"] = fx.read_model(res)
        resp = client.get("/api/v1/quotawarden-internal/accounts/111111111111")
    assert resp.status_code == 200
    assert resp.get_json()["records"][0]["notified_versions"] == ["v1", "v2"]


def test_coverage_notice_explains_each_missing_permission():
    js = (Path(__file__).resolve().parents[2] / "app" / "static" / "quotawarden.js").read_text()
    assert "Until then these checks are skipped" not in js
    assert "Optional permission missing" in js
    for perm in ("cloudwatch:GetMetricData", "cloudwatch:ListMetrics", "ec2:DescribeVpcs",
                 "iam:GetAccountSummary", "ce:GetCostAndUsage"):
        assert f"'{perm}':" in js
    assert "only the Bedrock per-model check is skipped" in js


# --- Healthy rule in observe mode, clickable Quotas Utilization cards --------

REPO = Path(__file__).resolve().parents[3]

def _cfg(acct, am="not_enabled", comp="not_applicable", mode=""):
    return {"account_id": acct, "auto_management_status": am,
            "aggregate_compliance_status": comp, "am_mode_effective": mode}


def test_observe_mode_healthy_means_no_open_quota_event(monkeypatch):
    from app.api.quotawarden import compute_portfolio_summary
    monkeypatch.setenv("QUOTAWARDEN_MODE", "observe")
    records = [{"account_id": "111111111111", "path_status": "unhappy_path_alert"}]
    out = compute_portfolio_summary(records, [_cfg("111111111111"), _cfg("222222222222")])
    assert out["healthy_count"] == 1
    assert out["health_reasons"]["222222222222"] == []
    assert out["health_reasons"]["111111111111"] == ["a quota event needs action"]


def test_notify_modes_keep_the_full_healthy_rule(monkeypatch):
    from app.api.quotawarden import compute_portfolio_summary
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_only")
    cfgs = [_cfg("111111111111", am="enabled", comp="compliant"),
            _cfg("222222222222"),
            # per-customer observe override wins over the deployment mode
            _cfg("333333333333", mode="observe")]
    out = compute_portfolio_summary([], cfgs)
    assert out["healthy_count"] == 2
    reasons = out["health_reasons"]["222222222222"]
    assert any("Automatic Management not enabled" in r for r in reasons)
    assert any(r.startswith("compliance not applicable") for r in reasons)
    assert out["health_reasons"]["333333333333"] == []
