"""Read failures are "unknown", per-channel delivery, job idempotency and revoked access."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from app import create_app
from app.models.db_client import DynamoDBClient
from app.services import collection_state
from app.services.config_compliance_collector import ConfigComplianceCollector
from app.services.config_rule_evaluator import evaluate_am_compliance
from app.services.health_event_collector import HealthEventCollector
from app.services.notification_gate import MAX_DELIVERY_ATTEMPTS, channels_to_retry, event_version
from app.services.quota_assessor import QuotaAssessor
from app.services.quota_dispatcher import QuotaDispatcher
from app.services.support_level_detector import SupportLevelDetector
from app.services.unhappy_path_processor import UnhappyPathProcessor
from tests.unit.test_internal_api_auth import TestConfig, _make_session_cookie
from tests.unit.test_lambda_collector import handler  # noqa: F401  (fixture)
from tests.unit.test_notification_gate import _orch, _quota_event, _run_events
from tests.unit.test_web_tier_isolation import REPO

ACCOUNT = "123456789012"


def _err(code, message=""):
    return ClientError({"Error": {"Code": code, "Message": message}}, "Op")


def _summary():
    return {"events_collected": 0, "happy_path_count": 0, "unhappy_path_count": 0,
            "errors": [], "sns_published_count": 0, "sns_failed_count": 0}


def _db_with_table():
    db = DynamoDBClient.__new__(DynamoDBClient)
    table = MagicMock()
    db._table = lambda name: table
    return db, table


# --- 1. Read failures are "unknown", not business results ------------------------------

def test_support_level_unknown_on_access_denied_and_other_errors():
    session = MagicMock()
    session.client.return_value.describe_severity_levels.side_effect = _err("AccessDeniedException")
    assert SupportLevelDetector().detect_support_level(session) == "unknown"
    session.client.return_value.describe_severity_levels.side_effect = RuntimeError("timeout")
    assert SupportLevelDetector().detect_support_level(session) == "unknown"
    session.client.return_value.describe_severity_levels.side_effect = _err("SubscriptionRequiredException")
    assert SupportLevelDetector().detect_support_level(session) == "basic"


@pytest.mark.parametrize("error", ["AccessDeniedException: denied", "ReadTimeoutError: timed out"])
def test_failed_am_read_is_neither_compliant_nor_non_compliant(error):
    ctype, note = evaluate_am_compliance("UNKNOWN", "", "NotifyAndAdjust", error)
    assert ctype == "INSUFFICIENT_DATA" and "Could not read" in note
    assert ConfigComplianceCollector.determine_compliance_field(ctype) == "unknown"


def test_aggregate_compliance_unknown_when_a_region_is_unreadable():
    db = MagicMock()
    db.get_item.return_value = {"config_rule_expected_mode": "NotifyAndAdjust"}
    collector = ConfigComplianceCollector(db)
    session = MagicMock()
    ok, denied = MagicMock(), MagicMock()
    ok.get_auto_management_configuration.return_value = {"OptInStatus": "ENABLED", "OptInType": "NotifyAndAdjust"}
    denied.get_auto_management_configuration.side_effect = _err("AccessDeniedException")
    session.client.side_effect = lambda svc, region_name=None, **kw: ok if region_name == "us-east-1" else denied
    result = collector.collect_compliance_all_regions(ACCOUNT, session, ["us-east-1", "eu-west-1"])
    assert result["aggregate_compliance_status"] == "unknown"
    assert result["non_compliant_regions"] == []
    # Region rows are merged (coverage_* written by the collector survive).
    assert not [c for c in db.put_item.call_args_list if c.args[0] == "QuotaWardenRegionConfig"]
    assert db.merge_item.call_count == 2


def test_failed_region_discovery_keeps_last_known_regions():
    from tests.unit.test_orchestrator import _make_orchestrator
    orch, mocks = _make_orchestrator()
    orch._config.QUOTAWARDEN_REGIONS = ""
    orch._config.AWS_REGION = "us-east-1"
    mocks["db_client"].get_item.return_value = {"enabled_regions": "eu-west-1,us-east-1"}
    orch._update_account_config = MagicMock()
    session = MagicMock()
    session.client.return_value.describe_regions.side_effect = _err("UnauthorizedOperation")
    regions = orch._discover_regions(ACCOUNT, session)
    assert regions == ["eu-west-1", "us-east-1"]
    calls = [c.kwargs for c in orch._update_account_config.call_args_list]
    assert any(c.get("region_discovery_status") == "access_denied" for c in calls)
    assert not any("enabled_regions" in c for c in calls)  # stored list is not overwritten


def test_failed_usage_discovery_is_usage_unknown_not_unused():
    assessor = QuotaAssessor(MagicMock())
    session = MagicMock()
    cw = MagicMock()
    cw.get_paginator.return_value.paginate.side_effect = _err("AccessDenied")
    session.client.return_value = cw
    assert assessor._discover_services_with_usage(session) is None
    sq = MagicMock()
    sq.get_paginator.return_value.paginate.return_value = [{"Quotas": [
        {"QuotaCode": "L-1", "QuotaName": "q", "Adjustable": False}]}]
    session.client.return_value = sq
    rows = assessor._assess_quotas(session, "ec2", "DISABLED", "", services_with_usage=None)
    assert rows[0]["scenario"] == "unmanaged_usage_unknown"


# --- 2. Notification outcome per channel, retried, version identity kept -----------------

def test_claim_keeps_every_notified_version():
    db, table = _db_with_table()
    assert db.claim_notification("QuotaWardenRecords", {"k": 1}, "A") is True
    kw = table.update_item.call_args.kwargs
    assert "ADD notified_versions :vs" in kw["UpdateExpression"]
    assert "NOT contains(notified_versions, :v)" in kw["ConditionExpression"]
    assert kw["ExpressionAttributeValues"][":vs"] == {"A"}


def test_merge_item_never_writes_delivery_markers():
    db, table = _db_with_table()
    db.merge_item("QuotaWardenRecords", {"account_id": "1", "quota_key": "k"},
                  {"account_id": "1", "quota_key": "k", "path_status": "x", "notified_version": "v",
                   "delivery_sns": {"status": "delivered"}})
    kw = table.update_item.call_args.kwargs
    assert list(kw["ExpressionAttributeNames"].values()) == ["path_status"]
    table.put_item.assert_not_called()


def test_record_delivery_counts_attempts_per_version():
    db, table = _db_with_table()
    table.get_item.return_value = {"Item": {"delivery_sns": {"version": "v", "status": "failed", "attempts": 2}}}
    entry = db.record_delivery("QuotaWardenRecords", {"k": 1}, "sns", "v", "failed")
    assert entry["attempts"] == 3
    table.get_item.return_value = {"Item": {"delivery_sns": {"version": "old", "attempts": 4}}}
    assert db.record_delivery("QuotaWardenRecords", {"k": 1}, "sns", "v", "delivered")["attempts"] == 1


def test_channels_to_retry_only_failed_and_bounded():
    existing = {
        "delivery_sns": {"version": "v", "status": "failed", "attempts": 1},
        "delivery_slack": {"version": "v", "status": "delivered", "attempts": 1},
        "delivery_jira": {"version": "v", "status": "failed", "attempts": MAX_DELIVERY_ATTEMPTS},
    }
    assert channels_to_retry(existing, "v", ("sns", "slack", "jira")) == {"sns"}
    assert channels_to_retry(existing, "other", ("sns",)) == set()


def _route(orch, existing, claimed, record=None):
    ev = _quota_event()
    ev["last_updated_time"] = datetime.now(timezone.utc).isoformat()
    _run_events(orch, [ev], claimed=claimed)
    version = event_version(ev)
    orch._db_client.get_item.return_value = {k: dict(v, version=version) if isinstance(v, dict) else v
                                             for k, v in existing.items()}
    if record is not None:
        orch._unhappy_path_processor.process_event.return_value = record
    summary = _summary()
    orch._route_events(ACCOUNT, MagicMock(), summary)
    return summary


def test_failed_sns_for_same_version_is_retried():
    orch = _orch()
    _route(orch, {"delivery_sns": {"status": "failed", "attempts": 1}}, claimed=False)
    orch._publish_sns.assert_called_once()
    kw = orch._unhappy_path_processor.process_event.call_args.kwargs
    assert kw["channels"] == set()  # Slack and Jira did not fail
    orch._db_client.record_delivery.assert_called()
    assert orch._db_client.record_delivery.call_args.args[2:5][0] == "sns"


def test_failed_slack_is_retried_without_resending_sns():
    orch = _orch()
    _route(orch, {"delivery_slack": {"status": "failed", "attempts": 2},
                  "delivery_sns": {"status": "delivered", "attempts": 1}}, claimed=False)
    orch._publish_sns.assert_not_called()
    assert orch._unhappy_path_processor.process_event.call_args.kwargs["channels"] == {"slack"}


def test_processor_records_each_channel():
    db = MagicMock()
    db.get_item.return_value = None
    jira = MagicMock()
    jira.create_issue.return_value = "QUOT-1"
    proc = UnhappyPathProcessor(db, "https://hooks.slack.com/x", jira)
    proc._send_slack_notification = MagicMock(side_effect=RuntimeError("slack down"))
    proc.process_event(ACCOUNT, _quota_event(), "Acme", notify=True, notified_version="v1")
    outcomes = {c.args[2]: c.args[4] for c in db.record_delivery.call_args_list}
    assert outcomes == {"slack": "failed", "jira": "delivered"}
    db.put_item.assert_not_called()


# --- 3. Unidentified quotas never reach actionable SNS --------------------------------

def test_needs_investigation_is_not_published_to_sns():
    orch = _orch()
    summary = _route(orch, {}, claimed=True,
                     record={"path_status": "needs_investigation", "service_name": "x", "quota_name": "unidentified"})
    orch._publish_sns.assert_not_called()
    assert summary["needs_investigation_count"] == 1
    merged = orch._db_client.merge_item.call_args.args[2]
    assert merged["sns_delivery_status"] == "skipped_needs_investigation"


# --- 5. Health: every entity page, no invented quota -----------------------------------

def _health_session(entity_pages=None, entity_error=None):
    health = MagicMock()
    events = [{"arn": "arn:e1", "eventTypeCode": "AWS_SERVICEQUOTAS_THRESHOLD_BREACH",
               "region": "us-east-1", "statusCode": "open"}]

    def paginator(name):
        p = MagicMock()
        if name == "describe_events":
            p.paginate.return_value = [{"events": events}]
        elif entity_error:
            p.paginate.side_effect = entity_error
        else:
            p.paginate.return_value = entity_pages
        return p
    health.get_paginator.side_effect = paginator
    health.describe_event_details.return_value = {"successfulSet": []}
    session = MagicMock()
    session.client.return_value = health
    return session


def _entity(name):
    return {"entityValue": f"Service: ec2 | Quota Name: {name} | Utilization: 90%"}


def test_health_reads_every_entity_page():
    db = MagicMock()
    session = _health_session(entity_pages=[{"entities": [_entity("A")]}, {"entities": [_entity("B")]}])
    items = HealthEventCollector(db).collect_events(ACCOUNT, session)
    names = [e["quota_name"] for e in items[0]["affected_entities"]]
    assert names == ["A", "B"] and items[0]["entities_status"] == "ok"


def test_health_entity_failure_is_recorded_and_quota_stays_unconfirmed():
    db = MagicMock()
    items = HealthEventCollector(db).collect_events(ACCOUNT, _health_session(entity_error=_err("ThrottlingException")))
    assert items[0]["entities_status"] == "failed"
    details = HealthEventCollector.parse_event_details(
        dict(items[0], description="This event requires investigation"))
    assert details["parser_status"] == "needs_investigation"
    assert details["utilization_pct"] is None  # unknown, not a measured 0%


def test_entity_without_utilization_is_unknown():
    parsed = HealthEventCollector._parse_entity_value("Service: ec2 | Quota Name: X")
    assert parsed["utilization_pct"] is None


# --- 6. Job idempotency ----------------------------------------------------------------

def test_redelivered_completed_job_is_acknowledged(handler, monkeypatch):
    monkeypatch.setattr(handler, "_is_direct", lambda account_id: True)
    monkeypatch.setattr(handler, "REGION_ALLOWLIST", frozenset({"us-east-1"}))
    monkeypatch.setattr(handler, "read_region_row", lambda a, r: {})
    monkeypatch.setattr(handler, "job_already_done", lambda a, r, j, row=None: j == "job-1")
    monkeypatch.setattr(handler, "get_direct_session", MagicMock(side_effect=AssertionError("no creds")))
    event = {"Records": [{"body": json.dumps({"account_id": "111111111111", "region": "us-east-1",
                                              "job_id": "job-1"})}]}
    out = handler.handler(event, None)
    assert out["skipped"] == "duplicate"


def test_job_id_is_recorded_only_for_an_acknowledged_job(handler):
    """A job that is acknowledged (complete, or with recorded permanent
    or follow-up failures) records its id; one that raises does not."""
    from tests.unit.test_scan_coverage import _quota, _scan
    src = (REPO / "deploy" / "lambda" / "quota_collector" / "handler.py").read_text()
    assert "region_row=region_row, services=followup_services, attempt=attempt," in src
    calls = _scan(handler, {"ec2": [_quota("L-1216C47A")]})
    assert "coverage_job_id" not in {k[1:] for k in calls[0].kwargs["ExpressionAttributeValues"]}
    table = MagicMock()
    session = MagicMock()
    session.client.return_value.get_paginator.side_effect = RuntimeError("boom")
    with patch.object(handler, "boto3") as mb:
        mb.resource.return_value.Table.return_value = table
        with pytest.raises(RuntimeError, match="incomplete"):
            handler.collect_account_quotas(session, "111111111111", ["us-east-1"], job_id="j1")
    values = table.update_item.call_args.kwargs["ExpressionAttributeValues"]
    assert ":coverage_job_id" not in values and ":last_completed_at" not in values
    with patch.object(handler, "boto3") as mb:
        mb.resource.return_value.Table.return_value = table
        session = MagicMock()
        session.client.return_value.get_paginator.return_value.paginate.return_value = [
            {"Services": [{"ServiceCode": "s3"}], "Quotas": []}]
        handler.collect_account_quotas(session, "111111111111", ["us-east-1"], job_id="j2")
    assert table.update_item.call_args.kwargs["ExpressionAttributeValues"][":coverage_job_id"] == "j2"


def _dispatcher():
    class Cfg:
        AWS_REGION = "us-east-1"
        REGION_ALLOWLIST = frozenset({"us-east-1", "eu-west-1"})
        QUOTAWARDEN_COLLECT_COOLDOWN = 0
        DIRECT_ROLE_NAME_PREFIX = "QuotaWarden-Direct-"
    d = QuotaDispatcher(sqs_queue_url="https://sqs/q", db_client=MagicMock(), config=Cfg)
    # The account registry (ByStatus index) lists ACCOUNT as active.
    d._db_client.query_page.return_value = (
        [{"account_id": ACCOUNT, "status": "active",
          "role_arn": f"arn:aws:iam::{ACCOUNT}:role/QuotaWarden-Direct-Collector"}], None)
    d._sqs_client = MagicMock()
    d._sqs_client.get_queue_attributes.return_value = {"Attributes": {
        "ApproximateNumberOfMessages": "0", "ApproximateNumberOfMessagesNotVisible": "0"}}
    d._sqs_client.send_message_batch.side_effect = lambda **kw: {"Successful": [{"Id": e["Id"]} for e in kw["Entries"]]}
    d._accounts = [{"account_id": ACCOUNT}]
    regions = [{"account_id": ACCOUNT, "region": "us-east-1", "am_status": "enabled"},
               {"account_id": ACCOUNT, "region": "eu-west-1", "am_status": "enabled"}]
    d._db_client.scan_projected.side_effect = (
        lambda t, p, filter_expression=None: regions if t == "QuotaWardenRegionConfig" else d._accounts)
    d._db_client.update_item_conditional.return_value = True
    return d


def test_dispatcher_sends_one_job_id_per_pair():
    d = _dispatcher()
    d.dispatch_all_accounts()
    bodies = [json.loads(e["MessageBody"]) for e in d._sqs_client.send_message_batch.call_args.kwargs["Entries"]]
    assert len(bodies) == 2 and len({b["job_id"] for b in bodies}) == 2 and all(b["job_id"] for b in bodies)
    claimed = {c.args[1]["region"]: c.args[4][":j"]
               for c in d._db_client.update_item_conditional.call_args_list}
    assert claimed == {b["region"]: b["job_id"] for b in bodies}


# --- 7. Revoked or expired access ------------------------------------------------------

def test_denied_direct_role_is_access_missing(handler, monkeypatch):
    """A role that can't be assumed any more is acknowledged, not retried."""
    raw = json.dumps({ACCOUNT: {"role_arn": f"arn:aws:iam::{ACCOUNT}:role/QuotaWarden-Direct-Collector",
                                "external_id": "x" * 16}})
    from tests.unit.registry_fakes import patch_lambda_registry
    patch_lambda_registry(monkeypatch, handler, json.loads(raw))
    sts = MagicMock()
    sts.assume_role.side_effect = _err("AccessDenied")
    monkeypatch.setattr(handler.boto3, "client", lambda *a, **k: sts)
    with pytest.raises(handler.AccessMissingError, match="can't be assumed"):
        handler.get_direct_session(ACCOUNT)


