"""Per-service content hash and rewrite jitter."""
from __future__ import annotations

import pytest
from boto3.dynamodb.table import BatchWriter
from moto import mock_aws

from tests.unit import collector_harness as h
from tests.unit.test_lambda_collector import handler  # noqa: F401  (fixture)

STATIC = [h.quota("L-S1", usage=False), h.quota("L-S2", 20, usage=False), h.quota("L-NODATA")]


@pytest.fixture
def aws(handler, monkeypatch):
    with mock_aws():
        h.setup(handler, monkeypatch)
        monkeypatch.setattr(handler, "QUOTA_ALERTS_ENABLED", False)
        reads: list[list[str]] = []
        puts: list[str] = []
        real_load = handler.load_previous
        monkeypatch.setattr(handler, "load_previous",
                            lambda db, a, r, sks: reads.append(list(sks)) or real_load(db, a, r, sks))
        real_put = BatchWriter.put_item
        monkeypatch.setattr(BatchWriter, "put_item",
                            lambda self, Item: puts.append(Item["sk"]) or real_put(self, Item=Item))
        handler.reads, handler.puts = reads, puts
        yield handler


def _run(aws, quotas=None, peaks=None):
    aws.reads.clear()
    aws.puts.clear()
    session = h.fake_customer({"ec2": (quotas or STATIC) + [h.quota("L-USED")]},
                              dict({"L-USED": 5}, **(peaks or {})))
    aws.collect_account_quotas(session, h.ACCOUNT, [h.REGION])
    return {r["sk"]: r for r in h.scan("ServiceQuotas")}


def test_identical_second_run_reads_and_writes_no_static_rows(aws):
    first = _run(aws)
    assert set(aws.puts) == {"ec2#L-S1", "ec2#L-S2", "ec2#L-NODATA", "ec2#L-USED"}
    entry = h.region_row()["coverage_service_hashes"]["ec2"]
    assert len(entry.split("|")[0]) == 16
    second = _run(aws)
    assert aws.reads == [["ec2#L-USED"]]
    assert all(not sk.startswith("ec2#L-S") and sk != "ec2#L-NODATA" for sk in aws.puts)
    assert second["ec2#L-S1"]["last_updated"] == first["ec2#L-S1"]["last_updated"]
    row = h.region_row()
    assert row["coverage_service_hashes"]["ec2"] == entry
    assert row["coverage_quotas_unchanged"] >= 3
    assert row["coverage_quotas_collected"] == 4
    assert row["coverage_quotas_without_data"] == 1  # L-NODATA has a metric but no datapoints


def test_changed_limit_rewrites_the_service(aws):
    _run(aws)
    entry = h.region_row()["coverage_service_hashes"]["ec2"]
    changed = [h.quota("L-S1", 999, usage=False)] + STATIC[1:]
    rows = _run(aws, changed)
    assert "ec2#L-S1" in aws.puts and "ec2#L-S2" not in aws.puts  # unchanged rows still skipped
    assert int(rows["ec2#L-S1"]["limit"]) == 999
    assert set(aws.reads[0]) >= {"ec2#L-S1", "ec2#L-S2"}
    new = h.region_row()["coverage_service_hashes"]["ec2"]
    assert new.split("|")[0] != entry.split("|")[0]
    assert new.split("|")[1] == entry.split("|")[1]  # not a full rewrite


def test_due_rewrite_refreshes_last_updated_and_ttl(aws, monkeypatch):
    first = _run(aws)
    # Age the stored rows and the hash past the rewrite threshold (7 d + jitter <= 10.5 d).
    old = "2000-01-01T00:00:00+00:00"
    for sk in first:
        h.table("ServiceQuotas").update_item(
            Key={"pk": f"{h.ACCOUNT}#{h.REGION}", "sk": sk},
            UpdateExpression="SET last_updated = :o", ExpressionAttributeValues={":o": old})
    entry = h.region_row()["coverage_service_hashes"]["ec2"]
    h.table("QuotaWardenRegionConfig").update_item(
        Key={"account_id": h.ACCOUNT, "region": h.REGION},
        UpdateExpression="SET coverage_service_hashes = :m",
        ExpressionAttributeValues={":m": {"ec2": entry.split("|")[0] + "|946684800"}})
    rows = _run(aws)
    assert {"ec2#L-S1", "ec2#L-S2"} <= set(aws.puts)
    assert rows["ec2#L-S1"]["last_updated"] != old
    assert int(rows["ec2#L-S1"]["expires_ttl"]) > int(first["ec2#L-S1"]["expires_ttl"]) - 1
    assert int(h.region_row()["coverage_service_hashes"]["ec2"].split("|")[1]) > 946684800


def test_jitter_spreads_rewrites_over_days(handler):
    days = {handler.rewrite_jitter(f"{i:012d}", "us-east-1", "ec2") // 86400 for i in range(1000)}
    assert len(days) >= 3
    assert all(0 <= d < 4 for d in days)  # < 3.5 days


def test_usage_rows_still_get_daily_history(aws):
    _run(aws)
    rows = _run(aws, peaks={"L-USED": 6})
    assert "ec2#L-USED" in aws.puts
    assert rows["ec2#L-USED"]["history"][-1]["v"] == 6
    assert len(rows["ec2#L-USED"]["history"]) == 1  # same day: replaced


def test_row_unchanged_uses_the_jittered_threshold(handler):
    item = {"sk": "s#q", "value": 1}
    stored = dict(item, last_updated="2026-01-01T00:00:00+00:00")
    now = "2026-01-08T12:00:00+00:00"  # 7.5 days later
    assert not handler.row_unchanged(item, stored, now)
    assert handler.row_unchanged(item, stored, now, 7 * 86400 + 2 * 86400)
