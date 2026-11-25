"""The scale fixture builds the tables and seeds what it reports."""

from __future__ import annotations

import pytest

from tests import fixtures_scale as fx


@pytest.fixture
def resource(monkeypatch):
    with fx.scale_env(monkeypatch) as res:
        yield res


def _describe(resource, logical):
    return resource.meta.client.describe_table(TableName=fx.PREFIX + logical)["Table"]


def _keys(schema):
    return [(k["AttributeName"], k["KeyType"]) for k in schema]


def test_contract_key_schemas_and_indexes(resource):
    acc = _describe(resource, "Accounts")
    assert _keys(acc["KeySchema"]) == [("account_id", "HASH")]
    (by_status,) = acc["GlobalSecondaryIndexes"]
    assert by_status["IndexName"] == "ByStatus"
    assert _keys(by_status["KeySchema"]) == [("status", "HASH"), ("account_id", "RANGE")]
    # Same projection as 00-database.yaml: public fields, never the ciphertext.
    assert by_status["Projection"]["ProjectionType"] == "INCLUDE"
    assert not {"external_id_ct", "external_id_prev_ct"} & set(by_status["Projection"]["NonKeyAttributes"])


def test_forbid_scan_refuses_accounts_base_table_reads(resource):
    """The web role is denied every read of the Accounts base table (03-iam.yaml)."""
    table = resource.Table(fx.PREFIX + "Accounts")
    with fx.forbid_scan():
        table.query(IndexName="ByStatus", KeyConditionExpression="#s = :a",
                    ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":a": "active"})
        for call in (lambda: table.get_item(Key={"account_id": "900000000001"}),
                     lambda: resource.batch_get_item(RequestItems={
                         fx.PREFIX + "Accounts": {"Keys": [{"account_id": "900000000001"}]}}),
                     lambda: table.query(KeyConditionExpression="account_id = :a",
                                         ExpressionAttributeValues={":a": "900000000001"})):
            with pytest.raises(fx.ScanForbidden):
                call()

    sq = _describe(resource, "ServiceQuotas")
    assert _keys(sq["KeySchema"]) == [("pk", "HASH"), ("sk", "RANGE")]
    usage, acct = sorted(sq["GlobalSecondaryIndexes"], key=lambda g: g["IndexName"] != "UsageIndex")
    assert acct["IndexName"] == "AccountUsageIndex"
    assert _keys(acct["KeySchema"]) == [("usage_acct", "HASH"), ("sk", "RANGE")]
    assert usage["IndexName"] == "UsageIndex"
    assert _keys(usage["KeySchema"]) == [("usage_pk", "HASH"), ("usage_sk", "RANGE")]
    assert usage["Projection"]["ProjectionType"] == "ALL"

    assert _keys(_describe(resource, "Summaries")["KeySchema"]) == [("scope", "HASH"), ("kind", "RANGE")]
    am = _describe(resource, "AmRequests")
    assert _keys(am["KeySchema"]) == [("request_id", "HASH"), ("target", "RANGE")]
    assert _keys(am["GlobalSecondaryIndexes"][0]["KeySchema"]) == [("status", "HASH"), ("requested_at", "RANGE")]
    assert _keys(_describe(resource, "Sessions")["KeySchema"]) == [("session_id", "HASH")]
    rec = _describe(resource, "QuotaWardenRecords")
    assert rec["GlobalSecondaryIndexes"][0]["IndexName"] == "QuotasByStatus"
    he = _describe(resource, "HealthEvents")
    assert he["GlobalSecondaryIndexes"][0]["IndexName"] == "EventsByAccount"
    for logical in ("QuotaWardenAccountConfig", "QuotaWardenRegionConfig", "QuotaWardenAssessments", "AccountScope"):
        assert _describe(resource, logical)["TableName"] == fx.PREFIX + logical


def _count(resource, logical):
    return resource.meta.client.scan(TableName=fx.PREFIX + logical, Select="COUNT")["Count"]


def test_seed_counts(resource):
    info = fx.seed(resource, accounts=50)
    assert len(info["accounts"]) == 50
    assert all(a.startswith("9000000") and len(a) == 12 for a in info["accounts"])
    removed = [a for i, a in enumerate(info["accounts"]) if fx.status_for(i) == "removed"]
    assert len(info["registered"]) == 50 - len(removed)
    assert _count(resource, "Accounts") == 50
    assert _count(resource, "ServiceQuotas") == 50 * (10 + 2)
    assert _count(resource, "Summaries") == 50 * (len(fx.REGIONS) + 1) + 1
    assert _count(resource, "QuotaWardenRegionConfig") == 50 * len(fx.REGIONS)
    assert _count(resource, "QuotaWardenRecords") == info["records"] == 100
    assert _count(resource, "HealthEvents") == 50
    assert sum(info["quotas_by_level"].values()) == len(info["registered"]) * 10
    assert info["incomplete_regions"]


def test_usage_index_is_sparse_and_ordered(resource):
    fx.seed(resource, accounts=10)
    table = resource.Table(fx.PREFIX + "ServiceQuotas")
    total = 0
    for level in fx.LEVELS:
        items = table.query(IndexName="UsageIndex",
                            KeyConditionExpression="usage_pk = :l",
                            ExpressionAttributeValues={":l": level})["Items"]
        pcts = [float(i["utilization_pct"]) for i in items]
        assert pcts == sorted(pcts, reverse=True)
        total += len(items)
    assert total == 10 * 10  # zero-usage rows are not in the index


def test_forbid_scan_blocks_every_scan_path(resource):
    from app.models.db_client import DynamoDBClient
    from app.services import read_cache
    with fx.forbid_scan():
        with pytest.raises(fx.ScanForbidden):
            resource.meta.client.scan(TableName=fx.PREFIX + "Accounts")
        with pytest.raises(fx.ScanForbidden):
            DynamoDBClient().scan("Accounts")
        with pytest.raises(fx.ScanForbidden):
            read_cache.scan(object(), "Accounts")


def test_count_calls_records_operations(resource):
    fx.seed(resource, accounts=3)
    with fx.count_calls() as log:
        resource.Table(fx.PREFIX + "Accounts").get_item(Key={"account_id": fx.account_id(0)})
    assert log.ops() == ["GetItem"]
    assert log.items_read == 1
