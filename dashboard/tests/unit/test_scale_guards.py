"""Rolling dispatch with in-flight claims, collector concurrency, TTL on events."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import boto3
import pytest
from moto import mock_aws

from app.services.quota_dispatcher import QuotaDispatcher
from tests.unit.registry_fakes import patch_registry
from tests.unit.test_direct_role_mapping import dispatcher_db, sent_bodies
from tests.unit.test_orchestrator import _make_orchestrator
from tests.unit.test_web_tier_isolation import _template

A = "111111111111"
B = "222222222222"


class _Cfg:
    AWS_REGION = "us-east-1"
    REGION_ALLOWLIST = frozenset({"us-east-1", "eu-west-1"})
    QUOTAWARDEN_COLLECT_COOLDOWN = 0
    QUOTAWARDEN_COLLECTION_INTERVAL = 86400
    QUOTAWARDEN_JOB_INFLIGHT_SECONDS = 3600
    QUOTAWARDEN_DISPATCH_MAX_PER_TICK = 2000


def _entry(a):
    return {"role_arn": f"arn:aws:iam::{a}:role/QuotaWarden-Direct-Collector", "external_id": "x" * 16}


def _dispatcher(monkeypatch, rows, visible="0", inflight="0"):
    patch_registry(monkeypatch, {a: _entry(a) for a in rows})
    d = QuotaDispatcher(sqs_queue_url="https://sqs/q", db_client=dispatcher_db(rows), config=_Cfg)
    d._sqs_client = MagicMock()
    d._sqs_client.get_queue_attributes.return_value = {"Attributes": {
        "ApproximateNumberOfMessages": visible, "ApproximateNumberOfMessagesNotVisible": inflight}}
    d._sqs_client.send_message_batch.side_effect = (
        lambda **kw: {"Successful": [{"Id": e["Id"]} for e in kw["Entries"]]})
    return d


def _ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def test_queue_backlog_no_longer_blocks_dispatch(monkeypatch):
    d = _dispatcher(monkeypatch, {A: [{"region": "us-east-1", "am_status": "enabled"}]},
                    visible="12", inflight="3")
    result = d.dispatch_due("ecs_scheduler")
    assert result.jobs_dispatched == 1 and result.source == "ecs_scheduler"


def test_backlog_unknown_does_not_block_dispatch():
    d = QuotaDispatcher(sqs_queue_url="https://sqs/q", db_client=MagicMock(), config=_Cfg)
    d._sqs_client = MagicMock()
    d._sqs_client.get_queue_attributes.side_effect = RuntimeError("no access")
    assert d._queue_backlog() == 0


def test_in_flight_pair_is_skipped_others_are_sent(monkeypatch):
    rows = {
        A: [{"region": "us-east-1", "am_status": "enabled", "in_flight_until": int(time.time()) + 600},
            {"region": "eu-west-1", "am_status": "enabled"}],
        B: [{"region": "us-east-1", "am_status": "enabled"}],
    }
    d = _dispatcher(monkeypatch, rows)
    d.dispatch_due(force=True)
    sent = {(b["account_id"], b["region"]) for b in sent_bodies(d)}
    assert sent == {(A, "eu-west-1"), (B, "us-east-1")}


def test_stale_in_flight_pair_is_dispatched(monkeypatch):
    rows = {A: [{"region": "us-east-1", "am_status": "enabled",
                 "in_flight_until": int(time.time()) - 5, "last_dispatched_at": _ago(90000)}]}
    d = _dispatcher(monkeypatch, rows)
    assert d.dispatch_due().jobs_dispatched == 1


def test_fresh_pair_is_sent_only_when_forced(monkeypatch):
    rows = {A: [{"region": "us-east-1", "am_status": "enabled", "last_dispatched_at": _ago(600)}]}
    d = _dispatcher(monkeypatch, rows)
    assert d.dispatch_due().jobs_dispatched == 0
    assert d.dispatch_due(force=True).jobs_dispatched == 1


def test_oldest_first_and_capped(monkeypatch):
    rows = {A: [{"region": "us-east-1", "am_status": "enabled", "last_dispatched_at": _ago(90000)},
                {"region": "eu-west-1", "am_status": "enabled", "last_dispatched_at": _ago(200000)}]}
    d = _dispatcher(monkeypatch, rows)
    d.dispatch_due(limit=1)
    assert [(b["account_id"], b["region"]) for b in sent_bodies(d)] == [(A, "eu-west-1")]


def test_dispatch_all_accounts_sends_every_pair_beyond_the_tick_cap(monkeypatch):
    """Collect Now for more pairs than QUOTAWARDEN_DISPATCH_MAX_PER_TICK sends them all."""
    rows = {a: [{"region": r, "am_status": "enabled", "last_dispatched_at": _ago(600)}
                for r in ("us-east-1", "eu-west-1")] for a in (A, B, "333333333333")}
    d = _dispatcher(monkeypatch, rows)
    d._config = type("Cap", (_Cfg,), {"QUOTAWARDEN_DISPATCH_MAX_PER_TICK": 4})

    def claim(table, key, update, condition, values, **_):
        row = next(r for r in rows[key["account_id"]] if r["region"] == key["region"])
        if row.get("in_flight_until", 0) >= values[":now"]:
            return False
        row["in_flight_until"] = values[":u"]
        return True

    d._db_client.update_item_conditional.side_effect = claim
    result = d.dispatch_all_accounts("collect_now")
    sent = [(b["account_id"], b["region"]) for b in sent_bodies(d)]
    assert len(sent) == len(set(sent)) == 6
    assert result.jobs_dispatched == 6 and result.accounts_dispatched == 3


def test_lost_claim_is_not_sent(monkeypatch):
    d = _dispatcher(monkeypatch, {A: [{"region": "us-east-1", "am_status": "enabled"}]})
    d._db_client.update_item_conditional.return_value = False
    assert d.dispatch_due().jobs_dispatched == 0
    d._sqs_client.send_message_batch.assert_not_called()


def test_claim_is_conditional_on_not_in_flight(monkeypatch):
    d = _dispatcher(monkeypatch, {A: [{"region": "us-east-1", "am_status": "enabled"}]})
    d.dispatch_due()
    call = d._db_client.update_item_conditional.call_args
    assert call.args[0] == "QuotaWardenRegionConfig"
    assert "attribute_exists(account_id)" in call.args[3]
    assert "in_flight_until < :now" in call.args[3]
    values = call.args[4]
    assert values[":u"] - values[":now"] == 3600


def test_rejected_sqs_entry_releases_its_claim(monkeypatch):
    rows = {A: [{"region": "us-east-1", "am_status": "enabled"}],
            B: [{"region": "us-east-1", "am_status": "enabled"}]}
    d = _dispatcher(monkeypatch, rows)

    def send(**kw):
        bad = [e for e in kw["Entries"] if json.loads(e["MessageBody"])["account_id"] == B]
        ok = [e for e in kw["Entries"] if e not in bad]
        return {"Successful": [{"Id": e["Id"]} for e in ok], "Failed": [{"Id": e["Id"]} for e in bad]}

    d._sqs_client.send_message_batch.side_effect = send
    result = d.dispatch_due()
    assert result.jobs_dispatched == 1 and result.accounts_dispatched == 1
    assert len(result.skipped_accounts) == 1 and B in result.skipped_accounts[0]
    releases = [c for c in d._db_client.update_item_conditional.call_args_list
                if c.args[2].startswith("REMOVE")]
    assert len(releases) == 1 and releases[0].args[1] == {"account_id": B, "region": "us-east-1"}
    assert "in_flight_until" in releases[0].args[2]


def test_per_account_dispatch_queries_only_that_account(monkeypatch):
    rows = {A: [{"region": "us-east-1", "am_status": "enabled"}],
            B: [{"region": "us-east-1", "am_status": "enabled"}]}
    d = _dispatcher(monkeypatch, rows)
    d.dispatch_due("orchestrated", accounts={A})
    assert {b["account_id"] for b in sent_bodies(d)} == {A}
    region_scans = [c for c in d._db_client.scan_projected.call_args_list
                    if c.args[0] == "QuotaWardenRegionConfig"]
    assert region_scans == []
    # Per-account dispatches don't reset the Collect Now cooldown.
    d._db_client.put_item.assert_not_called()


def test_per_account_dispatch_reads_items_not_the_registry(monkeypatch):
    rows = {A: [{"region": "us-east-1", "am_status": "enabled"}],
            B: [{"region": "us-east-1", "am_status": "enabled"}]}
    d = _dispatcher(monkeypatch, rows)
    from app import direct_accounts
    listed = MagicMock(side_effect=AssertionError("registry listed"))
    monkeypatch.setattr(direct_accounts, "list_public", listed)
    d._db_client.get_item.side_effect = lambda t, k: (
        {"access_status": "access_missing"} if k["account_id"] == B else {})
    assert d.dispatch_due("orchestrated", accounts={B}).jobs_dispatched == 0
    assert d.dispatch_due("orchestrated", accounts={A}).jobs_dispatched == 1
    assert not any(c.args[0] == "QuotaWardenAccountConfig"
                   for c in d._db_client.scan_projected.call_args_list)


def test_pairs_filter(monkeypatch):
    rows = {A: [{"region": "us-east-1", "am_status": "enabled"},
                {"region": "eu-west-1", "am_status": "enabled"}]}
    d = _dispatcher(monkeypatch, rows)
    d.dispatch_due("collect_now", pairs=[(A, "eu-west-1")], force=True)
    assert [(b["account_id"], b["region"]) for b in sent_bodies(d)] == [(A, "eu-west-1")]


def test_moto_1000_accounts_x_4_regions_dispatch_once(monkeypatch):
    regions = ("us-east-1", "us-west-2", "eu-west-1", "eu-central-1")
    accounts = [f"{100000000000 + i}" for i in range(1000)]

    class Cfg(_Cfg):
        REGION_ALLOWLIST = frozenset(regions)
        QUOTAWARDEN_DISPATCH_MAX_PER_TICK = 5000

    with mock_aws():
        from app.models.db_client import DynamoDBClient
        from tests.unit.collector_harness import create_tables
        monkeypatch.setattr("app.config.Config.TABLE_PREFIX", "")
        create_tables()
        table = boto3.resource("dynamodb", region_name="us-east-1").Table("QuotaWardenRegionConfig")
        with table.batch_writer() as w:
            for a in accounts:
                for r in regions:
                    w.put_item(Item={"account_id": a, "region": r, "am_status": "enabled"})
        patch_registry(monkeypatch, {a: _entry(a) for a in accounts})
        d = QuotaDispatcher(sqs_queue_url="https://sqs/q", db_client=DynamoDBClient(region="us-east-1"),
                            config=Cfg)
        # moto's SendMessageBatch slows down as the queue grows; the claims
        # under test are in DynamoDB, so SQS is a recording fake here.
        sent = []
        d._sqs_client = MagicMock()
        d._sqs_client.get_queue_attributes.return_value = {"Attributes": {}}

        def send(**kw):
            sent.extend(json.loads(e["MessageBody"]) for e in kw["Entries"])
            return {"Successful": [{"Id": e["Id"]} for e in kw["Entries"]]}

        d._sqs_client.send_message_batch.side_effect = send
        first = d.dispatch_due()
        second = d.dispatch_due()
        assert first.jobs_dispatched == 4000 and first.accounts_dispatched == 1000
        assert second.jobs_dispatched == 0
        # A second scheduler (forced) can't send pairs that are in flight, and
        # a claim from a stale read loses the conditional write.
        other = QuotaDispatcher(sqs_queue_url="https://sqs/q", db_client=DynamoDBClient(region="us-east-1"),
                                config=Cfg)
        other._sqs_client = d._sqs_client
        assert other.dispatch_due(force=True).jobs_dispatched == 0
        now = int(time.time())
        assert other._claim(accounts[0], regions[0], "t", now, now + 3600, "j") is False
        assert len(sent) == 4000 and len({(b["account_id"], b["region"]) for b in sent}) == 4000
        row = table.get_item(Key={"account_id": accounts[0], "region": regions[0]})["Item"]
        assert row["last_dispatched_at"] and int(row["in_flight_until"]) > time.time()


def test_maximum_concurrency_is_a_parameter():
    t = _template("05-lambda-quota-collector.yaml")
    assert t["Parameters"]["MaximumConcurrency"]["Default"] == 50
    esm = next(r for r in t["Resources"].values() if r.get("Type") == "AWS::Lambda::EventSourceMapping")
    assert esm["Properties"]["ScalingConfig"]["MaximumConcurrency"] == "MaximumConcurrency"


def test_remediation_events_expire():
    orch, mocks = _make_orchestrator()
    orch._log_remediation_event("111111111111", "AM Enabled", "x", "2026-10-14T00:00:00+00:00")
    item = mocks["db_client"].put_item.call_args.args[1]
    assert isinstance(item["expires_ttl"], int)
    events = _template("00-database.yaml")["Resources"]["HealthEvents"]["Properties"]
    assert events["TimeToLiveSpecification"] == {"AttributeName": "expires_ttl", "Enabled": True}
