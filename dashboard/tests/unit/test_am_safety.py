"""Observe mode, kill switch, customer-off AM and drift-correction failure."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from app.services import am_policy
from tests.unit.test_orchestrator import _make_orchestrator, _not_found_error

ACCT = "111111111111"
REGION = "us-east-1"


def _client(enabled: bool, opt_type: str = "NotifyAndAdjust"):
    session, sq = MagicMock(), MagicMock()
    session.client.return_value = sq
    if enabled:
        sq.get_auto_management_configuration.return_value = {"OptInStatus": "ENABLED", "OptInType": opt_type}
    else:
        sq.get_auto_management_configuration.side_effect = _not_found_error()
    return session, sq


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("app.services.quotawarden_orchestrator.time.sleep", lambda _s: None)


# --- policy defaults -------------------------------------------------------

def test_default_mode_is_observe(monkeypatch):
    monkeypatch.delenv("QUOTAWARDEN_MODE", raising=False)
    assert am_policy.deployment_mode() == "observe"
    assert am_policy.auto_changes_blocked()


def test_unknown_mode_falls_back_to_observe(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "yolo")
    assert am_policy.deployment_mode() == "observe"


def test_notify_only_default_opt_in(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_only")
    assert am_policy.default_opt_in_type() == "NotifyOnly"


# --- observe mode / kill switch: zero Start/Stop calls ----------------------

@pytest.mark.parametrize("env", [{"QUOTAWARDEN_MODE": "observe"},
                                 {"QUOTAWARDEN_MODE": "notify_and_adjust", "QUOTAWARDEN_PAUSED": "true"}])
def test_region_not_configured_makes_no_changes(monkeypatch, env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    orch, mocks = _make_orchestrator()
    mocks["db_client"].get_item.return_value = None
    session, sq = _client(enabled=False)
    result = orch._process_region(ACCT, session, REGION)
    assert result["am_status"] == "not_enabled"
    sq.start_auto_management.assert_not_called()
    sq.stop_auto_management.assert_not_called()


@pytest.mark.parametrize("env", [{"QUOTAWARDEN_MODE": "observe"},
                                 {"QUOTAWARDEN_MODE": "notify_and_adjust", "QUOTAWARDEN_PAUSED": "1"}])
def test_drift_is_not_corrected_when_blocked(monkeypatch, env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    orch, mocks = _make_orchestrator()
    mocks["db_client"].get_item.return_value = {"enforce": True, "desired_mode": "notifyandadjust"}
    session, sq = _client(enabled=True, opt_type="NotifyOnly")
    orch._process_region(ACCT, session, REGION)
    sq.start_auto_management.assert_not_called()
    sq.stop_auto_management.assert_not_called()


def test_account_level_enable_blocked_in_observe(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "observe")
    orch, mocks = _make_orchestrator()
    session, sq = _client(enabled=False)
    assert orch.enable_auto_management(ACCT, session) == "not_enabled"
    sq.start_auto_management.assert_not_called()


def test_new_region_defaults_to_notify_only(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_only")
    orch, mocks = _make_orchestrator()
    mocks["db_client"].get_item.return_value = None
    session, sq = _client(enabled=False)
    result = orch._process_region(ACCT, session, REGION)
    assert result["am_status"] == "enabled"
    sq.start_auto_management.assert_called_once_with(OptInLevel="ACCOUNT", OptInType="NotifyOnly")


# --- AM turned off by the customer -------------------------------------------

def test_customer_turned_off_am_is_not_re_enabled_without_explicit_enforce(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    orch, mocks = _make_orchestrator()
    mocks["db_client"].get_item.return_value = {"am_status": "already_enabled", "am_mode": "notifyandadjust"}
    session, sq = _client(enabled=False)
    result = orch._process_region(ACCT, session, REGION)
    assert result["am_status"] == "disabled_outside_quotawarden"
    sq.start_auto_management.assert_not_called()
    # An alert/remediation event is recorded for the dashboard
    put_tables = [c.args[0] for c in mocks["db_client"].put_item.call_args_list]
    assert "HealthEvents" in put_tables


def test_customer_turned_off_am_is_re_enabled_with_explicit_enforce(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    orch, mocks = _make_orchestrator()
    mocks["db_client"].get_item.return_value = {
        "am_status": "already_enabled", "enforce": True, "desired_mode": "notifyandadjust",
    }
    session, sq = _client(enabled=False)
    assert orch._process_region(ACCT, session, REGION)["am_status"] == "enabled"
    sq.start_auto_management.assert_called_once_with(OptInLevel="ACCOUNT", OptInType="NotifyAndAdjust")


# --- drift correction retries and never records a failed start as enabled ----

def _throttle():
    return ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "StartAutoManagement")


def test_failed_start_after_stop_is_retried_then_alerts(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    orch, mocks = _make_orchestrator()
    mocks["db_client"].get_item.return_value = {"enforce": True, "desired_mode": "notifyandadjust"}
    session, sq = _client(enabled=True, opt_type="NotifyOnly")
    sq.start_auto_management.side_effect = _throttle()
    result = orch._process_region(ACCT, session, REGION)
    assert result["am_status"] == "error"
    assert sq.start_auto_management.call_count == 1 + len(orch._AM_START_RETRY_DELAYS)
    put_tables = [c.args[0] for c in mocks["db_client"].put_item.call_args_list]
    assert "HealthEvents" in put_tables


def test_start_succeeds_on_retry(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    orch, mocks = _make_orchestrator()
    mocks["db_client"].get_item.return_value = {"enforce": True, "desired_mode": "notifyandadjust"}
    session, sq = _client(enabled=True, opt_type="NotifyOnly")
    sq.start_auto_management.side_effect = [_throttle(), {}]
    assert orch._process_region(ACCT, session, REGION)["am_status"] == "enabled"


# --- manual actions, enforce flag and docs -----------------------------------

from pathlib import Path  # noqa: E402

from tests.unit.test_internal_api_auth import TestConfig, sign_in  # noqa: E402


@pytest.fixture
def client():
    from app import create_app

    return create_app(TestConfig).test_client()


def _cookie(client):
    sign_in(client)


@pytest.mark.parametrize("action", ["enable-am", "disable-am"])
def test_kill_switch_blocks_manual_am_changes(monkeypatch, client, action):
    monkeypatch.setenv("QUOTAWARDEN_PAUSED", "true")
    _cookie(client)
    resp = client.post(f"/api/v1/quotawarden-internal/accounts/123456789012/regions/us-east-1/{action}")
    assert resp.status_code == 409
    assert "paused" in resp.get_json()["error"]["message"]


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_enforce_must_be_a_boolean(client, value):
    _cookie(client)
    resp = client.post(
        "/api/v1/quotawarden-internal/accounts/123456789012/regions/us-east-1/enforce",
        json={"enforce": value},
    )
    assert resp.status_code == 400


def test_both_onboarding_docs_link_the_offboarding_runbook():
    docs = Path(__file__).resolve().parents[3] / "docs"
    runbook = (docs / "offboarding.md").read_text()
    assert "stop-auto-management" in runbook
    for name in ("direct-onboarding.md",):
        text = (docs / name).read_text()
        assert "offboarding.md" in text
        assert "QuotaWardenMode" in text
