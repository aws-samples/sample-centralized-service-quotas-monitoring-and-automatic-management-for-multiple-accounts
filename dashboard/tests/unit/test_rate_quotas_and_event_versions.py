"""Rate quotas, event versions, dispatch skips, stale claims and web-role writes."""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock, patch

from tests.unit.test_collector_usage_metrics import _session
from tests.unit.test_lambda_collector import handler, list_usage_metrics  # noqa: F401  (fixture)


# --- rate quotas (SES sending rate showed 13,332%) -----------------------------

SES_METRIC = {"MetricNamespace": "AWS/SES", "MetricName": "Send",
              "MetricDimensions": {}, "MetricStatisticRecommendation": "Sum"}


def test_period_seconds(handler):
    assert handler.quota_period_seconds({"Period": {"PeriodValue": 1, "PeriodUnit": "SECOND"}}) == 1
    assert handler.quota_period_seconds({"Period": {"PeriodValue": 5, "PeriodUnit": "MINUTE"}}) == 300
    assert handler.quota_period_seconds({}) is None
    assert handler.quota_period_seconds({"Period": {"PeriodValue": 1, "PeriodUnit": "FORTNIGHT"}}) is None


def test_only_matching_period_is_comparable(handler):
    assert handler.usage_comparable({})
    assert handler.usage_comparable({"Period": {"PeriodValue": 1, "PeriodUnit": "HOUR"}})
    assert not handler.usage_comparable({"Period": {"PeriodValue": 1, "PeriodUnit": "SECOND"}})
    assert not handler.usage_comparable({"Period": {"PeriodValue": 1, "PeriodUnit": "DAY"}})


def _collect(handler, quotas, cw, previous_rows=None):
    table = MagicMock()
    writer = table.batch_writer.return_value.__enter__.return_value
    with patch.object(handler, "boto3") as mb, \
            patch.object(handler, "load_previous", return_value=previous_rows or {}):
        mb.resource.return_value.Table.return_value = table
        handler.collect_account_quotas(_session(quotas, cw), "111111111111", ["us-east-1"])
    return {c.kwargs["Item"]["quota_key"].split("#")[1]: c.kwargs["Item"]
            for c in writer.put_item.call_args_list}


def test_ses_sending_rate_is_not_rated_or_queried(handler):
    quotas = [{"QuotaCode": "L-804C8AE8", "QuotaName": "Sending rate", "Value": 37,
               "UsageMetric": SES_METRIC, "Period": {"PeriodValue": 1, "PeriodUnit": "SECOND"}}]
    cw = MagicMock()
    list_usage_metrics(cw, quotas)
    stale = {"ec2#L-804C8AE8": {"history": [{"d": "2026-10-25", "v": Decimal("4933")}],
                                          "alerted_level": "critical"}}
    items = _collect(handler, quotas, cw, stale)

    cw.get_metric_data.assert_not_called()
    cw.get_metric_statistics.assert_not_called()
    item = items["L-804C8AE8"]
    assert item["level"] == "unknown"
    assert item["usage_note"] == "rate_quota"
    assert item["usage_period_seconds"] == Decimal("1")
    assert "utilization_pct" not in item and "history" not in item and "days_to_breach" not in item


def test_rate_row_in_api_has_no_level_or_recommendation():
    from app.api.quotawarden import _insight_row
    from app.quota_insights import DEFAULT_THRESHOLDS
    row = _insight_row("111111111111", {
        "quota_key": "ses#L-804C8AE8#us-east-1", "service_code": "ses", "value": 4933,
        "limit": 37, "usage_note": "rate_quota", "usage_period_seconds": 1,
        "days_to_breach": 0,
    }, DEFAULT_THRESHOLDS)
    assert row["level"] == "unknown"
    assert row["utilization_pct"] == 0.0
    assert row["recommendation"] is None
    assert row["usage_note"] == "rate_quota"


def test_hourly_quota_still_rated(handler):
    quotas = [{"QuotaCode": "L-HOUR", "QuotaName": "Per hour", "Value": 100,
               "UsageMetric": SES_METRIC, "Period": {"PeriodValue": 1, "PeriodUnit": "HOUR"}}]
    cw = MagicMock()
    list_usage_metrics(cw, quotas)
    cw.get_metric_data.return_value = {"MetricDataResults": [
        {"Id": "q0", "Values": [90.0], "StatusCode": "Complete"}]}
    items = _collect(handler, quotas, cw)
    assert items["L-HOUR"]["level"] == "warning"
    assert "usage_note" not in items["L-HOUR"]


