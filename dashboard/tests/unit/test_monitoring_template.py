"""10-monitoring.yaml adds the missing alarms and one dashboard."""
from __future__ import annotations

import json
import re

from tests.unit.test_web_tier_isolation import TEMPLATES, _template

TABLES = (
    "Accounts", "ServiceQuotas", "Summaries", "AmRequests", "Outbox", "Sessions",
    "QuotaWardenRecords", "QuotaWardenAccountConfig", "QuotaWardenRegionConfig", "HealthEvents",
)
EXISTING_ALARMS = (
    "no-successful-cycle-26h", "collection-cycle-failed",
    "notification-delivery-failed", "quota-collector-dlq-depth",
)


def _mon():
    return _template("10-monitoring.yaml")


def _alarms():
    return {k: r for k, r in _mon()["Resources"].items() if r["Type"] == "AWS::CloudWatch::Alarm"}


def _metric_dims(alarm, metric_name):
    for m in alarm["Properties"]["Metrics"]:
        stat = m.get("MetricStat")
        if stat and stat["Metric"]["MetricName"] == metric_name:
            return {d["Name"]: d["Value"] for d in stat["Metric"]["Dimensions"]}
    raise AssertionError(metric_name)


def test_every_alarm_notifies_the_alerts_topic():
    alarms = _alarms()
    assert alarms
    for name, alarm in alarms.items():
        props = alarm["Properties"]
        assert props["AlarmActions"] == ["AlertsTopicArn"], name
        assert props["TreatMissingData"] == "notBreaching", name
        assert props["AlarmName"].startswith("${StackName}-"), name
    assert _mon()["Parameters"]["AlertsTopicArn"]["AllowedPattern"] == "^arn:aws[a-z-]*:sns:.+"


def test_required_alarms_are_present():
    names = {a["Properties"]["AlarmName"].removeprefix("${StackName}-") for a in _alarms().values()}
    required = {
        "collector-errors", "collector-throttles", "collection-queue-age",
        "dispatch-skipped", "cycle-duration", "api-5xx", "api-latency-p95",
        "web-errors", "web-throttles", "web-duration-p95", "scheduler-below-desired",
        "ddb-throttles-servicequotas-usageindex",
    } | {f"ddb-throttles-{t.lower()}" for t in TABLES}
    assert required <= names
    assert not names & {"alb-5xx", "alb-latency-p95", "web-below-desired"}
    # The existing alarms stay in their own stacks.
    assert not names & set(EXISTING_ALARMS)


def test_one_throttle_alarm_per_table_and_the_usage_index():
    alarms = [a for a in _alarms().values()
              if a["Properties"]["AlarmName"].startswith("${StackName}-ddb-throttles-")]
    seen = set()
    for alarm in alarms:
        r = _metric_dims(alarm, "ReadThrottleEvents")
        w = _metric_dims(alarm, "WriteThrottleEvents")
        assert r == w
        seen.add((r["TableName"], r.get("GlobalSecondaryIndexName")))
    assert seen == {(f"${{StackName}}-{t}", None) for t in TABLES} | {
        ("${StackName}-ServiceQuotas", "UsageIndex"),
        ("${StackName}-ServiceQuotas", "AccountUsageIndex"),
    }


def test_emf_alarms_use_the_parameterised_metric_contract():
    t = _mon()
    params = t["Parameters"]
    assert params["MetricsNamespace"]["Default"] == "QuotaWarden"
    assert params["DispatchSkippedMetricName"]["Default"] == "DispatchSkipped"
    assert params["CycleDurationMetricName"]["Default"] == "CycleDurationSeconds"
    skipped = t["Resources"]["DispatchSkippedAlarm"]["Properties"]
    assert skipped["Namespace"] == "MetricsNamespace"
    assert skipped["MetricName"] == "DispatchSkippedMetricName"
    assert skipped["Dimensions"] == [{"Name": "StackName", "Value": "StackName"}]
    duration = t["Resources"]["CycleDurationAlarm"]["Properties"]
    assert duration["MetricName"] == "CycleDurationMetricName"
    assert duration["Threshold"] == "CycleDurationAlarmSeconds"


def test_no_conditional_alarms_and_web_tier_dimensions():
    t = _mon()
    resources = t["Resources"]
    assert "Conditions" not in t
    assert all("Condition" not in r for r in resources.values())
    api = {"ApiName": "${StackName}-dashboard", "Stage": "prod"}
    for name in ("ApiGateway5xxAlarm", "ApiLatencyP95Alarm"):
        props = resources[name]["Properties"]
        assert props["Namespace"] == "AWS/ApiGateway"
        assert {d["Name"]: d["Value"] for d in props["Dimensions"]} == api
    assert resources["ApiLatencyP95Alarm"]["Properties"]["ExtendedStatistic"] == "p95"
    for name in ("WebErrorsAlarm", "WebThrottlesAlarm", "WebDurationP95Alarm"):
        props = resources[name]["Properties"]
        assert props["Namespace"] == "AWS/Lambda"
        assert props["Dimensions"] == [{"Name": "FunctionName", "Value": "${StackName}-web"}]


def _dashboard_body():
    body = _mon()["Resources"]["OperationsDashboard"]["Properties"]["DashboardBody"]
    return re.sub(r"\$\{[^}]+\}", "X", body)


def test_dashboard_body_is_valid_json_and_lists_all_alarms():
    body = json.loads(_dashboard_body())
    alarm_widgets = [w for w in body["widgets"] if w["type"] == "alarm"]
    assert len(alarm_widgets) == 1
    raw = _mon()["Resources"]["OperationsDashboard"]["Properties"]["DashboardBody"]
    alarm_names = {a["Properties"]["AlarmName"].removeprefix("${StackName}-") for a in _alarms().values()}
    for name in alarm_names | set(EXISTING_ALARMS):
        assert f":alarm:${{StackName}}-{name}\"" in raw, name
    assert len(alarm_widgets[0]["properties"]["alarms"]) == len(alarm_names) + len(EXISTING_ALARMS)


def test_dashboard_uses_the_metric_name_parameters():
    raw = _mon()["Resources"]["OperationsDashboard"]["Properties"]["DashboardBody"]
    assert '"${MetricsNamespace}", "${DispatchSkippedMetricName}"' in raw
    assert '"${MetricsNamespace}", "${CycleDurationMetricName}"' in raw
    assert '"DispatchSkipped"' not in raw and '"CycleDurationSeconds"' not in raw


def test_no_hardcoded_partition():
    assert "arn:aws:" not in (TEMPLATES / "10-monitoring.yaml").read_text()
