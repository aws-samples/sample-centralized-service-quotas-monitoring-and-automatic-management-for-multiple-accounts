"""Per-region scan coverage and the key-quota check."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from app import create_app
from tests.unit.test_internal_api_auth import TestConfig, _make_session_cookie
from tests.unit.test_lambda_collector import handler  # noqa: F401  (fixture)
from tests.unit.test_web_tier_isolation import REPO

ACCOUNT = "123456789012"


# --- Lambda ---------------------------------------------------------------------------

def _scan(handler, quotas_by_service, update_error=None):
    def paginator(name):
        def paginate(**kw):
            if name == "list_services":
                return [{"Services": [{"ServiceCode": s} for s in quotas_by_service]}]
            return [{"Quotas": quotas_by_service.get(kw.get("ServiceCode"), [])}]
        return MagicMock(paginate=MagicMock(side_effect=paginate))

    sq = MagicMock()
    sq.get_paginator.side_effect = paginator
    cw = MagicMock()
    cw.get_metric_data.return_value = {"MetricDataResults": []}
    session = MagicMock()
    session.client.side_effect = lambda svc, **kw: sq if svc == "service-quotas" else cw
    resource = MagicMock()
    resource.batch_get_item.return_value = {
        "Responses": {handler.DYNAMO_TABLE_QUOTAS: []}, "UnprocessedKeys": {}}
    table = resource.Table.return_value
    if update_error:
        table.update_item.side_effect = update_error
    with patch.object(handler.boto3, "resource", return_value=resource), \
            patch.object(handler.boto3, "client", return_value=MagicMock()), \
            patch.object(handler, "_emit_metric"):
        handler.collect_account_quotas(session, "111111111111", ["us-east-1"])
    calls = [c for c in table.update_item.call_args_list if "region" in c.kwargs["Key"]]
    return calls


def _values(call):
    return {k[1:]: v for k, v in call.kwargs["ExpressionAttributeValues"].items()}


def _quota(code, name="q"):
    return {"QuotaCode": code, "QuotaName": name, "Value": 10, "ServiceName": "svc"}


def test_coverage_complete_when_key_quotas_present(handler):
    calls = _scan(handler, {"ec2": [_quota("L-1216C47A")], "s3": [_quota("L-XYZ")]})
    assert len(calls) == 1
    call = calls[0]
    assert call.kwargs["Key"] == {"account_id": "111111111111", "region": "us-east-1"}
    assert call.kwargs["ConditionExpression"] == "attribute_exists(account_id)"
    v = _values(call)
    assert v["coverage_status"] == "complete"
    assert v["coverage_services_discovered"] == 2
    assert v["coverage_quotas_collected"] == 2
    assert v["coverage_missing_key_quotas"] == []
    assert v["coverage_window_hours"] == handler.USAGE_LOOKBACK_HOURS
    # Only coverage_* and the completion fields are written (the IAM
    # condition allows nothing else).
    assert all(k.startswith("coverage_") or k == "last_completed_at" for k in v)
    assert call.kwargs["UpdateExpression"].endswith(" REMOVE in_flight_until")


def test_missing_key_quota_marks_region_incomplete(handler):
    # VPC service discovered but VPCs-per-Region not returned.
    calls = _scan(handler, {"ec2": [_quota("L-1216C47A")], "vpc": [_quota("L-OTHER")]})
    v = _values(calls[0])
    assert v["coverage_status"] == "incomplete"
    assert v["coverage_missing_key_quotas"] == ["VPCs per Region"]


def test_key_quota_for_undiscovered_service_is_not_missing(handler):
    calls = _scan(handler, {"s3": [_quota("L-XYZ")]})
    assert _values(calls[0])["coverage_missing_key_quotas"] == []


def test_coverage_write_failure_never_fails_the_job(handler):
    removed = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
    _scan(handler, {"ec2": [_quota("L-1216C47A")]}, update_error=removed)
    _scan(handler, {"ec2": [_quota("L-1216C47A")]}, update_error=Exception("ddb down"))


def test_iam_limits_coverage_write_to_coverage_fields():
    text = (REPO / "deploy" / "cloudformation" / "templates" / "05-lambda-quota-collector.yaml").read_text()
    block = text.split("Sid: WriteRegionCoverage", 1)[1].split("- !If", 1)[0]
    assert "Action: dynamodb:UpdateItem" in block
    assert "ForAllValues:StringLike" in block and "- coverage_*" in block
    read_block = text.split("Sid: ReadRegionConfig", 1)[1].split("Sid: WriteRegionCoverage", 1)[0]
    assert "UpdateItem" not in read_block and "PutItem" not in read_block


# --- API ------------------------------------------------------------------------------

@pytest.fixture
def client():
    return create_app(TestConfig).test_client()


def _region(region, **cov):
    row = {"account_id": ACCOUNT, "region": region, "am_status": "enabled"}
    row.update(cov)
    return row


@pytest.fixture
def coverage_api(client, monkeypatch):
    """GET coverage for ACCOUNT (the only registered account) over the given rows."""
    from tests import fixtures_scale as fx
    with fx.scale_env(monkeypatch) as res:
        fx.register(res, ACCOUNT)

        def _get(rows, accounts=()):
            for table in ("QuotaWardenRegionConfig", "QuotaWardenAccountConfig"):
                t = res.Table(fx.PREFIX + table)
                for item in t.scan()["Items"]:  # test setup only
                    t.delete_item(Key={k: item[k] for k in (("account_id", "region") if "Region" in table
                                                             else ("account_id",))})
            fx.put(res, "QuotaWardenRegionConfig", *rows)
            fx.put(res, "QuotaWardenAccountConfig", *accounts)
            # No region allowlist: each account's region rows are read with a Query.
            client.application.config["READ_MODEL"] = fx.read_model(res, region_allowlist=())
            client.set_cookie("cognito_session", _make_session_cookie())
            resp = client.get("/api/v1/quotawarden-internal/coverage")
            assert resp.status_code == 200, resp.get_data(as_text=True)
            return resp.get_json()
        yield _get


def test_coverage_api_lists_incomplete_first(coverage_api):
    rows = [
        _region("eu-west-1", coverage_updated_at="t", coverage_status="complete",
                coverage_services_discovered=10, coverage_services_succeeded=10),
        _region("us-east-1", coverage_updated_at="t", coverage_status="incomplete",
                coverage_errors=1, coverage_first_error="ec2: AccessDenied",
                coverage_missing_key_quotas=["VPCs per Region"]),
        _region("ap-south-1"),  # never scanned
        _region("me-south-1", am_status="not_opted_in"),  # opt-in region, not counted
        {"account_id": "999999999999", "region": "us-east-1", "coverage_updated_at": "t",
         "coverage_status": "incomplete"},  # out of scope
        {"account_id": "_meta", "region": "x", "coverage_updated_at": "t"},
    ]
    data = coverage_api(rows)
    assert [a["account_id"] for a in data["accounts"]] == [ACCOUNT]
    account = data["accounts"][0]
    first = account["regions"][0]
    assert first["region"] == "us-east-1" and first["status"] == "incomplete"
    assert first["missing_key_quotas"] == ["VPCs per Region"]
    assert first["first_error"] == "ec2: AccessDenied"
    assert account["regions"][1]["services_succeeded"] == 10
    assert [r["region"] for r in account["regions"]] == ["us-east-1", "eu-west-1"]
    assert account["not_scanned"] == ["ap-south-1"]
    assert data["summary"]["accounts"] == 1


def test_coverage_api_requires_session(client):
    resp = client.get("/api/v1/quotawarden-internal/coverage")
    assert resp.status_code in (401, 302, 403)


def test_coverage_api_reports_region_gap_and_role_updates(coverage_api):
    rows = [_region("us-east-1", coverage_updated_at="t", coverage_status="complete",
                    coverage_needs_role_update=["ec2:DescribeVpcs"])]
    accounts = [
        {"account_id": ACCOUNT, "region_gap_status": "gap", "region_gap_checked_at": "t",
         "region_gap_regions": [{"region": "eu-central-1", "cost_usd": "13.35"}]},
        {"account_id": "999999999999", "region_gap_status": "gap"},  # out of scope
    ]
    data = coverage_api(rows, accounts)
    assert data["summary"]["accounts_with_region_gap"] == 1
    account = data["accounts"][0]
    assert account["region_gap"]["regions"] == [{"region": "eu-central-1", "cost_usd": "13.35"}]
    assert account["role_updates"] == ["ec2:DescribeVpcs"]
    # Cost Explorer denied adds its permission to the same account.
    accounts[0] = {"account_id": ACCOUNT, "region_gap_status": "needs_role_update"}
    data = coverage_api(rows, accounts)
    assert data["accounts"][0]["role_updates"] == ["ce:GetCostAndUsage", "ec2:DescribeVpcs"]
    assert data["summary"]["accounts_need_role_update"] == 1


# --- Drill-down behind each summary card ------------------------------------

def test_coverage_api_lists_regions_not_scanned_yet(coverage_api):
    rows = [
        _region("eu-west-1", coverage_updated_at="t", coverage_status="complete"),
        _region("us-west-2"),
        _region("ap-south-1"),
        _region("me-south-1", am_status="not_opted_in"),  # opt-in region, not counted
        {"account_id": "999999999999", "region": "us-east-1"},  # out of scope
    ]
    data = coverage_api(rows)
    assert [a["account_id"] for a in data["accounts"]] == [ACCOUNT]
    assert data["accounts"][0]["not_scanned"] == ["ap-south-1", "us-west-2"]


def test_collector_records_failed_services_with_reason(handler):
    from botocore.exceptions import ClientError as _CE
    sq = MagicMock()

    def _paginator(name):
        if name == "list_services":
            return MagicMock(paginate=MagicMock(return_value=[{"Services": [
                {"ServiceCode": "ec2"}, {"ServiceCode": "sagemaker"}, {"ServiceCode": "lambda"}]}]))
        def _pages(ServiceCode):
            if ServiceCode == "ec2":
                raise _CE({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "ListServiceQuotas")
            if ServiceCode == "sagemaker":
                raise _CE({"Error": {"Code": "ValidationException", "Message": "bad"}}, "ListServiceQuotas")
            return [{"Quotas": [_quota("L-B99A9384")]}]
        return MagicMock(paginate=MagicMock(side_effect=_pages))
    sq.get_paginator.side_effect = _paginator
    cw = MagicMock()
    session = MagicMock()
    session.client.side_effect = lambda svc, **kw: sq if svc == "service-quotas" else cw
    table = MagicMock()
    with patch.object(handler, "boto3") as mb:
        mb.resource.return_value.Table.return_value = table
        # Permanent failures are recorded and the job is acknowledged.
        handler.collect_account_quotas(session, "111111111111", ["us-east-1"])
    values = table.update_item.call_args.kwargs["ExpressionAttributeValues"]
    assert values[":coverage_status"] == "incomplete"
    assert values[":coverage_failed_services"] == ["ec2: AccessDenied", "sagemaker: ValidationException"]
    assert values[":coverage_failed_services_total"] == 2


def test_failed_services_are_capped(handler):
    assert handler.FAILED_SERVICES_KEPT == 20


def test_coverage_api_returns_failed_services(coverage_api):
    rows = [_region("us-east-1", coverage_updated_at="t", coverage_status="incomplete", coverage_errors=2,
                    coverage_failed_services=["ec2: AccessDenied", "sagemaker: throttled"],
                    coverage_failed_services_total=2)]
    region = coverage_api(rows)["accounts"][0]["regions"][0]
    assert region["failed_services"] == ["ec2: AccessDenied", "sagemaker: throttled"]
    assert region["failed_services_total"] == 2


def test_dashboard_has_a_favicon():
    html = (REPO / "dashboard" / "app" / "templates" / "quotawarden_dashboard.html").read_text()
    assert '<link rel="icon" type="image/svg+xml" href="{{ request.script_root }}/static/favicon.svg">' in html
    svg = (REPO / "dashboard" / "app" / "static" / "favicon.svg").read_text()
    assert svg.startswith("<svg") and "<script" not in svg


def test_favicon_is_served_as_svg(client):
    client.set_cookie("cognito_session", _make_session_cookie())
    resp = client.get("/static/favicon.svg")
    assert resp.status_code == 200
    assert resp.mimetype == "image/svg+xml"