# --- a new event version is notified, not marked delivered --------------------

from tests.unit.test_unhappy_path_processor import _make_event, _make_processor  # noqa: E402


def _existing(version="v1"):
    return {"slack_message_ts": "1700.1", "jira_ticket_key": "QUOT-1",
            "delivery_slack": {"version": version, "status": "delivered"},
            "delivery_jira": {"version": version, "status": "delivered"}}


def test_new_version_posts_slack_and_comments_on_existing_ticket():
    proc, db, jira = _make_processor(existing_record=_existing("v1"))
    jira.add_comment.return_value = True
    with patch.object(proc, "_send_slack_notification", return_value="1800.2") as slack:
        record = proc.process_event("111111111111", _make_event(), "Cust", notified_version="v2")
    slack.assert_called_once()
    jira.create_issue.assert_not_called()
    assert jira.add_comment.call_args.args[0] == "QUOT-1"
    assert record["jira_ticket_key"] == "QUOT-1"
    assert record["slack_message_ts"] == "1800.2"
    assert record["notification_status"] == "delivered"


def test_same_version_already_delivered_is_not_resent():
    proc, db, jira = _make_processor(existing_record=_existing("v2"))
    with patch.object(proc, "_send_slack_notification") as slack:
        proc.process_event("111111111111", _make_event(), "Cust", notified_version="v2")
    slack.assert_not_called()
    jira.create_issue.assert_not_called()
    jira.add_comment.assert_not_called()


def test_failed_comment_is_failed_not_delivered():
    proc, db, jira = _make_processor(existing_record=_existing("v1"))
    jira.add_comment.return_value = False
    with patch.object(proc, "_send_slack_notification", return_value="1800.2"):
        record = proc.process_event("111111111111", _make_event(), "Cust", notified_version="v2")
    statuses = {c.args[2]: c.args[4] for c in db.record_delivery.call_args_list}
    assert statuses == {"slack": "delivered", "jira": "failed"}
    assert record["jira_ticket_key"] == "QUOT-1"  # the ticket link is kept


# --- one account with no collectible region no longer stops all dispatch -----

import json  # noqa: E402

from tests.unit.test_direct_role_mapping import (  # noqa: E402
    ACCT, TestDispatcherStaleAccountSkip, dispatcher_db, sent_bodies,
)


def test_bad_account_is_skipped_others_dispatched(monkeypatch):
    other = "666677778888"
    db = dispatcher_db({
        ACCT: [{"region": "us-east-1", "am_status": "enabled"}],
        other: [{"region": "us-east-1", "am_status": "error"}] * 17,
    })
    t = TestDispatcherStaleAccountSkip()
    t._monkeypatch = monkeypatch
    d = t._dispatcher(db, extra_accounts=(other,))
    res = d.dispatch_all_accounts(source="test")
    assert {b["account_id"] for b in sent_bodies(d)} == {ACCT}
    assert res.accounts_dispatched == 1
    assert len(res.skipped_accounts) == 1 and other in res.skipped_accounts[0]


def test_am_disabled_outside_quotawarden_is_still_collected():
    from app.services.quota_dispatcher import QuotaDispatcher
    assert "disabled_outside_quotawarden" in QuotaDispatcher._COLLECTIBLE_REGION_STATUSES


# --- interrupted claims -------------------------------------------------------

from datetime import datetime, timedelta, timezone  # noqa: E402

from app.services.notification_gate import CLAIM_TIMEOUT_SECONDS, channels_to_retry  # noqa: E402


def test_stale_claim_without_result_is_retried():
    now = datetime(2026, 11, 2, 12, tzinfo=timezone.utc)
    claimed = (now - timedelta(seconds=CLAIM_TIMEOUT_SECONDS + 1)).isoformat()
    existing = {"notified_version": "v2", "notified_at": claimed,
                "delivery_slack": {"version": "v1", "status": "delivered"}}
    assert channels_to_retry(existing, "v2", ("sns", "slack", "jira"), now=now) == {"sns", "slack", "jira"}


def test_recent_claim_is_left_alone():
    now = datetime(2026, 11, 2, 12, tzinfo=timezone.utc)
    existing = {"notified_version": "v2", "notified_at": (now - timedelta(minutes=1)).isoformat()}
    assert channels_to_retry(existing, "v2", ("sns", "slack"), now=now) == set()


def test_claim_without_timestamp_keeps_old_behaviour():
    assert channels_to_retry({"notified_version": "v2"}, "v2", ("sns",)) == set()


