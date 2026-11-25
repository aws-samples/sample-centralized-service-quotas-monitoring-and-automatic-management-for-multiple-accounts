"""ServiceQuotas key, sparse UsageIndex attributes and the 30-day TTL."""
from __future__ import annotations

from datetime import datetime

import pytest
from boto3.dynamodb.conditions import Key
from moto import mock_aws

from tests.unit import collector_harness as h
from tests.unit.test_lambda_collector import handler  # noqa: F401  (fixture)


@pytest.fixture
def aws(handler, monkeypatch):
    with mock_aws():
        h.setup(handler, monkeypatch)
        monkeypatch.setattr(handler, "QUOTA_ALERTS_ENABLED", False)
        yield handler


def _rows():
    return {r["sk"]: r for r in h.scan("ServiceQuotas")}


def test_items_use_the_partition_key_and_keep_the_legacy_key(aws):
    session = h.fake_customer({"ec2": [h.quota("L-A"), h.quota("L-B", usage=False)]}, {"L-A": 50})
    aws.collect_account_quotas(session, h.ACCOUNT, [h.REGION])
    rows = _rows()
    assert set(rows) == {"ec2#L-A", "ec2#L-B"}
    a = rows["ec2#L-A"]
    assert a["pk"] == f"{h.ACCOUNT}#{h.REGION}"
    assert a["account_id"] == h.ACCOUNT and a["region"] == h.REGION
    assert a["quota_key"] == "ec2#L-A#us-east-1"
    stamp = int(datetime.fromisoformat(a["last_updated"]).timestamp())
    assert int(a["expires_ttl"]) == stamp + 30 * 86400


def test_usage_index_only_for_used_or_at_risk_quotas(aws):
    quotas = [h.quota("L-USED"), h.quota("L-ZERO"), h.quota("L-WARN", 10), h.quota("L-NONE", usage=False)]
    session = h.fake_customer({"ec2": quotas}, {"L-USED": 5, "L-ZERO": 0, "L-WARN": 8.5})
    aws.collect_account_quotas(session, h.ACCOUNT, [h.REGION])
    rows = _rows()
    assert rows["ec2#L-USED"]["usage_pk"] == "ok"
    assert rows["ec2#L-WARN"]["usage_pk"] == "warning"
    assert rows["ec2#L-WARN"]["usage_sk"] == f"914.999#{h.ACCOUNT}#us-east-1#ec2#L-WARN"
    for sk in ("ec2#L-ZERO", "ec2#L-NONE"):
        assert "usage_pk" not in rows[sk] and "usage_sk" not in rows[sk] and "usage_acct" not in rows[sk]
    warning = h.table("ServiceQuotas").query(
        IndexName="UsageIndex", KeyConditionExpression=Key("usage_pk").eq("warning"))["Items"]
    assert [r["sk"] for r in warning] == ["ec2#L-WARN"]
    mine = h.table("ServiceQuotas").query(
        IndexName="AccountUsageIndex",
        KeyConditionExpression=Key("usage_acct").eq(f"{h.ACCOUNT}#{h.REGION}"))["Items"]
    assert [r["sk"] for r in mine] == ["ec2#L-USED", "ec2#L-WARN"]


def test_usage_attributes_removed_when_usage_drops(aws, monkeypatch):
    aws.collect_account_quotas(h.fake_customer({"ec2": [h.quota("L-A", 10)]}, {"L-A": 9}),
                               h.ACCOUNT, [h.REGION])
    assert _rows()["ec2#L-A"]["usage_pk"] == "warning"
    aws.collect_account_quotas(h.fake_customer({"ec2": [h.quota("L-A", 10)]}, {"L-A": 0}),
                               h.ACCOUNT, [h.REGION])
    row = _rows()["ec2#L-A"]
    assert row["level"] == "ok"
    assert "usage_pk" not in row and "usage_sk" not in row and "usage_acct" not in row
    assert h.table("ServiceQuotas").query(
        IndexName="UsageIndex", KeyConditionExpression=Key("usage_pk").eq("warning"))["Items"] == []


def test_usage_sort_key_sorts_by_descending_utilization(handler):
    pcts = [151.0, 100.0, 99.9, 50, 0.1, 0, None, 1500]
    keys = [handler.usage_sort_key(p, "1", "r", "s", f"q{i}") for i, p in enumerate(pcts)]
    by_key = [pcts[keys.index(k)] for k in sorted(keys)]
    assert by_key == [1500, 151.0, 100.0, 99.9, 50, 0.1, 0, None]
    assert all(len(k.split("#")[0]) == 7 for k in keys)


def test_storage_keys_ttl(handler):
    item = {"account_id": "1", "region": "r", "service_code": "s", "sk": "s#q",
            "value": 0, "level": "unknown"}
    handler.apply_storage_keys(item, "2026-01-01T00:00:00+00:00")
    from datetime import timezone
    assert item["expires_ttl"] == int(datetime(2026, 1, 31, tzinfo=timezone.utc).timestamp())
    assert "usage_pk" not in item


def test_load_previous_reads_by_partition_and_sort_key(aws):
    h.table("ServiceQuotas").put_item(Item={
        "pk": f"{h.ACCOUNT}#{h.REGION}", "sk": "ec2#L-A", "history": [], "alerted_level": "warning"})
    import boto3
    found = aws.load_previous(boto3.resource("dynamodb", region_name=h.REGION), h.ACCOUNT, h.REGION,
                              ["ec2#L-A", "ec2#L-B"])
    assert list(found) == ["ec2#L-A"] and found["ec2#L-A"]["alerted_level"] == "warning"
