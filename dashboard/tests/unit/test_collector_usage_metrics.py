"""Collector accuracy: 7-day peak, batched GetMetricData, skip API-rate
quotas, use each quota's recommended statistic.

Based on field feedback on proactive quota scans.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from tests.unit.test_lambda_collector import handler  # noqa: F401  (fixture)


def _metric(dims=None, stat=None, ns="AWS/Usage", name="ResourceCount"):
    m = {"MetricNamespace": ns, "MetricName": name, "MetricDimensions": dims or {"Service": "EC2"}}
    if stat:
        m["MetricStatisticRecommendation"] = stat
    return m


# --- usage_query_spec -------------------------------------------------------------

def test_spec_skips_quota_without_usage_metric(handler):
    assert handler.usage_query_spec("ec2", None) is None
    assert handler.usage_query_spec("ec2", {"MetricNamespace": "AWS/Usage"}) is None


def test_spec_skips_api_rate_quotas_for_every_service(handler):
    api = _metric(dims={"Service": "EC2", "Type": "API", "Resource": "DescribeInstances"})
    assert handler.usage_query_spec("ec2", api) is None
    assert handler.usage_query_spec("lambda", _metric(dims={"Type": "api"})) is None


def test_spec_keeps_resource_quotas_and_servicequotas_rule(handler):
    res = _metric(dims={"Service": "EC2", "Type": "Resource", "Resource": "vCPU"})
    assert handler.usage_query_spec("ec2", res)["stat"] == "Maximum"
    assert handler.usage_query_spec("servicequotas", _metric()) is None


def test_spec_uses_recommended_statistic(handler):
    assert handler.usage_query_spec("lambda", _metric(stat="Sum"))["stat"] == "Sum"
    assert handler.usage_query_spec("lambda", _metric(stat="p99"))["stat"] == "Maximum"


def test_spec_dimensions_are_sorted_name_value_pairs(handler):
    spec = handler.usage_query_spec("ec2", _metric(dims={"b": "2", "a": "1"}))
    assert spec["dimensions"] == [{"Name": "a", "Value": "1"}, {"Name": "b", "Value": "2"}]


# --- fetch_usage_peaks ---------------------------------------------------------------

def _spec(handler, n=1):
    return {f"L-{i}": handler.usage_query_spec("ec2", _metric()) for i in range(n)}


def test_peak_is_max_over_window_not_latest(handler):
    cw = MagicMock()
    # Values come newest first: latest is 3, but the weekly peak is 90.
    cw.get_metric_data.return_value = {"MetricDataResults": [
        {"Id": "q0", "Values": [3.0, 10.0, 90.0, 5.0], "StatusCode": "Complete"}]}
    peaks = handler.fetch_usage_peaks(cw, _spec(handler), lookback_hours=168)
    assert peaks == {"L-0": Decimal("90.0")}
    kw = cw.get_metric_data.call_args.kwargs
    assert (kw["EndTime"] - kw["StartTime"]).total_seconds() == 168 * 3600
    assert kw["MetricDataQueries"][0]["MetricStat"]["Period"] == 3600


def test_no_datapoints_is_none_not_zero(handler):
    cw = MagicMock()
    cw.get_metric_data.return_value = {"MetricDataResults": [
        {"Id": "q0", "Values": [], "StatusCode": "Complete"}]}
    assert handler.fetch_usage_peaks(cw, _spec(handler)) == {"L-0": None}


def test_batches_of_500_queries(handler):
    cw = MagicMock()

    def _resp(**kw):
        return {"MetricDataResults": [
            {"Id": q["Id"], "Values": [1.0], "StatusCode": "Complete"} for q in kw["MetricDataQueries"]]}

    cw.get_metric_data.side_effect = _resp
    peaks = handler.fetch_usage_peaks(cw, _spec(handler, 1201))
    sizes = [len(c.kwargs["MetricDataQueries"]) for c in cw.get_metric_data.call_args_list]
    assert sizes == [500, 500, 201]
    assert len(peaks) == 1201


def test_follows_next_token_and_merges_values(handler):
    cw = MagicMock()
    cw.get_metric_data.side_effect = [
        {"MetricDataResults": [{"Id": "q0", "Values": [4.0], "StatusCode": "PartialData"}], "NextToken": "t1"},
        {"MetricDataResults": [{"Id": "q0", "Values": [7.0], "StatusCode": "Complete"}]},
    ]
    assert handler.fetch_usage_peaks(cw, _spec(handler)) == {"L-0": Decimal("7.0")}
    assert cw.get_metric_data.call_args_list[1].kwargs["NextToken"] == "t1"


def test_incomplete_or_failed_lookup_raises(handler):
    cw = MagicMock()
    cw.get_metric_data.return_value = {"MetricDataResults": [
        {"Id": "q0", "Values": [1.0], "StatusCode": "InternalError"}]}
    with pytest.raises(RuntimeError, match="did not complete"):
        handler.fetch_usage_peaks(cw, _spec(handler))
    cw.get_metric_data.return_value = {"MetricDataResults": []}
    with pytest.raises(RuntimeError, match="did not complete"):
        handler.fetch_usage_peaks(cw, _spec(handler))


def test_no_specs_makes_no_call(handler):
    cw = MagicMock()
    assert handler.fetch_usage_peaks(cw, {}) == {}
    cw.get_metric_data.assert_not_called()


# --- end to end through collect_account_quotas -----------------------------------

def _session(quotas, cw):
    sq = MagicMock()
    sq.get_paginator.side_effect = lambda name: MagicMock(paginate=MagicMock(return_value=(
        [{"Services": [{"ServiceCode": "ec2"}]}] if name == "list_services" else [{"Quotas": quotas}]
    )))
    session = MagicMock()
    session.client.side_effect = lambda svc, **kw: sq if svc == "service-quotas" else cw
    return session


def test_collect_writes_peak_and_one_cloudwatch_call_per_service(handler):
    quotas = [
        {"QuotaCode": "L-VCPU", "QuotaName": "vCPU", "Value": 100,
         "UsageMetric": _metric(dims={"Type": "Resource", "Resource": "vCPU"})},
        {"QuotaCode": "L-API", "QuotaName": "DescribeInstances rate", "Value": 50,
         "UsageMetric": _metric(dims={"Type": "API", "Resource": "DescribeInstances"}, name="CallCount")},
        {"QuotaCode": "L-NONE", "QuotaName": "No metric", "Value": 5},
    ]
    cw = MagicMock()
    from tests.unit.test_lambda_collector import list_usage_metrics
    list_usage_metrics(cw, quotas)
    cw.get_metric_data.return_value = {"MetricDataResults": [
        {"Id": "q0", "Values": [12.0, 64.0, 30.0], "StatusCode": "Complete"}]}
    table = MagicMock()
    writer = table.batch_writer.return_value.__enter__.return_value
    with patch.object(handler, "boto3") as mb:
        mb.resource.return_value.Table.return_value = table
        result = handler.collect_account_quotas(_session(quotas, cw), "111111111111", ["us-east-1"])

    assert result["records_collected"] == 3
    assert cw.get_metric_data.call_count == 1
    assert len(cw.get_metric_data.call_args.kwargs["MetricDataQueries"]) == 1  # API + no-metric skipped
    cw.get_metric_statistics.assert_not_called()
    items = {c.kwargs["Item"]["quota_key"].split("#")[1]: c.kwargs["Item"] for c in writer.put_item.call_args_list}
    assert items["L-VCPU"]["value"] == Decimal("64.0")
    assert items["L-VCPU"]["usage_window_hours"] == handler.USAGE_LOOKBACK_HOURS
    assert items["L-VCPU"]["usage_statistic"] == "Maximum"
    assert items["L-API"]["value"] == Decimal("0") and items["L-API"]["usage_window_hours"] == 0
    assert items["L-NONE"]["usage_statistic"] == ""


def test_lookback_env_is_bounded(monkeypatch, handler):
    import importlib
    import sys
    for value, expected in (("24", 24), ("0", 1), ("9999", 336), ("abc", 168)):
        monkeypatch.setenv("USAGE_LOOKBACK_HOURS", value)
        sys.modules.pop("handler", None)
        assert importlib.import_module("handler").USAGE_LOOKBACK_HOURS == expected
    monkeypatch.delenv("USAGE_LOOKBACK_HOURS")
    sys.modules.pop("handler", None)