def test_access_missing_job_is_acknowledged_not_retried(handler, monkeypatch):
    monkeypatch.setattr(handler, "_is_direct", lambda account_id: True)
    monkeypatch.setattr(handler, "REGION_ALLOWLIST", frozenset({"us-east-1"}))
    monkeypatch.setattr(handler, "get_direct_session", MagicMock(side_effect=handler.AccessMissingError("gone")))
    monkeypatch.setattr(handler, "_emit_metric", MagicMock())
    out = handler.handler({"Records": [{"body": json.dumps({"account_id": "111111111111", "region": "us-east-1"})}]}, None)
    assert out == {"statusCode": 200, "account_id": "111111111111", "region": "us-east-1",
                   "skipped": "access_missing", "records_collected": 0}


def test_dispatch_pauses_accounts_without_access():
    d = _dispatcher()
    d._accounts = [{"account_id": ACCOUNT, "access_status": "access_missing"}]
    result = d.dispatch_all_accounts()
    assert result.jobs_dispatched == 0
    d._sqs_client.send_message_batch.assert_not_called()


# --- 4. Partial work is reported as partial --------------------------------------------

def test_cycle_status_and_issues_are_recorded():
    db = MagicMock()
    collection_state.record_cycle_completed(db, "ecs_scheduler", {"discovery_succeeded": True},
                                            dispatched=False, status="partial", issues=["quota dispatch failed"])
    values = db.update_item.call_args.args[3]
    assert values[":st"] == "partial" and values[":is"] == ["quota dispatch failed"]
    assert values[":d"] is False


