"""Bulk actions, request progress and per-account Collect Now (AmRequests items)."""

from __future__ import annotations

import time
import uuid
from datetime import datetime

import pytest

from tests import fixtures_scale as fx

BASE = "/api/v1/quotawarden-internal"
REGIONS = fx.REGIONS


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("QUOTAWARDEN_PAUSED", raising=False)
    with fx.scale_env(monkeypatch) as res:
        info = fx.seed(res, accounts=6)
        app = fx.make_app(fx.read_model(res))
        client = fx.signed_in_client(app)
        client.resource = res
        client.info = info
        yield client


def _requests(res):
    return res.Table(fx.PREFIX + "AmRequests").scan()["Items"]


def _registered(client):
    return sorted(client.info["registered"])


def _bulk(client, **body):
    return client.post(f"{BASE}/bulk", json=body)


# --- validation -------------------------------------------------------------------

@pytest.mark.parametrize("body, fragment", [
    ({"action": "explode"}, "action must be one of"),
    ({"action": "set_mode"}, "mode is required"),
    ({"action": "enforce", "mode": "maybe"}, "mode for enforce"),
    ({"action": "disable", "mode": "observe"}, "takes no mode"),
    ({"action": "enable", "dry_run": "yes"}, "dry_run"),
    ({"action": "enable", "filter": {"colour": "red"}}, "Unknown filter keys"),
    ({"action": "enable", "filter": {"account_ids": ["12345"]}}, "12-digit"),
    ({"action": "enable", "filter": {"account_ids": []}}, "non-empty"),
    ({"action": "enable", "filter": {"status": "removed"}}, "filter.status"),
    ({"action": "enable", "filter": {"level": "bad"}}, "filter.level"),
    ({"action": "enable", "filter": {"am_mode": "bad"}}, "filter.am_mode"),
    ({"action": "enable", "regions": ["mars-north-1"]}, "regions must be"),
    ({"action": "collect_now", "regions": ["us-east-1"]}, "whole accounts"),
])
def test_bulk_rejects_bad_input(env, body, fragment):
    resp = _bulk(env, **body)
    assert resp.status_code == 400
    assert fragment in resp.get_json()["error"]["message"]
    assert _requests(env.resource) == []


def test_bulk_rejects_a_non_object_body(env):
    assert env.post(f"{BASE}/bulk", json=["enable"]).status_code == 400


def test_bulk_unregistered_account_ids_are_404(env):
    resp = _bulk(env, action="enable", filter={"account_ids": [_registered(env)[0], "999999999999"]})
    assert resp.status_code == 404
    assert resp.get_json()["error"]["not_registered"] == ["999999999999"]


def test_bulk_over_5000_targets_is_400(env, monkeypatch):
    """6 accounts x 4 regions = 24 targets; lower the cap to prove the count check."""
    monkeypatch.setattr("app.api.actions_api.MAX_TARGETS", 20)
    resp = _bulk(env, action="enable")
    assert resp.status_code == 400
    assert resp.get_json()["error"]["targets"] == 24
    assert _requests(env.resource) == []


def test_bulk_over_5000_account_ids_is_400(env):
    ids = [f"8{i:011d}" for i in range(5001)]
    resp = _bulk(env, action="collect_now", filter={"account_ids": ids})
    assert resp.status_code == 400
    assert "5000" in resp.get_json()["error"]["message"]


@pytest.mark.parametrize("action, mode", [("enable", None), ("disable", None),
                                          ("set_mode", "observe"), ("enforce", "on")])
def test_kill_switch_blocks_bulk_am_changes(env, monkeypatch, action, mode):
    monkeypatch.setenv("QUOTAWARDEN_PAUSED", "true")
    body = {"action": action, **({"mode": mode} if mode else {})}
    resp = _bulk(env, **body)
    assert resp.status_code == 409
    assert _requests(env.resource) == []


