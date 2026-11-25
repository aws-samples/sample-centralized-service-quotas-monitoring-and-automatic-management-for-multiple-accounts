"""Exact VPC/IAM counts and the region gap check (graceful without role update)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from app.services import region_gap
from tests.unit.test_lambda_collector import handler  # noqa: F401  (fixture)
from tests.unit.test_web_tier_isolation import REPO

DENIED = ClientError({"Error": {"Code": "UnauthorizedOperation"}}, "DescribeVpcs")
IAM_DENIED = ClientError({"Error": {"Code": "AccessDenied"}}, "GetAccountSummary")


# --- Lambda: DirectCounter --------------------------------------------------------------

def _session(vpcs=None, iam=None):
    ec2 = MagicMock()
    if isinstance(vpcs, Exception):
        ec2.get_paginator.return_value.paginate.side_effect = vpcs
    else:
        ec2.get_paginator.return_value.paginate.return_value = [
            {"Vpcs": [{}] * (vpcs or 0)}, {"Vpcs": [{}]}]
    iam_client = MagicMock()
    if isinstance(iam, Exception):
        iam_client.get_account_summary.side_effect = iam
    else:
        iam_client.get_account_summary.return_value = {"SummaryMap": iam or {}}
    session = MagicMock()
    session.client.side_effect = lambda svc, **kw: {"ec2": ec2, "iam": iam_client}[svc]
    return session, ec2, iam_client


def test_counter_counts_vpcs_across_pages(handler):
    session, _, _ = _session(vpcs=3)
    c = handler.DirectCounter(session)
    assert c.count("vpc", "L-F678F1CE", "us-east-1") == Decimal("4")
    assert c.count("s3", "L-XYZ", "us-east-1") is None


def test_counter_reads_iam_summary_once(handler):
    session, _, iam = _session(iam={"Roles": 900, "Policies": 12})
    c = handler.DirectCounter(session)
    assert c.count("iam", "L-FE177D64", "us-east-1") == Decimal("900")
    assert c.count("iam", "L-E95E4862", "us-east-1") == Decimal("12")
    iam.get_account_summary.assert_called_once()


def test_counter_access_denied_means_role_update_not_failure(handler):
    session, _, _ = _session(vpcs=DENIED, iam=IAM_DENIED)
    c = handler.DirectCounter(session)
    assert c.count("vpc", "L-F678F1CE", "eu-west-1") is None
    assert c.count("iam", "L-FE177D64", "us-east-1") is None
    assert c.needs_role_update == {"ec2:DescribeVpcs", "iam:GetAccountSummary"}
    assert c.errors == []


def test_counter_other_error_is_recorded_not_raised(handler):
    session, _, _ = _session(vpcs=RuntimeError("boom"))
    c = handler.DirectCounter(session)
    assert c.count("vpc", "L-F678F1CE", "eu-west-1") is None
    assert c.needs_role_update == set() and c.errors


def _collect(handler, vpcs):
    vpc_quota = {"QuotaCode": "L-F678F1CE", "QuotaName": "VPCs per Region", "Value": 5,
                 "ServiceName": "Amazon VPC", "Adjustable": True}
    sq = MagicMock()
    sq.get_paginator.side_effect = lambda name: MagicMock(paginate=MagicMock(return_value=(
        [{"Services": [{"ServiceCode": "vpc"}]}] if name == "list_services" else [{"Quotas": [vpc_quota]}])))
    session, ec2, _ = _session(vpcs=vpcs)
    clients = {"service-quotas": sq, "cloudwatch": MagicMock(), "ec2": ec2}
    session.client.side_effect = lambda svc, **kw: clients[svc]
    resource = MagicMock()
    resource.batch_get_item.return_value = {
        "Responses": {handler.DYNAMO_TABLE_QUOTAS: []}, "UnprocessedKeys": {}}
    table = resource.Table.return_value
    writer = table.batch_writer.return_value.__enter__.return_value
    with patch.object(handler.boto3, "resource", return_value=resource), \
            patch.object(handler.boto3, "client", return_value=MagicMock()), \
            patch.object(handler, "QUOTA_ALERTS_ENABLED", False), \
            patch.object(handler, "_emit_metric"):
        handler.collect_account_quotas(session, "111111111111", ["us-east-1"])
    item = writer.put_item.call_args.kwargs["Item"]
    cov = [c for c in table.update_item.call_args_list if "region" in c.kwargs["Key"]][0]
    cov = {k[1:]: v for k, v in cov.kwargs["ExpressionAttributeValues"].items()}
    return item, cov


def test_lambda_uses_vpc_count_with_level(handler):
    item, cov = _collect(handler, vpcs=4)  # 5 VPCs of 5
    assert item["value"] == Decimal("5") and item["usage_source"] == "api"
    assert item["usage_statistic"] == "api_count" and item["usage_window_hours"] == 0
    assert item["level"] == "critical"
    assert cov["coverage_needs_role_update"] == []


def test_lambda_without_role_update_keeps_going(handler):
    item, cov = _collect(handler, vpcs=DENIED)
    assert item["level"] == "unknown" and item["usage_source"] == ""
    assert cov["coverage_needs_role_update"] == ["ec2:DescribeVpcs"]
    assert cov["coverage_errors"] == 0


def test_customer_roles_grant_count_and_cost_permissions():
    for name in ("customer-trusting-role-direct.yaml",):
        text = (REPO / "deploy" / "cloudformation" / name).read_text()
        block = text.split("Sid: QuotaUsageCounts", 1)[1].split("Outputs:", 1)[0]
        for action in ("ec2:DescribeVpcs", "iam:GetAccountSummary", "ce:GetCostAndUsage"):
            assert action in block, (name, action)


# --- Region gap ------------------------------------------------------------------------

def _ce(pages):
    ce = MagicMock()
    ce.get_cost_and_usage.side_effect = pages
    session = MagicMock()
    session.client.return_value = ce
    return session, ce


def _group(region, amount):
    return {"Keys": [region], "Metrics": {"UnblendedCost": {"Amount": str(amount)}}}


def test_region_gap_finds_unscanned_spend_across_pages():
    session, ce = _ce([
        {"ResultsByTime": [{"Groups": [_group("us-east-1", 500), _group("global", 99),
                                       _group("ap-south-1", 0.4)]}], "NextPageToken": "t"},
        {"ResultsByTime": [{"Groups": [_group("eu-central-1", 12.345), _group("NoRegion", 3)]},
                           {"Groups": [_group("eu-central-1", 1)]}]},
    ])
    out = region_gap.check_region_gap(session, "123456789012", {"us-east-1"}, date(2026, 9, 2))
    assert out == {"status": "gap", "regions": [{"region": "eu-central-1", "cost_usd": "13.35"}], "reason": ""}
    first = ce.get_cost_and_usage.call_args_list[0].kwargs
    assert first["TimePeriod"] == {"Start": "2026-08-03", "End": "2026-09-02"}
    assert first["Filter"] == {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": ["123456789012"]}}
    assert ce.get_cost_and_usage.call_args_list[1].kwargs["NextPageToken"] == "t"


def test_region_gap_ok_when_all_spend_is_scanned():
    session, _ = _ce([{"ResultsByTime": [{"Groups": [_group("us-east-1", 5)]}]}])
    assert region_gap.check_region_gap(session, "1", {"us-east-1"})["status"] == "ok"


@pytest.mark.parametrize("code,message,status", [
    ("AccessDeniedException", "not authorized", "needs_role_update"),
    ("AccessDeniedException", "User not enabled for cost explorer access", "unavailable"),
    ("DataUnavailableException", "", "unavailable"),
])
def test_region_gap_errors_are_soft(code, message, status):
    session, _ = _ce(ClientError({"Error": {"Code": code, "Message": message}}, "GetCostAndUsage"))
    out = region_gap.check_region_gap(session, "1", set())
    assert out["status"] == status and out["regions"] == []


# --- Orchestrator wiring ---------------------------------------------------------------

def _orch(existing, enabled=True):
    from app.services.quotawarden_orchestrator import QuotaWardenOrchestrator
    o = QuotaWardenOrchestrator.__new__(QuotaWardenOrchestrator)
    o._config = SimpleNamespace(QUOTAWARDEN_REGION_GAP_CHECK=enabled)
    o._db_client = MagicMock()
    o._db_client.get_item.return_value = existing
    o._update_account_config = MagicMock()
    return o


RESULTS = [{"region": "us-east-1", "am_status": "enabled"},
           {"region": "eu-west-1", "am_status": "not_opted_in"}]


def test_orchestrator_stores_gap_and_passes_scanned_regions():
    o = _orch({"account_id": "1"})
    gap = {"status": "gap", "regions": [{"region": "eu-west-2", "cost_usd": "9.00"}], "reason": ""}
    with patch("app.services.region_gap.check_region_gap", return_value=gap) as check:
        o._maybe_check_region_gap("1", MagicMock(), RESULTS)
    assert check.call_args.args[2] == {"us-east-1"}
    fields = o._update_account_config.call_args.kwargs
    assert fields["region_gap_status"] == "gap" and fields["region_gap_regions"] == gap["regions"]
    assert fields["region_gap_checked_at"]


def test_orchestrator_checks_at_most_weekly_and_can_be_disabled():
    # The default interval is 7 days, so a check 6 days ago is recent.
    recent = (datetime.now(timezone.utc) - timedelta(days=6)).isoformat()
    with patch("app.services.region_gap.check_region_gap") as check:
        _orch({"region_gap_checked_at": recent})._maybe_check_region_gap("1", MagicMock(), RESULTS)
        _orch({}, enabled=False)._maybe_check_region_gap("1", MagicMock(), RESULTS)
    check.assert_not_called()


def test_orchestrator_never_raises():
    o = _orch({})
    with patch("app.services.region_gap.check_region_gap", side_effect=RuntimeError("x")):
        o._maybe_check_region_gap("1", MagicMock(), RESULTS)
    o._update_account_config.assert_not_called()


def test_gap_fields_trigger_account_config_write():
    src = (REPO / "dashboard" / "app" / "services" / "quotawarden_orchestrator.py").read_text()
    account_writer = src.split("def _update_account_config", 1)[1]
    change_fields = account_writer.split("change_fields=[", 1)[1].split("]", 1)[0]
    for f in ("region_gap_status", "region_gap_regions", "region_gap_checked_at"):
        assert f'"{f}"' in change_fields