def test_scheduler_lease_is_conditional():
    db = MagicMock()
    db.update_item_conditional.return_value = True
    assert collection_state.acquire_lease(db, "task-a", 7200) is True
    cond = db.update_item_conditional.call_args.args[3]
    assert "lease_expires_at < :now" in cond and "lease_owner = :o" in cond


def test_scheduler_loop_uses_the_lease_for_every_run():
    src = (REPO / "dashboard" / "app" / "services" / "scheduler.py").read_text()
    assert src.count("_with_lease(_run_cycle") == 3 and "_with_lease(_catch_up_dispatch)" in src
    assert "QW_CYCLE_PARTIAL" in src


def test_scheduler_cycle_no_longer_assesses():
    """The assessment (and its partial handling) lives in the collector."""
    src = (REPO / "dashboard" / "app" / "services" / "quotawarden_orchestrator.py").read_text()
    assert "_maybe_run_assessment" not in src and "assess_account(" not in src


# --- 8 and 9. Assessment panel, filters, cache, export ---------------------------------

@pytest.fixture
def client():
    return create_app(TestConfig).test_client()


def _assessments():
    return [
        {"account_id": ACCOUNT, "service_name": "EC2", "quota_name": "=HYPERLINK(\"x\")", "quota_code": "L-1",
         "scenario": "unmanaged_unused", "is_adjustable": True, "has_usage_metric": False},
        {"account_id": ACCOUNT, "service_name": "S3", "quota_name": "Buckets", "quota_code": "L-2",
         "scenario": "managed_auto_adjust", "is_adjustable": True, "has_usage_metric": True},
        {"account_id": ACCOUNT, "service_name": "X", "quota_name": "Y", "quota_code": "L-3", "scenario": "future_kind"},
    ]


