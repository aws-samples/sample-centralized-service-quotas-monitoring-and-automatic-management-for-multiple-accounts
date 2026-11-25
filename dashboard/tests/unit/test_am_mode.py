"""Configurable Automatic Management mode."""
from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from app.services import am_policy
from app.services.config_rule_evaluator import evaluate_am_compliance
from tests.unit.test_orchestrator import _make_orchestrator

ACCT = "111111111111"


def _not_configured():
    return ClientError({"Error": {"Code": "NoSuchResourceException", "Message": "x"}},
                       "GetAutoManagementConfiguration")


def _region(orch, mocks, am, region_config=None, mode=None):
    session = MagicMock()
    sq = MagicMock()
    session.client.return_value = sq
    if am is None:
        sq.get_auto_management_configuration.side_effect = _not_configured()
    else:
        sq.get_auto_management_configuration.return_value = {"OptInStatus": "ENABLED", "OptInType": am}
    mocks["db_client"].get_item.return_value = region_config
    return orch._process_region(ACCT, session, "us-east-1", mode), sq


def test_policy_helpers(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    assert am_policy.effective_mode(None) == "notify_and_adjust"
    assert am_policy.effective_mode("notify_only") == "notify_only"
    assert am_policy.effective_mode("bogus") == "notify_and_adjust"
    assert am_policy.auto_changes_blocked("observe")
    assert am_policy.auto_changes_blocked("notify_only") is None
    assert am_policy.expected_opt_in_type("observe") == ""
    assert am_policy.expected_opt_in_type("notify_only") == "NotifyOnly"
    assert am_policy.expected_opt_in_type(None) == "NotifyAndAdjust"
    monkeypatch.setenv("QUOTAWARDEN_PAUSED", "true")
    assert am_policy.auto_changes_blocked("notify_only")


def test_customer_mode_is_not_changed_without_enforce(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    orch, mocks = _make_orchestrator()
    result, sq = _region(orch, mocks, "NotifyOnly", {"account_id": ACCT, "region": "us-east-1"})
    assert result["am_status"] == "already_enabled"
    sq.stop_auto_management.assert_not_called()
    sq.start_auto_management.assert_not_called()


def test_first_seen_mode_is_no_longer_adopted_as_desired(monkeypatch):
    """A desired_mode with no source (first seen) is ignored; the configured mode wins."""
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    orch, mocks = _make_orchestrator()
    result, sq = _region(orch, mocks, "NotifyAndAdjust",
                         {"account_id": ACCT, "region": "us-east-1", "enforce": True, "desired_mode": "notifyonly"})
    assert result["am_status"] == "already_enabled"
    sq.start_auto_management.assert_not_called()


def test_manual_desired_mode_wins_with_enforce(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    orch, mocks = _make_orchestrator()
    result, sq = _region(orch, mocks, "NotifyAndAdjust",
                         {"account_id": ACCT, "region": "us-east-1", "enforce": True,
                          "desired_mode": "notifyonly", "desired_mode_source": "manual"})
    sq.start_auto_management.assert_called_once_with(OptInLevel="ACCOUNT", OptInType="NotifyOnly")


def test_tenant_tag_observe_leaves_am_alone(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    orch, mocks = _make_orchestrator()
    result, sq = _region(orch, mocks, None, None, mode="observe")
    assert result["am_status"] == "not_enabled"
    sq.start_auto_management.assert_not_called()


def test_tenant_tag_notify_only_enables_notify_only(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    orch, mocks = _make_orchestrator()
    result, sq = _region(orch, mocks, None, None, mode="notify_only")
    sq.start_auto_management.assert_called_once_with(OptInLevel="ACCOUNT", OptInType="NotifyOnly")
    assert result["am_status"] == "enabled"


def test_deployment_notify_only_enables_notify_only(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_only")
    orch, mocks = _make_orchestrator()
    _, sq = _region(orch, mocks, None, None)
    sq.start_auto_management.assert_called_once_with(OptInLevel="ACCOUNT", OptInType="NotifyOnly")


def test_compliance_follows_the_mode():
    assert evaluate_am_compliance("ENABLED", "NotifyOnly", "NotifyOnly")[0] == "COMPLIANT"
    assert evaluate_am_compliance("ENABLED", "NotifyAndAdjust", "NotifyOnly")[0] == "NON_COMPLIANT"
    assert evaluate_am_compliance("DISABLED", "", "")[0] == "NOT_APPLICABLE"
    assert evaluate_am_compliance("ENABLED", "NotifyOnly", "")[0] == "NOT_APPLICABLE"


def test_compliance_alerts_only_when_a_region_becomes_non_compliant():
    from app.services.config_compliance_collector import ConfigComplianceCollector
    db = MagicMock()
    stored = {}
    db.get_item.side_effect = lambda t, k: stored.get(k.get("region")) if t == "QuotaWardenRegionConfig" else {}
    db.merge_item.side_effect = lambda t, k, item, protected=(): stored.setdefault(k["region"], {}).update(item)
    collector = ConfigComplianceCollector.__new__(ConfigComplianceCollector)
    collector._db_client = db
    collector._update_config = MagicMock()
    session = MagicMock()
    session.client.return_value.get_auto_management_configuration.return_value = {
        "OptInStatus": "ENABLED", "OptInType": "NotifyOnly"}
    first = collector.collect_compliance_all_regions(ACCT, session, ["us-east-1"], expected_mode="NotifyAndAdjust")
    second = collector.collect_compliance_all_regions(ACCT, session, ["us-east-1"], expected_mode="NotifyAndAdjust")
    assert first["newly_non_compliant_regions"] == ["us-east-1"]
    assert second["non_compliant_regions"] == ["us-east-1"]
    assert second["newly_non_compliant_regions"] == []
    observe = collector.collect_compliance_all_regions(ACCT, session, ["us-east-1"], expected_mode="")
    assert observe["aggregate_compliance_status"] == "not_applicable"


def _manual(orch, mocks, action, region_config=None):
    sq = MagicMock()
    sq.stop_auto_management.side_effect = _not_configured()
    session = MagicMock()
    session.client.return_value = sq
    mocks["db_client"].get_item.side_effect = lambda t, k: (
        region_config or {} if t == "QuotaWardenRegionConfig" else {"am_mode_effective": "observe"})
    orch._update_region_config = MagicMock()
    with patch.object(orch, "_assume_direct_session", return_value=session):
        ok, msg = orch.apply_manual_am_action(ACCT, "us-east-1", action, "tester")
    return ok, msg, sq, orch._update_region_config


def test_manual_disable_also_turns_enforce_off():
    orch, mocks = _make_orchestrator()
    ok, _, sq, update = _manual(orch, mocks, "disable")
    assert ok
    assert update.call_args.kwargs["enforce"] is False


@pytest.mark.parametrize("action,expected", [("enable_notify_only", "NotifyOnly"),
                                             ("enable_notify_and_adjust", "NotifyAndAdjust"),
                                             ("enable", "NotifyOnly")])
def test_manual_enable_uses_the_requested_or_customer_mode(action, expected, monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    orch, mocks = _make_orchestrator()
    orch._start_am_with_retry = MagicMock(return_value=None)
    ok, msg, _, update = _manual(orch, mocks, action)
    assert ok, msg
    assert orch._start_am_with_retry.call_args.args[1] == expected
    assert update.call_args.kwargs["desired_mode_source"] == "manual"


def test_am_regions_limited_to_the_collected_regions():
    orch, mocks = _make_orchestrator()
    orch._config.QUOTAWARDEN_REGIONS = ""
    orch._config.REGION_ALLOWLIST = frozenset({"us-east-1"})
    session = MagicMock()
    session.client.return_value.describe_regions.return_value = {"Regions": [
        {"RegionName": "us-east-1", "OptInStatus": "opt-in-not-required"},
        {"RegionName": "eu-west-1", "OptInStatus": "opt-in-not-required"}]}
    mocks["db_client"].get_item.return_value = None
    assert orch._discover_regions(ACCT, session) == ["us-east-1"]


# --- Lambda: only changed rows are written ---------------------------------------

def test_lambda_skips_unchanged_rows(handler):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    item = {"account_id": ACCT, "quota_key": "ec2#L-1#us-east-1", "value": Decimal("0"),
            "limit": Decimal("5"), "level": "unknown", "last_updated": now.isoformat()}
    fresh = dict(item, last_updated=(now - timedelta(days=1)).isoformat())
    old = dict(item, last_updated=(now - timedelta(days=8)).isoformat())
    assert handler.row_unchanged(item, fresh, now.isoformat())
    assert not handler.row_unchanged(item, old, now.isoformat())
    assert not handler.row_unchanged(dict(item, value=Decimal("1")), fresh, now.isoformat())
    assert not handler.row_unchanged(item, None, now.isoformat())
    assert not handler.row_unchanged(item, dict(fresh, extra="x"), now.isoformat())


from tests.unit.test_lambda_collector import handler  # noqa: E402,F401  (fixture)
