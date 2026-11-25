"""Summaries, Outbox quota alerts with a silent first-run baseline
and EMF metrics without the AccountId dimension."""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from boto3.dynamodb.conditions import Key
from moto import mock_aws

from tests.unit import collector_harness as h
from tests.unit.test_lambda_collector import handler  # noqa: F401  (fixture)


@pytest.fixture
def aws(handler, monkeypatch):
    with mock_aws():
        h.setup(handler, monkeypatch, regions=("us-east-1", "eu-west-1"))
        monkeypatch.setattr(handler, "QUOTA_ALERTS_ENABLED", True)
        yield handler


def _summaries() -> dict[str, dict]:
    items = h.table("Summaries").query(KeyConditionExpression=Key("scope").eq(f"acct#{h.ACCOUNT}"))["Items"]
    return {i["kind"]: i for i in items}


def _outbox() -> list[dict]:
    return sorted(h.scan("Outbox"), key=lambda i: i["sk"])


def _collect(aws, quotas, peaks, region="us-east-1", **kw):
    session = h.fake_customer({"ecs": quotas}, peaks, **kw)
    return aws.collect_account_quotas(session, h.ACCOUNT, [region])


def test_region_and_account_summaries_match_the_rows(aws):
    quotas = [h.quota(f"L-{i:02d}", 100) for i in range(25)] + [h.quota("L-NONE", usage=False)]
    peaks = {f"L-{i:02d}": i * 4 for i in range(25)}  # 0..96 %
    _collect(aws, quotas, peaks)
    region = _summaries()["region#us-east-1"]
    assert region["counts"] == {"critical": 1, "warning": 4, "watch": 2, "ok": 18, "no_data": 1}
    assert len(region["top"]) == 20
    pcts = [float(r["utilization_pct"]) for r in region["top"]]
    assert pcts == sorted(pcts, reverse=True) and pcts[0] == 96.0
    assert set(region["top"][0]) >= {"service_code", "quota_code", "quota_name", "value", "limit",
                                     "utilization_pct", "level"}
    assert region["services_total"] == 1 and region["services_ok"] == 1
    assert region["failed_services"] == [] and region["coverage_status"] == "complete"
    assert int(region["expires_ttl"]) > 0 and region["last_collected_at"]
    # A second region rolls up into the account item.
    _collect(aws, [h.quota("L-X", 10)], {"L-X": 9.9}, region="eu-west-1")
    account = _summaries()["account"]
    assert account["counts"]["critical"] == 2 and account["counts"]["ok"] == 18
    assert account["worst_level"] == "critical"
    assert account["regions_total"] == 2 and account["regions_complete"] == 2
    assert account["last_collected_at"] == _summaries()["region#eu-west-1"]["last_collected_at"]


def test_region_outside_the_allowlist_is_not_rolled_up(aws, monkeypatch):
    h.table("Summaries").put_item(Item={"scope": f"acct#{h.ACCOUNT}", "kind": "region#ap-south-1",
                                        "counts": {"critical": 5}, "coverage_status": "complete",
                                        "last_collected_at": "2000"})
    _collect(aws, [h.quota("L-A")], {"L-A": 1})
    account = _summaries()["account"]
    assert account["counts"]["critical"] == 0 and account["regions_total"] == 1


def test_summary_failure_never_fails_the_job(aws, monkeypatch):
    monkeypatch.setattr(aws, "TABLE_SUMMARIES", "missing-table")
    result = _collect(aws, [h.quota("L-A")], {"L-A": 1})
    assert result["records_collected"] == 1


def test_first_run_is_a_silent_baseline_then_alerts(aws):
    quotas = [h.quota("L-A", 10), h.quota("L-B", 10)]
    _collect(aws, quotas, {"L-A": 9, "L-B": 1})
    items = _outbox()
    assert [i["kind"] for i in items] == ["baseline"]
    assert items[0]["payload"]["warning"] == 1 and items[0]["payload"]["critical"] == 0
    assert items[0]["pk"] == "channel#sns" and items[0]["sent"] is False
    rows = {r["sk"]: r for r in h.scan("ServiceQuotas")}
    assert rows["ecs#L-A"]["alerted_level"] == "warning"
    # Second run: L-B rises to warning -> one quota_alert, nothing for L-A.
    _collect(aws, quotas, {"L-A": 9, "L-B": 8.5})
    items = _outbox()
    alerts = [i for i in items if i["kind"] == "quota_alert"]
    assert len(items) == 2 and len(alerts) == 1
    assert [a["quota_code"] for a in alerts[0]["payload"]["alerts"]] == ["L-B"]
    assert alerts[0]["severity"] == "warning" and alerts[0]["account_id"] == h.ACCOUNT
    assert int(alerts[0]["expires_ttl"]) - int(h.scan("ServiceQuotas")[0]["expires_ttl"]) < 0


def test_outbox_failure_leaves_alerted_level_unchanged(aws, monkeypatch):
    quotas = [h.quota("L-A", 10)]
    _collect(aws, quotas, {"L-A": 1})  # baseline, nothing pending
    monkeypatch.setattr(aws, "TABLE_OUTBOX", "missing-table")
    _collect(aws, quotas, {"L-A": 9})
    row = h.scan("ServiceQuotas")[0]
    assert row["level"] == "warning" and row["alerted_level"] == ""
    monkeypatch.setattr(aws, "TABLE_OUTBOX", "Outbox")
    _collect(aws, quotas, {"L-A": 9})
    assert h.scan("ServiceQuotas")[0]["alerted_level"] == "warning"
    assert [i["kind"] for i in _outbox()] == ["baseline", "quota_alert"]


def test_collector_never_publishes_sns(aws):
    with patch.object(aws.boto3, "client", wraps=aws.boto3.client) as client:
        _collect(aws, [h.quota("L-A", 10)], {"L-A": 9.9})
    assert "sns" not in [c.args[0] for c in client.call_args_list]
    with open(aws.__file__) as f:
        assert ".publish(" not in f.read()


def test_emf_metric_has_no_account_dimension(handler, capsys):
    with patch.object(handler.boto3, "client") as client:
        handler._emit_metric("QuotaCollectionSuccess", "111111111111")
    client.assert_not_called()
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    cwm = line["_aws"]["CloudWatchMetrics"][0]
    assert cwm["Namespace"] == "QuotaWarden" and cwm["Dimensions"] == [[]]
    assert cwm["Metrics"] == [{"Name": "QuotaCollectionSuccess", "Unit": "Count"}]
    assert line["QuotaCollectionSuccess"] == 1 and line["AccountId"] == "111111111111"
    with open(handler.__file__) as f:
        assert "put_metric_data" not in f.read()