# --- web role writes only the two config tables ------------------------------

from pathlib import Path  # noqa: E402

from tests.unit.cfn_yaml import load_cfn  # noqa: E402

_REPO = Path(__file__).resolve().parents[3]


def test_web_role_cannot_write_scope_table():
    t = load_cfn((_REPO / "deploy/cloudformation/templates/03-iam.yaml").read_text())
    stmts = [st for pol in t["Resources"]["WebTaskRole"]["Properties"]["Policies"]
             for st in pol["PolicyDocument"]["Statement"]]
    writes = [st for st in stmts if st["Effect"] == "Allow"
              and {"dynamodb:PutItem", "dynamodb:UpdateItem"} & set(st["Action"])]
    resources = [r for st in writes for r in st["Resource"]]
    # AmRequests (queued requests), Sessions and QuotaWardenRecords (Admin
    # Resolve / Reopen) are the only other tables the web tier writes.
    assert resources and all(r.endswith(("-QuotaWardenAccountConfig", "-QuotaWardenRegionConfig",
                                         "-AmRequests", "-Sessions", "-QuotaWardenRecords"))
                             for r in resources)


# --- no AM attempt in the home region when the allowlist has no overlap -------

def test_no_home_region_fallback():
    from tests.unit.test_health_event_wording import _orch
    orch = _orch()
    orch._config.QUOTAWARDEN_REGIONS = ""
    orch._config.REGION_ALLOWLIST = frozenset({"eu-west-1"})
    orch._config.AWS_REGION = "us-east-1"
    session = MagicMock()
    session.client.return_value.describe_regions.return_value = {
        "Regions": [{"RegionName": "us-east-1", "OptInStatus": "opt-in-not-required"}]}
    orch._db_client.get_item.return_value = {}
    assert orch._discover_regions("111111111111", session) == []


def test_gauge_with_reporting_period_is_still_rated(handler):
    """Live check: AWS/Usage ResourceCount quotas carry a 5-minute period."""
    q = {"Period": {"PeriodValue": 5, "PeriodUnit": "MINUTE"}}
    gauge = handler.usage_query_spec("ec2", {"MetricNamespace": "AWS/Usage", "MetricName": "ResourceCount",
                                             "MetricDimensions": {"Type": "Resource", "Resource": "rt"},
                                             "MetricStatisticRecommendation": "Maximum"})
    assert handler.usage_comparable(q, gauge)
    rate = handler.usage_query_spec("ses", SES_METRIC)
    assert not handler.usage_comparable({"Period": {"PeriodValue": 1, "PeriodUnit": "SECOND"}}, rate)


# --- Adoption tracking: the uksb code is in exactly one template ------------------

def test_tracking_code_in_exactly_one_template():
    templates = list((_REPO / "deploy/cloudformation").rglob("*.yaml"))
    with_code = [t.name for t in templates if "uksb-8hl48rcn3c" in t.read_text()]
    # Only the tracking stack carries the code, so installations whose
    # service stack predates the code are counted after an upgrade too.
    assert with_code == ["09-tracking.yaml"]
    tracking = (_REPO / "deploy/cloudformation/templates/09-tracking.yaml").read_text()
    assert "(uksb-8hl48rcn3c)(tag:public)" in tracking.split("Resources:")[0]
    assert "AWS::CloudFormation::WaitConditionHandle" in tracking
    assert "AWS::IAM::" not in tracking
    service = (_REPO / "deploy/cloudformation/templates/04-service.yaml").read_text()
    assert "uksb-8hl48rcn3c" not in service
    assert "tag:internal" not in service


def test_deploy_creates_tracking_stack_once_with_opt_out():
    script = (_REPO / "deploy/scripts/deploy.sh").read_text()
    step = script[script.index('TRACKING_STACK="${STACK_PREFIX}-tracking"'):script.index("Deployment complete!")]
    # Existence check comes before the create, and an existing stack is left alone.
    assert step.index('describe-stacks --stack-name "${TRACKING_STACK}"') < step.index("09-tracking.yaml")
    assert "left unchanged" in step
    # Opt-out key, default true, checked before creating.
    assert 'has("AdoptionTracking")' in step and 'else "true"' in step
    assert step.index('"${ADOPTION_TRACKING}" == "false"') < step.index("09-tracking.yaml")
    # A failed create only warns.
    assert "WARNING: could not create" in step
    assert "exit 1" not in step
    destroy = (_REPO / "deploy/scripts/destroy.sh").read_text()
    assert 'delete_stack "${STACK_PREFIX}-tracking"' in destroy