@pytest.fixture
def get_assessment(client, monkeypatch):
    from tests import fixtures_scale as fx
    with fx.scale_env(monkeypatch) as res:
        for i, row in enumerate(_assessments()):
            fx.put(res, "QuotaWardenAssessments", dict(row, quota_key=f"k{i}"))
        client.application.config["READ_MODEL"] = fx.read_model(res)

        def _get(url, scope=True):
            client.set_cookie("cognito_session", _make_session_cookie())
            with patch("app.api.quotawarden._account_in_scope", return_value=scope):
                return client.get(url)
        yield _get


def test_assessment_export_has_every_row_and_no_formulas(get_assessment):
    resp = get_assessment(f"/api/v1/quotawarden-internal/assessment/{ACCOUNT}/export")
    assert resp.status_code == 200 and resp.mimetype == "text/csv"
    lines = resp.get_data(as_text=True).strip().splitlines()
    assert len(lines) == 4  # header + every row, including the unknown scenario
    assert "'=HYPERLINK" in lines[1]
    resp = get_assessment(f"/api/v1/quotawarden-internal/assessment/{ACCOUNT}/export?scenario=unmanaged_unused")
    assert len(resp.get_data(as_text=True).strip().splitlines()) == 2
    assert get_assessment(f"/api/v1/quotawarden-internal/assessment/{ACCOUNT}/export",
                          scope=False).status_code == 404


