"""Levels, thresholds, trend/days to breach, recommendations, alerts."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from app import quota_insights as qi
from tests.unit.test_lambda_collector import handler  # noqa: F401  (fixture)
from tests.unit.test_web_tier_isolation import REPO


def test_lambda_copy_is_identical():
    app_copy = (REPO / "dashboard" / "app" / "quota_insights.py").read_text()
    lambda_copy = (REPO / "deploy" / "lambda" / "quota_collector" / "quota_insights.py").read_text()
    assert app_copy == lambda_copy
    deploy = (REPO / "deploy" / "scripts" / "deploy.sh").read_text()
    assert "direct_role_mapping.py quota_insights.py" in deploy


# --- thresholds and levels --------------------------------------------------------

def test_default_thresholds():
    t = qi.thresholds_from({})
    assert (t.watch, t.warning, t.critical) == (70, 80, 95)


def test_custom_and_watch_derived():
    t = qi.thresholds_from({"QUOTA_WARNING_PCT": "75", "QUOTA_CRITICAL_PCT": "90"})
    assert (t.watch, t.warning, t.critical) == (65, 75, 90)
    t = qi.thresholds_from({"QUOTA_WARNING_PCT": "75", "QUOTA_CRITICAL_PCT": "90", "QUOTA_WATCH_PCT": "50"})
    assert t.watch == 50


@pytest.mark.parametrize("env", [
    {"QUOTA_WARNING_PCT": "90", "QUOTA_CRITICAL_PCT": "80"},
    {"QUOTA_WARNING_PCT": "abc"},
    {"QUOTA_CRITICAL_PCT": "120"},
    {"QUOTA_WARNING_PCT": "80", "QUOTA_WATCH_PCT": "85"},
])
def test_bad_thresholds_fall_back(env):
    assert qi.thresholds_from(env) == qi.DEFAULT_THRESHOLDS


@pytest.mark.parametrize("pct,level", [
    (None, "unknown"), (0, "ok"), (69.9, "ok"), (70, "watch"), (80, "warning"), (95, "critical"), (130, "critical"),
])
def test_levels(pct, level):
    assert qi.level_for(pct) == level


def test_utilization():
    assert qi.utilization_pct(Decimal("64"), Decimal("100")) == 64.0
    assert qi.utilization_pct(5, 0) is None
    assert qi.utilization_pct("x", 10) is None


# --- history and trend ----------------------------------------------------------------

def test_history_replaces_same_day_and_trims():
    h = []
    for i in range(20):
        h = qi.update_history(h, date(2026, 10, 1 + i), i)
    h = qi.update_history(h, date(2026, 10, 20), 99)
    assert len(h) == qi.HISTORY_DAYS
    assert h[-1] == {"d": "2026-10-20", "v": 99}
    assert h[0]["d"] == "2026-10-07"


def test_trend_rising_days_to_breach():
    h = [{"d": f"2026-10-0{i}", "v": 40 + 10 * i} for i in range(1, 5)]  # 50..80, +10/day
    t = qi.trend(h, 100)
    assert t["trend"] == "rising"
    assert t["daily_growth"] == 10.0
    assert t["days_to_breach"] == 2.0


def test_trend_flat_falling_single_and_at_limit():
    assert qi.trend([{"d": "2026-10-01", "v": 5}], 10)["trend"] == "insufficient_data"
    flat = [{"d": "2026-10-01", "v": 50}, {"d": "2026-10-02", "v": 50}]
    assert qi.trend(flat, 100)["trend"] == "flat"
    falling = [{"d": "2026-10-01", "v": 60}, {"d": "2026-10-02", "v": 50}]
    assert qi.trend(falling, 100)["trend"] == "falling"
    at = [{"d": "2026-10-01", "v": 90}, {"d": "2026-10-02", "v": 100}]
    t = qi.trend(at, 100)
    assert t["trend"] == "at_limit" and t["days_to_breach"] is None
    assert qi.trend([{"d": "bad", "v": 1}], 10)["trend"] == "insufficient_data"


# --- recommendations -------------------------------------------------------------------

def test_recommendation_increase():
    r = qi.recommendation(level="critical", service_code="ec2", quota_code="L-1216C47A",
                          region="eu-west-1", limit=256, peak=250, adjustable=True)
    assert r["action"] == "request_increase"
    assert r["suggested_limit"] == 384
    assert r["console_url"].startswith("https://eu-west-1.console.aws.amazon.com/servicequotas/home/services/ec2/quotas/L-1216C47A")


def test_recommendation_uses_peak_when_higher_and_handles_not_adjustable():
    r = qi.recommendation(level="critical", service_code="s", quota_code="q", region="us-east-1",
                          limit=10, peak=20, adjustable=True)
    assert r["suggested_limit"] == 25
    r = qi.recommendation(level="warning", service_code="s", quota_code="q", region="us-east-1",
                          limit=10, peak=9, adjustable=False)
    assert r["action"] == "not_adjustable" and "suggested_limit" not in r


def test_recommendation_only_when_at_risk():
    base = dict(service_code="s", quota_code="q", region="us-east-1", limit=10, peak=5, adjustable=True)
    assert qi.recommendation(level="ok", **base) is None
    assert qi.recommendation(level="watch", **base) is None
    assert qi.recommendation(level="watch", days_to_breach=12, **base)["action"] == "request_increase"


# --- Lambda: levels, history, alerts ---------------------------------------------------

def _metric():
    return {"MetricNamespace": "AWS/Usage", "MetricName": "ResourceCount",
            "MetricDimensions": {"Type": "Resource", "Resource": "vCPU"}}


def _run(handler, peak, previous=None, publish_ok=True, alerts_on=True):
    quotas = [{"QuotaCode": "L-VCPU", "QuotaName": "vCPU", "Value": 100, "ServiceName": "EC2",
               "UsageMetric": _metric()}]
    sq = MagicMock()
    sq.get_paginator.side_effect = lambda name: MagicMock(paginate=MagicMock(return_value=(
        [{"Services": [{"ServiceCode": "ec2"}]}] if name == "list_services" else [{"Quotas": quotas}])))
    cw = MagicMock()
    from tests.unit.test_lambda_collector import list_usage_metrics
    list_usage_metrics(cw, quotas)
    cw.get_metric_data.return_value = {"MetricDataResults": [
        {"Id": "q0", "Values": [float(peak)], "StatusCode": "Complete"}]}
    session = MagicMock()
    session.client.side_effect = lambda svc, **kw: sq if svc == "service-quotas" else cw
    resource = MagicMock()
    resource.batch_get_item.return_value = {
        "Responses": {handler.DYNAMO_TABLE_QUOTAS: [previous] if previous else []}, "UnprocessedKeys": {}}
    table = resource.Table.return_value
    writer = table.batch_writer.return_value.__enter__.return_value
    outbox: list[dict] = []

    def put_item(Item, **_):
        if Item.get("pk") == "channel#sns":
            if not publish_ok:
                raise Exception("ddb down")
            outbox.append(Item)
    table.put_item.side_effect = put_item
    with patch.object(handler.boto3, "resource", return_value=resource), \
            patch.object(handler.boto3, "client", return_value=MagicMock()), \
            patch.object(handler, "QUOTA_ALERTS_ENABLED", alerts_on), \
            patch.object(handler, "_emit_metric"):
        # A pair collected before (not the silent first-run baseline).
        handler.collect_account_quotas(session, "111111111111", ["us-east-1"],
                                       region_row={"coverage_updated_at": "t"})
    item = writer.put_item.call_args.kwargs["Item"]
    alert_marks = [c for c in table.update_item.call_args_list if "sk" in c.kwargs["Key"]]
    return item, outbox, alert_marks


def test_lambda_writes_level_history_and_trend(handler):
    prev = {"quota_key": "ec2#L-VCPU#us-east-1",
            "history": [{"d": "2000-01-01", "v": Decimal("10")}], "alerted_level": ""}
    item, _, _ = _run(handler, 50, prev)
    assert item["level"] == "ok"
    assert item["utilization_pct"] == Decimal("50.0")
    assert [h["d"] for h in item["history"]][0] == "2000-01-01" and len(item["history"]) == 2
    assert item["trend"] in ("rising", "flat")


def test_lambda_alerts_once_per_rise(handler):
    item, outbox, marks = _run(handler, 85)
    assert item["level"] == "warning"
    assert len(outbox) == 1
    alert = outbox[0]
    assert alert["kind"] == "quota_alert" and alert["severity"] == "warning" and alert["sent"] is False
    assert alert["payload"]["total"] == 1
    assert alert["payload"]["alerts"][0]["quota_name"] == "vCPU"
    assert alert["payload"]["alerts"][0]["service_name"] == "EC2"
    assert len(marks) == 1
    assert marks[0].kwargs["ExpressionAttributeValues"] == {":l": "warning"}

    # Already alerted at warning: no new alert.
    _, outbox, _ = _run(handler, 88, {"quota_key": "ec2#L-VCPU#us-east-1", "alerted_level": "warning"})
    assert outbox == []

    # Rising to critical alerts again.
    item, outbox, _ = _run(handler, 97, {"quota_key": "ec2#L-VCPU#us-east-1", "alerted_level": "warning"})
    assert item["level"] == "critical" and len(outbox) == 1


def test_lambda_resets_alert_when_back_to_ok(handler):
    item, outbox, _ = _run(handler, 30, {"quota_key": "ec2#L-VCPU#us-east-1", "alerted_level": "critical"})
    assert item["alerted_level"] == "" and item["level"] == "ok"
    assert outbox == []


def test_lambda_failed_publish_does_not_mark_alerted(handler):
    item, outbox, marks = _run(handler, 99, publish_ok=False)
    assert item["alerted_level"] == ""
    assert marks == []


def test_lambda_alerts_disabled(handler):
    _, outbox, marks = _run(handler, 99, alerts_on=False)
    assert outbox == []
    assert marks == []


def test_load_previous_retries_unprocessed_then_fails(handler):
    db = MagicMock()
    db.batch_get_item.return_value = {"Responses": {}, "UnprocessedKeys": {"t": {"Keys": [1]}}}
    with patch.object(handler.time, "sleep"), pytest.raises(RuntimeError, match="unprocessed"):
        handler.load_previous(db, "111111111111", "us-east-1", ["a"])
    assert db.batch_get_item.call_count == 5


# --- templates and deploy wiring ----------------------------------------------------

def test_templates_carry_thresholds_and_alerts():
    from tests.unit.test_web_tier_isolation import _template
    lam = _template("05-lambda-quota-collector.yaml")
    env = next(r for r in lam["Resources"].values() if r.get("Type") == "AWS::Lambda::Function")["Properties"]["Environment"]["Variables"]
    for k in ("QUOTA_WARNING_PCT", "QUOTA_CRITICAL_PCT", "QUOTA_WATCH_PCT", "QUOTA_ALERTS_ENABLED", "ALERTS_TOPIC_ARN"):
        assert k in env
    assert lam["Parameters"]["QuotaWarningPct"]["Default"] == 80
    svc = _template("04-service.yaml")
    for d in (r for r in svc["Resources"].values() if r.get("Type") == "AWS::ECS::TaskDefinition"):
        names = {e["Name"] for c in d["Properties"]["ContainerDefinitions"] for e in c["Environment"]}
        assert {"QUOTA_WARNING_PCT", "QUOTA_CRITICAL_PCT", "QUOTA_WATCH_PCT"} <= names
    deploy = (REPO / "deploy" / "scripts" / "deploy.sh").read_text()
    assert deploy.count('"QuotaWarningPct=$(get_param_or QuotaWarningPct 80)"') == 3
    assert '"QuotaAlertsEnabled=$(get_param_or QuotaAlertsEnabled true)"' in deploy


# --- assessment scenarios (shared by the collector and QuotaAssessor) -------------------

@pytest.mark.parametrize("args, expected", [
    ((True, True, "enabled", "NotifyAndAdjust", "ec2", set()), "managed_auto_adjust"),
    ((True, False, "enabled", "NotifyAndAdjust", "ec2", set()), "managed_notify_only"),
    ((True, True, "already_enabled", "NotifyOnly", "ec2", set()), "managed_notify_only"),
    ((False, True, "enabled", "NotifyAndAdjust", "ec2", {"ec2"}), "unmanaged_in_use"),
    ((True, True, "disabled", "", "EC2", {"ec2"}), "unmanaged_in_use"),
    ((True, True, "", "", "ec2", {"lambda"}), "unmanaged_unused"),
    ((True, True, "", "", "ec2", None), "unmanaged_usage_unknown"),
])
def test_classify_quota(args, expected):
    assert qi.classify_quota(*args) == expected
    assert expected in qi.ASSESSMENT_SCENARIOS


def test_quota_assessor_delegates_to_classify_quota():
    from app.services.quota_assessor import QuotaAssessor
    assert QuotaAssessor.classify_quota(True, True, "enabled", "NotifyAndAdjust") == "managed_auto_adjust"
    assert QuotaAssessor.classify_quota(False, True, "enabled", "NotifyAndAdjust") == "unmanaged"
    session = MagicMock()
    session.client.return_value.get_paginator.return_value.paginate.return_value = [{"Quotas": [
        {"QuotaCode": "L-1", "QuotaName": "q", "Adjustable": True}]}]
    rows = QuotaAssessor(MagicMock())._assess_quotas(session, "ec2", "", "", services_with_usage=None)
    assert rows[0]["scenario"] == "unmanaged_usage_unknown"
