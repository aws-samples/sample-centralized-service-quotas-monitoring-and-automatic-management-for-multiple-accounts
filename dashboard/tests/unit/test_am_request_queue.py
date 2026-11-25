"""AmRequests consumer, against moto tables."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws

from app.models.tables import TABLE_DEFINITIONS
from app.services import am_request_queue as q

ACTIVE = "111111111111"
PAUSED = "222222222222"
UNKNOWN = "333333333333"
REGION = "us-east-1"


class _Cfg:
    REGION_ALLOWLIST = frozenset({"us-east-1", "eu-west-1"})


def _create(name):
    d = TABLE_DEFINITIONS[name]
    kwargs = {"TableName": name, "BillingMode": "PAY_PER_REQUEST",
              "KeySchema": d["KeySchema"], "AttributeDefinitions": d["AttributeDefinitions"]}
    if d.get("GlobalSecondaryIndexes"):
        kwargs["GlobalSecondaryIndexes"] = [
            {"IndexName": g["IndexName"], "KeySchema": g["KeySchema"], "Projection": g["Projection"]}
            for g in d["GlobalSecondaryIndexes"]]
    boto3.client("dynamodb", region_name=REGION).create_table(**kwargs)


def _table(name):
    return boto3.resource("dynamodb", region_name=REGION).Table(name)


@pytest.fixture
def env(monkeypatch):
    with mock_aws():
        monkeypatch.setattr("app.config.Config.TABLE_PREFIX", "")
        for name in ("AmRequests", "Accounts", "QuotaWardenRegionConfig"):
            _create(name)
        accounts = _table("Accounts")
        for account_id, status in ((ACTIVE, "active"), (PAUSED, "paused")):
            accounts.put_item(Item={
                "account_id": account_id, "status": status,
                "role_arn": f"arn:aws:iam::{account_id}:role/QuotaWarden-Direct-Collector",
                "external_id_ct": "c2VjcmV0", "updated_at": "2026-01-01T00:00:00+00:00"})
        _table("QuotaWardenRegionConfig").put_item(Item={"account_id": ACTIVE, "region": REGION})
        from app.models.db_client import DynamoDBClient
        orch = MagicMock()
        orch.apply_manual_am_action.return_value = (True, "AM changed")
        orch.process_single_account.return_value = {"accounts_processed": 1}
        dispatcher = MagicMock()
        dispatcher.dispatch_due.return_value = SimpleNamespace(jobs_dispatched=4)
        yield SimpleNamespace(db=DynamoDBClient(region=REGION), orch=orch, dispatcher=dispatcher)


def _put(action, target, **extra):
    item = {"request_id": str(uuid.uuid4()), "target": target, "action": action,
            "status": "pending", "requested_by": "admin@example.com",
            "requested_at": datetime.now(timezone.utc).isoformat(), **extra}
    _table("AmRequests").put_item(Item=item)
    return item


def _get(item):
    return _table("AmRequests").get_item(
        Key={"request_id": item["request_id"], "target": item["target"]})["Item"]


def _poll(env, workers=4):
    return q.poll(env.db, env.orch, env.dispatcher, _Cfg, workers=workers)


@pytest.mark.parametrize("action,mode,expected", [
    ("enable", None, "enable"),
    ("enable", "notify_only", "enable_notify_only"),
    ("set_mode", "notify_and_adjust", "enable_notify_and_adjust"),
    ("disable", None, "disable"),
])
def test_am_actions_call_the_orchestrator(env, action, mode, expected):
    item = _put(action, f"{ACTIVE}#{REGION}", **({"mode": mode} if mode else {}))
    assert _poll(env) == 1
    env.orch.apply_manual_am_action.assert_called_once_with(ACTIVE, REGION, expected, "admin@example.com")
    row = _get(item)
    assert row["status"] == "done" and row["result"] == "AM changed" and row["completed_at"]


def test_failed_am_action_is_failed(env):
    env.orch.apply_manual_am_action.return_value = (False, "Failed to enable AM")
    item = _put("enable", f"{ACTIVE}#{REGION}")
    _poll(env)
    assert _get(item)["status"] == "failed" and _get(item)["result"] == "Failed to enable AM"


def test_set_mode_without_mode_fails(env):
    item = _put("set_mode", f"{ACTIVE}#{REGION}")
    _poll(env)
    assert _get(item)["status"] == "failed"
    env.orch.apply_manual_am_action.assert_not_called()


@pytest.mark.parametrize("mode,expected", [(None, True), ("on", True), ("off", False)])
def test_enforce_sets_region_flag(env, mode, expected):
    item = _put("enforce", f"{ACTIVE}#{REGION}", **({"mode": mode} if mode else {}))
    _poll(env)
    assert _get(item)["status"] == "done"
    row = _table("QuotaWardenRegionConfig").get_item(Key={"account_id": ACTIVE, "region": REGION})["Item"]
    assert row["enforce"] is expected


def test_enforce_without_region_row_is_skipped(env):
    item = _put("enforce", f"{ACTIVE}#eu-west-1")
    _poll(env)
    assert _get(item)["status"] == "skipped"
    assert "Item" not in _table("QuotaWardenRegionConfig").get_item(
        Key={"account_id": ACTIVE, "region": "eu-west-1"})


def _account_status(account_id):
    return _table("Accounts").get_item(Key={"account_id": account_id})["Item"]["status"]


def test_pause_and_resume(env):
    pause = _put("pause", f"{ACTIVE}#*")
    _poll(env)
    assert _get(pause)["status"] == "done" and _account_status(ACTIVE) == "paused"
    resume = _put("resume", f"{ACTIVE}#*")
    _poll(env)
    assert _get(resume)["status"] == "done" and _account_status(ACTIVE) == "active"
    item = _table("Accounts").get_item(Key={"account_id": ACTIVE})["Item"]
    assert item["updated_at"] > "2026-01-01" and item["external_id_ct"] == "c2VjcmV0"


def test_am_action_on_paused_account_is_skipped(env):
    item = _put("enable", f"{PAUSED}#{REGION}")
    _poll(env)
    assert _get(item)["status"] == "skipped"
    env.orch.apply_manual_am_action.assert_not_called()


def test_collect_now_account_wide(env):
    item = _put("collect_now", f"{ACTIVE}#*")
    _poll(env)
    env.orch.process_single_account.assert_called_once_with(ACTIVE)
    env.dispatcher.dispatch_due.assert_called_once_with("collect_now", accounts={ACTIVE}, force=True)
    assert _get(item)["status"] == "done" and "4 job" in _get(item)["result"]


def test_collect_now_one_region(env):
    item = _put("collect_now", f"{ACTIVE}#{REGION}")
    _poll(env)
    env.orch.process_single_account.assert_not_called()
    env.dispatcher.dispatch_due.assert_called_once_with("collect_now", pairs=[(ACTIVE, REGION)], force=True)
    assert _get(item)["status"] == "done"


@pytest.mark.parametrize("target", [
    f"{UNKNOWN}#{REGION}",       # not registered
    f"{ACTIVE}#ap-south-1",      # outside the allowlist
    f"{ACTIVE}#*",               # enable needs a region
    "not-an-account#us-east-1",
])
def test_invalid_targets_are_skipped(env, target):
    item = _put("enable", target)
    _poll(env)
    assert _get(item)["status"] == "skipped" and _get(item)["result"]
    env.orch.apply_manual_am_action.assert_not_called()


def test_unknown_action_fails(env):
    item = _put("explode", f"{ACTIVE}#{REGION}")
    _poll(env)
    assert _get(item)["status"] == "failed"


def test_exception_in_action_fails_the_item_only(env):
    env.orch.apply_manual_am_action.side_effect = RuntimeError("boom")
    bad = _put("enable", f"{ACTIVE}#{REGION}")
    good = _put("enforce", f"{ACTIVE}#{REGION}", mode="off")
    assert _poll(env) == 2
    assert _get(bad)["status"] == "failed" and _get(good)["status"] == "done"


def test_claim_race_second_claimer_gets_nothing(env):
    item = _put("enable", f"{ACTIVE}#{REGION}")
    assert q.claim(env.db, item) is True
    assert q.claim(env.db, item) is False
    # The running item isn't pending any more, so a poll does not run it.
    assert _poll(env) == 0
    env.orch.apply_manual_am_action.assert_not_called()


def test_abandoned_running_item_is_failed(env):
    old = (datetime.now(timezone.utc) - timedelta(seconds=1000)).isoformat()
    recent = datetime.now(timezone.utc).isoformat()
    stale = _put("enable", f"{ACTIVE}#{REGION}", status="running", started_at=old)
    live = _put("disable", f"{ACTIVE}#{REGION}", status="running", started_at=recent)
    assert q.reclaim_abandoned(env.db) == 1
    assert _get(stale)["status"] == "failed" and _get(stale)["result"] == "abandoned"
    assert _get(live)["status"] == "running"


def test_5000_pending_items_processed_across_paged_polls(env):
    base = datetime.now(timezone.utc)
    with _table("AmRequests").batch_writer() as w:
        for i in range(5000):
            w.put_item(Item={
                "request_id": f"r{i:05d}", "target": f"{ACTIVE}#{REGION}", "action": "enforce",
                "mode": "on", "status": "pending", "requested_by": "bulk",
                "requested_at": (base + timedelta(microseconds=i)).isoformat(), "batch_id": "b1"})
    polls = 0
    while _poll(env, workers=10):
        polls += 1
        assert polls <= 30
    assert polls == 5000 // q.MAX_PER_POLL
    statuses = {}
    for item in env.db.scan("AmRequests"):
        statuses[item["status"]] = statuses.get(item["status"], 0) + 1
    assert statuses == {"done": 5000}