def test_assessment_api_counts_every_scenario(get_assessment):
    data = get_assessment(f"/api/v1/quotawarden-internal/assessment/{ACCOUNT}").get_json()
    assert data["total_assessed"] == 3 and data["other"] == 1 and data["unmanaged_unused"] == 1


def test_overview_page_two_is_never_page_one(client, monkeypatch):
    """The next page of the quotas overview is a different slice, never a cached first page."""
    from tests import fixtures_scale as fx
    client.set_cookie("cognito_session", _make_session_cookie())
    with fx.seeded_model(monkeypatch, accounts=10) as model:
        client.application.config["READ_MODEL"] = model
        first = client.get("/api/v1/quotawarden-internal/quotas-overview?limit=20").get_json()
        second = client.get("/api/v1/quotawarden-internal/quotas-overview",
                            query_string={"limit": 20, "next": first["pagination"]["next"]}).get_json()

    def keys(d):
        return {(q["account_id"], q["region"], q["quota_code"]) for q in d["quotas"]}
    assert len(keys(first)) == len(keys(second)) == 20
    assert not keys(first) & keys(second)


# --- Discussion item: several direct role prefixes -------------------------------------

def test_several_direct_role_prefixes():
    from app.direct_role_mapping import DirectRoleMappingError, validate_entry
    arn = f"arn:aws:iam::{ACCOUNT}:role/Example-Quota-Role"
    assert validate_entry(ACCOUNT, arn, "x" * 16, "QuotaWarden-Direct-,Example-Quota-").account_id == ACCOUNT
    with pytest.raises(DirectRoleMappingError):
        validate_entry(ACCOUNT, arn, "x" * 16, "QuotaWarden-Direct-")
    lam = (REPO / "deploy" / "lambda" / "quota_collector" / "direct_role_mapping.py").read_text()
    assert lam == (REPO / "dashboard" / "app" / "direct_role_mapping.py").read_text()
