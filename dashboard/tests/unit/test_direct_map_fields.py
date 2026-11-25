"""Optional ``name`` and ``am_mode`` per account in the direct account map.

AM precedence, highest first:
1. QUOTAWARDEN_PAUSED blocks every change, manual or by QuotaWarden.
2. A per-region choice from the dashboard ⋯ menu (desired_mode_source=manual);
   it is re-applied after drift only with Enforce on.
3. The account's am_mode in the direct account map.
4. The deployment QUOTAWARDEN_MODE.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from app.direct_role_mapping import DirectRoleEntry, validate_entry
from tests.unit.registry_fakes import patch_registry
from tests.unit.test_orchestrator import _make_config, _make_orchestrator

ACCT = "111111111111"
ARN = f"arn:aws:iam::{ACCT}:role/QuotaWarden-Direct-Collector"


def _map(**fields) -> str:
    """Registry contents for patch_registry: one account with these fields."""
    return json.dumps({ACCT: {"role_arn": ARN, "external_id": "ext-secret-1", **fields}})


def _entry(**fields) -> DirectRoleEntry:
    return validate_entry(ACCT, ARN, "ext-secret-1", name=fields.get("name", ""),
                          am_mode=fields.get("am_mode", ""))


# --- entry fields ------------------------------------------------------------------

def test_absent_fields_are_empty():
    entry = _entry()
    assert entry.name == ""
    assert entry.am_mode == ""


def test_name_is_stripped_and_truncated():
    assert _entry(name="  Example Corp prod  ").name == "Example Corp prod"
    assert _entry(name="x" * 150).name == "x" * 100


@pytest.mark.parametrize("value", [None, "", "   ", 42, ["a"], {"n": 1}, True])
def test_non_string_or_blank_name_is_ignored(value):
    assert _entry(name=value).name == ""


@pytest.mark.parametrize("value,expected", [
    ("observe", "observe"),
    ("unchanged", "observe"),
    ("leave_unchanged", "observe"),
    ("notify_only", "notify_only"),
    ("notify-only", "notify_only"),
    ("NotifyOnly", "notify_only"),
    ("NotifyAndAdjust", "notify_and_adjust"),
    ("notify_and_adjust", "notify_and_adjust"),
    (" Notify And Adjust ", "notify_and_adjust"),
])
def test_am_mode_aliases(value, expected):
    assert _entry(am_mode=value).am_mode == expected


@pytest.mark.parametrize("value", ["everything", "auto", 3, ["observe"], None, ""])
def test_unknown_am_mode_is_unset(value):
    assert _entry(am_mode=value).am_mode == ""


def test_existing_keyword_construction_still_works():
    entry = DirectRoleEntry(account_id=ACCT, role_arn=ARN, external_id="e" * 8,
                            role_name="QuotaWarden-Direct-Collector")
    assert (entry.name, entry.am_mode) == ("", "")


# --- discovery writes customer_name only when set ------------------------------

_MONKEYPATCH = None


@pytest.fixture(autouse=True)
def _registry_monkeypatch(monkeypatch):
    """Lets the helpers below back the account registry with their map."""
    global _MONKEYPATCH
    _MONKEYPATCH = monkeypatch
    yield
    _MONKEYPATCH = None


def _use_registry(direct_map: str) -> None:
    patch_registry(_MONKEYPATCH, direct_map)


def _discover(direct_map: str):
    _use_registry(direct_map)
    orch, mocks = _make_orchestrator(config=_make_config(
        DIRECT_ROLE_NAME_PREFIX="QuotaWarden-Direct-"))
    db = mocks["db_client"]
    db.get_item.return_value = {"account_id": ACCT, "customer_name": "Old name",
                                "direct_since": "2026-01-01T00:00:00+00:00"}
    assert orch.discover_accounts() == [ACCT]
    # Attribute-level UpdateItem; the stored row is the existing one
    # plus the SET attributes.
    return orch, {**db.get_item.return_value, **db.update_fields.call_args.args[2]}


def test_discovery_writes_the_map_name():
    orch, written = _discover(_map(name="Example Corp prod", am_mode="notify_only"))
    assert written["customer_name"] == "Example Corp prod"
    assert written["credential_source"] == "direct"
    assert orch._direct_entries[ACCT].am_mode == "notify_only"


def test_discovery_keeps_existing_name_when_map_has_none():
    _, written = _discover(_map())
    assert written["customer_name"] == "Old name"
    assert "external_id" not in written


# --- map am_mode vs QUOTAWARDEN_MODE ------------------------------------------

class _Stop(Exception):
    pass


def _effective_mode_for(direct_map: str) -> str:
    """Run discovery, then _process_account up to the point it stores the mode."""
    _use_registry(direct_map)
    orch, mocks = _make_orchestrator(config=_make_config(
        DIRECT_ROLE_NAME_PREFIX="QuotaWarden-Direct-"))
    mocks["db_client"].get_item.return_value = {}
    orch.discover_accounts()
    seen = {}
    real_update = orch._update_account_config

    def _update(account_id, **fields):
        if "am_mode_effective" in fields:
            seen["mode"] = fields["am_mode_effective"]
            raise _Stop()
        return real_update(account_id, **fields)

    with patch.object(orch, "_get_assumed_session", return_value=MagicMock()), \
         patch.object(orch, "_discover_regions", return_value=["us-east-1"]), \
         patch.object(orch, "_update_account_config", side_effect=_update):
        with pytest.raises(_Stop):
            orch._process_account(ACCT, {"errors": []})
    return seen["mode"]


def test_map_am_mode_beats_deployment_mode(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "observe")
    assert _effective_mode_for(_map(am_mode="NotifyAndAdjust")) == "notify_and_adjust"
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    assert _effective_mode_for(_map(am_mode="unchanged")) == "observe"


def test_unknown_or_absent_map_am_mode_falls_back(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_only")
    assert _effective_mode_for(_map(am_mode="bogus")) == "notify_only"
    assert _effective_mode_for(_map()) == "notify_only"


def _not_configured():
    return ClientError({"Error": {"Code": "NoSuchResourceException", "Message": "x"}},
                       "GetAutoManagementConfiguration")


def _region(am, region_config, mode):
    orch, mocks = _make_orchestrator()
    session, sq = MagicMock(), MagicMock()
    session.client.return_value = sq
    if am is None:
        sq.get_auto_management_configuration.side_effect = _not_configured()
    else:
        sq.get_auto_management_configuration.return_value = {"OptInStatus": "ENABLED", "OptInType": am}
    mocks["db_client"].get_item.return_value = region_config
    return orch._process_region(ACCT, session, "us-east-1", mode), sq


def test_map_observe_leaves_am_unchanged(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    result, sq = _region(None, None, _entry(am_mode="observe").am_mode)
    assert result["am_status"] == "not_enabled"
    sq.start_auto_management.assert_not_called()


def test_map_notify_only_enables_notify_only_over_deployment(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "observe")
    result, sq = _region(None, None, _entry(am_mode="notify-only").am_mode)
    sq.start_auto_management.assert_called_once_with(OptInLevel="ACCOUNT", OptInType="NotifyOnly")
    assert result["am_status"] == "enabled"


def test_manual_region_choice_with_enforce_beats_map_am_mode(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "observe")
    _, sq = _region("NotifyAndAdjust",
                    {"account_id": ACCT, "region": "us-east-1", "enforce": True,
                     "desired_mode": "notifyonly", "desired_mode_source": "manual"},
                    _entry(am_mode="notify_and_adjust").am_mode)
    sq.start_auto_management.assert_called_once_with(OptInLevel="ACCOUNT", OptInType="NotifyOnly")


def test_manual_region_choice_without_enforce_is_not_reapplied(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_MODE", "observe")
    result, sq = _region("NotifyAndAdjust",
                         {"account_id": ACCT, "region": "us-east-1",
                          "desired_mode": "notifyonly", "desired_mode_source": "manual"},
                         _entry(am_mode="notify_and_adjust").am_mode)
    assert result["am_status"] == "already_enabled"
    sq.start_auto_management.assert_not_called()


# --- queued manual Enable vs map observe, and the kill switch -----------------

def _run_queued_enable(monkeypatch, paused: bool):
    monkeypatch.setenv("QUOTAWARDEN_PAUSED", "true" if paused else "false")
    monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
    orch, mocks = _make_orchestrator()
    # The account map says observe; the scheduler stored that as the effective mode.
    mocks["db_client"].get_item.return_value = {"am_mode_effective": _entry(am_mode="observe").am_mode}
    session, sq = MagicMock(), MagicMock()
    session.client.return_value = sq
    with patch("app.services.am_requests.pending_keys", return_value=[(ACCT, "us-east-1")]), \
         patch("app.services.am_requests.claim", return_value={
             "pending_action": "enable", "pending_requested_by": "eng@example.com"}), \
         patch("app.services.am_requests.finish") as finish, \
         patch.object(orch, "_assume_direct_session", return_value=session):
        assert orch.process_pending_am_requests() == 1
    return finish.call_args.args[3], finish.call_args.args[4], sq


def test_map_observe_still_runs_a_queued_manual_enable(monkeypatch):
    ok, message, sq = _run_queued_enable(monkeypatch, paused=False)
    assert ok is True
    assert "eng@example.com" in message
    sq.start_auto_management.assert_called_once_with(OptInLevel="ACCOUNT", OptInType="NotifyOnly")


def test_paused_blocks_manual_enable(monkeypatch):
    ok, message, sq = _run_queued_enable(monkeypatch, paused=True)
    assert ok is False and "paused" in message
    sq.start_auto_management.assert_not_called()


def test_paused_blocks_map_am_mode(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_PAUSED", "true")
    monkeypatch.setenv("QUOTAWARDEN_MODE", "observe")
    result, sq = _region(None, None, _entry(am_mode="notify_and_adjust").am_mode)
    assert result["am_status"] != "enabled"
    sq.start_auto_management.assert_not_called()


def test_observe_block_message_names_the_account_registry(monkeypatch):
    from app.services import am_policy
    monkeypatch.setenv("QUOTAWARDEN_PAUSED", "false")
    assert "am_mode=observe in the account registry" in am_policy.auto_changes_blocked("observe")