def test_kill_switch_does_not_block_collect_now(env, monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_PAUSED", "true")
    assert _bulk(env, action="collect_now", dry_run=True).status_code == 200


# --- dry run and real runs ---------------------------------------------------------------

def test_dry_run_counts_without_writing(env):
    resp = _bulk(env, action="enable", mode="notify_only", dry_run=True)
    assert resp.status_code == 200
    body = resp.get_json()
    n = len(_registered(env))
    assert body["dry_run"] is True
    assert (body["accounts"], body["regions"], body["targets"]) == (n, len(REGIONS), n * len(REGIONS))
    assert body["sample_account_ids"] == _registered(env)[:20]
    assert _requests(env.resource) == []


def _index(client):
    model = client.application.config["READ_MODEL"]
    return {e["account_id"]: e for e in model.account_index(client.info["registered"])}


def test_dry_run_filters_are_and_combined(env):
    ids = _registered(env)[:3]
    resp = _bulk(env, action="disable", regions=["us-east-1", "eu-west-1"], dry_run=True,
                 filter={"account_ids": ids, "status": "active"})
    body = resp.get_json()
    index = _index(env)
    active = [a for a in ids if index[a]["status"] == "active"]
    assert body["accounts"] == len(active)
    assert body["targets"] == 2 * len(active)


def test_bulk_writes_items_exactly_per_contract(env):
    ids = _registered(env)[:2]
    before = int(time.time())
    resp = _bulk(env, action="enable", mode="notify_and_adjust", regions=["us-east-1", "eu-west-1"],
                 filter={"account_ids": ids})
    assert resp.status_code == 202
    body = resp.get_json()
    batch_id = body["batch_id"]
    assert uuid.UUID(batch_id).version == 4
    assert body["targets"] == 4
    items = _requests(env.resource)
    assert sorted(i["target"] for i in items) == sorted(f"{a}#{r}" for a in ids for r in ("eu-west-1", "us-east-1"))
    for item in items:
        assert set(item) == {"request_id", "target", "batch_id", "action", "mode", "status",
                             "requested_by", "requested_at", "expires_ttl"}
        assert item["request_id"] == item["batch_id"] == batch_id
        assert (item["action"], item["mode"], item["status"]) == ("enable", "notify_and_adjust", "pending")
        assert item["requested_by"] == "eng@example.com"
        assert datetime.fromisoformat(item["requested_at"]).tzinfo is not None
        assert before + 30 * 86400 <= int(item["expires_ttl"]) <= int(time.time()) + 30 * 86400


@pytest.mark.parametrize("action, mode", [("pause", None), ("resume", None), ("set_mode", "notify_only"),
                                          ("collect_now", None)])
def test_account_level_actions_target_the_whole_account(env, action, mode):
    ids = _registered(env)[:2]
    resp = _bulk(env, action=action, filter={"account_ids": ids}, **({"mode": mode} if mode else {}))
    assert resp.status_code == 202
    items = _requests(env.resource)
    assert sorted(i["target"] for i in items) == [f"{a}#*" for a in ids]
    assert all(i["action"] == action for i in items)
    assert all(("mode" in i) == bool(mode) for i in items)


def test_bulk_with_no_matching_accounts_is_400(env):
    index = _index(env)
    acct = next(a for a, e in index.items() if e["status"] == "active")
    body = {"action": "collect_now", "filter": {"account_ids": [acct], "status": "paused"}}
    assert _bulk(env, dry_run=True, **body).get_json()["targets"] == 0
    assert _bulk(env, **body).status_code == 400
    assert _requests(env.resource) == []


# --- progress ------------------------------------------------------------------------------

def test_progress_counts_by_status(env):
    resp = _bulk(env, action="disable", regions=["us-east-1"], filter={"account_ids": _registered(env)[:4]})
    batch_id = resp.get_json()["batch_id"]
    table = env.resource.Table(fx.PREFIX + "AmRequests")
    items = sorted(_requests(env.resource), key=lambda i: i["target"])
    for item, status in zip(items, ("done", "failed", "running", "pending")):
        table.update_item(Key={"request_id": batch_id, "target": item["target"]},
                          UpdateExpression="SET #s = :s, #r = :r",
                          ExpressionAttributeNames={"#s": "status", "#r": "result"},
                          ExpressionAttributeValues={":s": status, ":r": "AccessDenied" if status == "failed" else ""})
    body = env.get(f"{BASE}/bulk/{batch_id}").get_json()
    assert body["total"] == 4
    assert body["counts"] == {"pending": 1, "running": 1, "done": 1, "failed": 1, "skipped": 0}
    assert body["complete"] is False
    assert body["failed"] == [{"target": items[1]["target"], "result": "AccessDenied"}]


def test_progress_validates_the_id(env):
    assert env.get(f"{BASE}/bulk/not-a-uuid").status_code == 400
    assert env.get(f"{BASE}/bulk/{uuid.uuid4()}{'0' * 5000}").status_code == 400
    assert env.get(f"{BASE}/bulk/{uuid.uuid4()}").status_code == 404


def test_viewers_can_read_progress(env):
    resp = _bulk(env, action="collect_now", filter={"account_ids": _registered(env)[:1]})
    viewer = fx.signed_in_client(env.application, groups=("QuotaWardenViewers",), csrf=False)
    assert viewer.get(f"{BASE}/bulk/{resp.get_json()['batch_id']}").status_code == 200


# --- collect-now -----------------------------------------------------------------------------

def test_collect_now_writes_one_account_request(env):
    acct = _registered(env)[0]
    resp = env.post(f"{BASE}/accounts/{acct}/collect-now")
    assert resp.status_code == 202
    body = resp.get_json()
    assert body["status"] == "pending"
    [item] = _requests(env.resource)
    assert item["request_id"] == item["batch_id"] == body["request_id"]
    assert (item["target"], item["action"], item["status"]) == (f"{acct}#*", "collect_now", "pending")
    assert "mode" not in item
    progress = env.get(f"{BASE}/bulk/{body['request_id']}").get_json()
    assert progress["counts"]["pending"] == 1


def test_collect_now_refuses_a_paused_account(env):
    acct = _registered(env)[0]
    env.resource.Table(fx.PREFIX + "Accounts").update_item(
        Key={"account_id": acct}, UpdateExpression="SET #s = :p",
        ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":p": "paused"})
    env.application.config["READ_MODEL"].invalidate()
    resp = env.post(f"{BASE}/accounts/{acct}/collect-now")
    assert resp.status_code == 409
    assert _requests(env.resource) == []


def test_collect_now_validates_the_account(env):
    assert env.post(f"{BASE}/accounts/12345/collect-now").status_code == 400
    assert env.post(f"{BASE}/accounts/999999999999/collect-now").status_code == 404
