"""Sum usage metrics on quotas without a Period are read per minute.

Example: EMR Serverless "Max concurrent vCPUs per account"
(L-D05C8A75) would show 6,048 of 4,000 (151%). Its usage metric is AWS/Usage
ResourceCount with the Sum recommendation and the quota has no Period, so an
hourly Sum of per-minute datapoints was compared with the limit.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from tests.unit.test_lambda_collector import handler, list_usage_metrics  # noqa: F401  (fixture)
from tests.unit.test_rate_quotas_and_event_versions import SES_METRIC, _collect

EMR_METRIC = {"MetricNamespace": "AWS/Usage", "MetricName": "ResourceCount",
              "MetricDimensions": {"Class": "None", "Resource": "vCPU",
                                   "Service": "EMR Serverless", "Type": "Resource"},
              "MetricStatisticRecommendation": "Sum"}
EMR_QUOTA = {"QuotaCode": "L-D05C8A75", "QuotaName": "Max concurrent vCPUs per account",
             "Value": 4000, "UsageMetric": EMR_METRIC}
GAUGE_METRIC = {"MetricNamespace": "AWS/Usage", "MetricName": "ResourceCount",
                "MetricDimensions": {"Class": "G/Spot", "Resource": "vCPU", "Service": "EC2",
                                     "Type": "Resource"},
                "MetricStatisticRecommendation": "Maximum"}
HOUR = {"Period": {"PeriodValue": 1, "PeriodUnit": "HOUR"}}
MINUTE = {"Period": {"PeriodValue": 1, "PeriodUnit": "MINUTE"}}
SECOND = {"Period": {"PeriodValue": 1, "PeriodUnit": "SECOND"}}


# --- query period --------------------------------------------------------------------

def test_sum_without_quota_period_is_read_per_minute(handler):
    spec = handler.usage_query_spec("emr-serverless", EMR_METRIC, EMR_QUOTA)
    assert spec["stat"] == "Sum" and spec["period"] == 60
    assert handler.usage_comparable(EMR_QUOTA, spec)


def test_gauge_keeps_hourly_period(handler):
    """EC2 "All G and VT Spot Instance Requests" (Maximum) is unchanged."""
    spec = handler.usage_query_spec("ec2", GAUGE_METRIC, {"QuotaCode": "L-3819A6DF"})
    assert spec["stat"] == "Maximum" and spec["period"] == 3600
    assert handler.usage_comparable({"Period": {"PeriodValue": 5, "PeriodUnit": "MINUTE"}}, spec)


def test_quota_with_period_follows_minute_or_hour(handler):
    hourly = handler.usage_query_spec("ses", SES_METRIC, HOUR)
    assert hourly["period"] == 3600 and handler.usage_comparable(HOUR, hourly)
    per_minute = handler.usage_query_spec("ses", SES_METRIC, MINUTE)
    assert per_minute["period"] == 60 and handler.usage_comparable(MINUTE, per_minute)
    per_second = handler.usage_query_spec("ses", SES_METRIC, SECOND)
    assert per_second["period"] == 3600 and not handler.usage_comparable(SECOND, per_second)
    daily = {"Period": {"PeriodValue": 1, "PeriodUnit": "DAY"}}
    assert not handler.usage_comparable(daily, handler.usage_query_spec("ses", SES_METRIC, daily))


# --- GetMetricData ---------------------------------------------------------------------

def test_minute_query_uses_period_60_and_peak_is_max_minute_sum(handler):
    cw = MagicMock()
    # Per-minute sums; the hourly sum of these would be far above the limit.
    cw.get_metric_data.return_value = {"MetricDataResults": [
        {"Id": "q0", "Values": [96.0] * 60 + [112.0, 48.0], "StatusCode": "Complete"}]}
    spec = handler.usage_query_spec("emr-serverless", EMR_METRIC, EMR_QUOTA)
    assert handler.fetch_usage_peaks(cw, {"L-D05C8A75": spec}) == {"L-D05C8A75": Decimal("112.0")}
    stat = cw.get_metric_data.call_args.kwargs["MetricDataQueries"][0]["MetricStat"]
    assert stat["Period"] == 60 and stat["Stat"] == "Sum"


def test_minute_queries_are_batched_within_datapoint_limit(handler):
    cw = MagicMock()
    cw.get_metric_data.side_effect = lambda **kw: {"MetricDataResults": [
        {"Id": q["Id"], "Values": [1.0], "StatusCode": "Complete"} for q in kw["MetricDataQueries"]]}
    minute = handler.usage_query_spec("emr-serverless", EMR_METRIC, EMR_QUOTA)
    gauge = handler.usage_query_spec("ec2", GAUGE_METRIC)
    specs = {f"S-{i}": minute for i in range(25)} | {f"G-{i}": gauge for i in range(3)}
    peaks = handler.fetch_usage_peaks(cw, specs, lookback_hours=168)
    assert len(peaks) == 28 and all(v == Decimal("1.0") for v in peaks.values())
    calls = [c.kwargs["MetricDataQueries"] for c in cw.get_metric_data.call_args_list]
    # 10,080 per-minute points per query over 7 days: 10 queries per call.
    assert [len(q) for q in calls] == [3, 10, 10, 5]
    for queries in calls:
        assert len({q["MetricStat"]["Period"] for q in queries}) == 1
        points = sum(168 * 3600 // q["MetricStat"]["Period"] for q in queries)
        assert points <= handler.GET_METRIC_DATA_MAX_DATAPOINTS


def test_minute_query_follows_next_token(handler):
    cw = MagicMock()
    cw.get_metric_data.side_effect = [
        {"MetricDataResults": [{"Id": "q0", "Values": [5.0], "StatusCode": "PartialData"}], "NextToken": "t1"},
        {"MetricDataResults": [{"Id": "q0", "Values": [9.0], "StatusCode": "Complete"}]},
    ]
    spec = handler.usage_query_spec("emr-serverless", EMR_METRIC, EMR_QUOTA)
    assert handler.fetch_usage_peaks(cw, {"L-D05C8A75": spec}) == {"L-D05C8A75": Decimal("9.0")}
    assert cw.get_metric_data.call_args_list[1].kwargs["NextToken"] == "t1"


# --- GetMetricStatistics fallback -----------------------------------------------------

def test_statistics_fallback_splits_minute_query_into_daily_calls(handler):
    cw = MagicMock()
    peaks_by_day = iter([10.0, 20.0, 112.0, 30.0, 40.0, 50.0, 60.0])
    cw.get_metric_statistics.side_effect = lambda **kw: {"Datapoints": [{"Sum": next(peaks_by_day)}]}
    spec = handler.usage_query_spec("emr-serverless", EMR_METRIC, EMR_QUOTA)
    peaks = handler.fetch_usage_peaks_statistics(cw, {"L-D05C8A75": spec}, lookback_hours=168)
    assert peaks == {"L-D05C8A75": Decimal("112.0")}
    calls = [c.kwargs for c in cw.get_metric_statistics.call_args_list]
    assert len(calls) == 7
    for kw in calls:
        assert kw["Period"] == 60 and kw["Statistics"] == ["Sum"]
        assert kw["EndTime"] - kw["StartTime"] == timedelta(days=1)
    for a, b in zip(calls, calls[1:]):
        assert a["EndTime"] == b["StartTime"]


def test_statistics_fallback_gauge_is_one_call(handler):
    cw = MagicMock()
    cw.get_metric_statistics.return_value = {"Datapoints": [{"Maximum": 6000.0}]}
    spec = handler.usage_query_spec("ec2", GAUGE_METRIC)
    assert handler.fetch_usage_peaks_statistics(cw, {"L-3819A6DF": spec}) == {"L-3819A6DF": Decimal("6000.0")}
    assert cw.get_metric_statistics.call_count == 1
    assert cw.get_metric_statistics.call_args.kwargs["Period"] == 3600


# --- stored history -------------------------------------------------------------------

def _emr_collect(handler, previous_rows):
    cw = MagicMock()
    list_usage_metrics(cw, [EMR_QUOTA])
    cw.get_metric_data.return_value = {"MetricDataResults": [
        {"Id": "q0", "Values": [96.0, 112.0], "StatusCode": "Complete"}]}
    items = _collect(handler, [EMR_QUOTA], cw, previous_rows)
    stat = cw.get_metric_data.call_args.kwargs["MetricDataQueries"][0]["MetricStat"]
    assert stat["Period"] == 60
    return items["L-D05C8A75"]


def test_history_resets_when_usage_method_changes(handler):
    """A row with no period marker (hourly sums) restarts history and alerting."""
    stale = {"ec2#L-D05C8A75": {
        "history": [{"d": "2026-10-20", "v": Decimal("6048")}, {"d": "2026-10-21", "v": Decimal("5900")}],
        "alerted_level": "critical"}}
    item = _emr_collect(handler, stale)
    assert item["value"] == Decimal("112.0")
    assert item["usage_query_period_seconds"] == 60
    assert len(item["history"]) == 1 and item["history"][0]["v"] == Decimal("112.0")
    assert "daily_growth" not in item
    assert item["level"] == "ok" and item["alerted_level"] == ""


def test_history_kept_when_usage_method_is_the_same(handler):
    kept = {"ec2#L-D05C8A75": {
        "history": [{"d": "2020-01-01", "v": Decimal("100")}],
        "alerted_level": "", "usage_query_period_seconds": Decimal("60")}}
    item = _emr_collect(handler, kept)
    assert len(item["history"]) == 2 and item["history"][0]["v"] == Decimal("100")


def test_gauge_history_from_hourly_rows_is_kept(handler):
    """Rows without the marker were read hourly: gauge quotas keep their history."""
    previous = {"history": [{"d": "2020-01-01", "v": Decimal("5")}], "alerted_level": "warning"}
    item = {"usage_query_period_seconds": 3600}
    assert handler.reset_on_method_change(item, previous) is previous
    assert handler.reset_on_method_change({"usage_query_period_seconds": 60}, previous) is None
    assert handler.reset_on_method_change({}, previous) is previous


# --- the quotas reported as overstated ---------------------------------------------------
# Each is an AWS/Usage ResourceCount metric with the Sum recommendation, no quota
# Period, published once a minute. The two codes marked "example" are placeholders:
# the reading depends on the metric shape, not on the code.

def _resource_count(service: str, resource: str) -> dict:
    return {"MetricNamespace": "AWS/Usage", "MetricName": "ResourceCount",
            "MetricDimensions": {"Class": "None", "Resource": resource, "Service": service,
                                 "Type": "Resource"},
            "MetricStatisticRecommendation": "Sum"}


OVERSTATED = [
    {"QuotaCode": "L-D05C8A75", "QuotaName": "Max concurrent vCPUs per account", "Value": 4000,
     "UsageMetric": _resource_count("EMR Serverless", "vCPU")},
    {"QuotaCode": "L-EXAMPLE01", "QuotaName": "Max concurrent flex vCPUs per account", "Value": 4000,
     "UsageMetric": _resource_count("EMR Serverless", "FlexvCPU")},
    {"QuotaCode": "L-EXAMPLE02", "QuotaName": "Replication sets per account", "Value": 1,
     "UsageMetric": _resource_count("SSM Incident Manager", "ReplicationSet")},
]


def _collect_one(handler, quota, minute_values):
    cw = MagicMock()
    list_usage_metrics(cw, [quota])
    cw.get_metric_data.return_value = {"MetricDataResults": [
        {"Id": "q0", "Values": minute_values, "StatusCode": "Complete"}]}
    items = _collect(handler, [quota], cw)
    stat = cw.get_metric_data.call_args.kwargs["MetricDataQueries"][0]["MetricStat"]
    return items[quota["QuotaCode"]], stat


@pytest.mark.parametrize("quota", OVERSTATED, ids=lambda q: q["QuotaName"])
def test_per_minute_sum_quotas_report_the_peak_minute(handler, quota):
    spec = handler.usage_query_spec("emr-serverless", quota["UsageMetric"], quota)
    assert spec["stat"] == "Sum" and spec["period"] == 60
    assert handler.usage_comparable(quota, spec)
    # 60 one-minute points at 1/4 of the limit: an hourly Sum would be 15x the limit.
    level = quota["Value"] / 4
    item, stat = _collect_one(handler, quota, [float(level)] * 60)
    assert stat["Period"] == 60 and stat["Stat"] == "Sum"
    assert item["value"] == Decimal(str(float(level)))
    assert item["utilization_pct"] == Decimal("25.0")
    assert item["level"] == "ok"


def test_five_minute_sum_gauge_reports_the_period_max_not_the_hourly_sum(handler):
    """KMS grants per key example: published every 5 minutes, hourly Sum 96, Maximum 8."""
    quota = {"QuotaCode": "L-EXAMPLE03", "QuotaName": "Grants for a KMS key", "Value": 50000,
             "UsageMetric": _resource_count("KMS", "GrantsPerKey")}
    spec = handler.usage_query_spec("kms", quota["UsageMetric"], quota)
    assert spec["period"] == 60
    # One point every 5 minutes lands in its own one-minute bucket: 12 points of 8.
    item, stat = _collect_one(handler, quota, [8.0] * 12)
    assert stat["Period"] == 60
    assert item["value"] == Decimal("8.0")
    assert sum([8.0] * 12) == 96.0  # what the hourly Sum would have reported
