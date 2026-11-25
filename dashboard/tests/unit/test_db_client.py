"""Unit tests for DynamoDB table definitions and DynamoDBClient CRUD operations."""

import boto3
import pytest
from moto import mock_aws

from app.models.db_client import DynamoDBClient
from app.models.tables import TABLE_DEFINITIONS, get_table_names, get_table_definition


# ── Table definitions ────────────────────────────────────────────────

EXPECTED_TABLES = [
    "HealthEvents",
    "ServiceQuotas",
    "QuotaWardenRecords",
    "AccountScope",
    "QuotaWardenAccountConfig",
    "QuotaWardenRegionConfig",
    "QuotaWardenAssessments",
    "Accounts",
    "Summaries",
    "AmRequests",
    "Outbox",
    "Sessions",
]

EXPECTED_GSIS = {
    "HealthEvents": ["EventsByAccount"],
    "QuotaWardenRecords": ["QuotasByStatus"],
    "ServiceQuotas": ["UsageIndex", "AccountUsageIndex"],
    "Accounts": ["ByStatus"],
    "AmRequests": ["ByStatus"],
}


def test_all_tables_defined():
    names = get_table_names()
    assert sorted(names) == sorted(EXPECTED_TABLES)


def test_get_table_definition_returns_correct_keys():
    defn = get_table_definition("QuotaWardenAccountConfig")
    assert defn["KeySchema"] == [{"AttributeName": "account_id", "KeyType": "HASH"}]


def test_get_table_definition_raises_for_unknown():
    with pytest.raises(KeyError):
        get_table_definition("NonExistent")


def test_gsi_definitions_present():
    for table, gsi_names in EXPECTED_GSIS.items():
        defn = TABLE_DEFINITIONS[table]
        actual = [g["IndexName"] for g in defn["GlobalSecondaryIndexes"]]
        assert sorted(actual) == sorted(gsi_names), f"GSI mismatch for {table}"


# ── DynamoDBClient with moto ─────────────────────────────────────────

@pytest.fixture
def db():
    """Provide a DynamoDBClient backed by moto with all tables created."""
    with mock_aws():
        client = DynamoDBClient(profile_name=None, region="us-east-1")
        client.create_tables()
        yield client


def test_create_tables_creates_all(db):
    resource = db._resource
    names = [t.name for t in resource.tables.all()]
    assert sorted(names) == sorted(EXPECTED_TABLES)


def test_create_tables_idempotent(db):
    # calling again should not raise
    created = db.create_tables()
    assert created == []


# ── HealthEvents CRUD ────────────────────────────────────────────────

def test_put_and_query_health_events(db):
    db.put_health_event({
        "event_arn": "arn:aws:health:us-east-1::event/EC2/issue/123",
        "account_id": "123456789012",
        "start_time": "2025-01-15T08:00:00Z",
    })
    from boto3.dynamodb.conditions import Key
    results = db.query("HealthEvents", Key("account_id").eq("123456789012"),
                       index_name="EventsByAccount")
    assert len(results) == 1


# ── ServiceQuotas CRUD ───────────────────────────────────────────────

def test_put_service_quota_uses_the_partition_key_and_usage_index(db):
    """ServiceQuotas key is pk "<account>#<region>" / sk "<svc>#<code>".

    The query helpers move to the new key with the collector.
    """
    from boto3.dynamodb.conditions import Key

    db.put_service_quota({
        "pk": "123456789012#us-east-1",
        "sk": "ec2#L-1216C47A",
        "account_id": "123456789012",
        "region": "us-east-1",
        "quota_key": "ec2#L-1216C47A#us-east-1",
        "quota_name": "Running On-Demand Instances",
        "usage_pk": "warning",
        "usage_sk": "0912.000#123456789012#us-east-1#ec2#L-1216C47A",
    })
    db.put_service_quota({"pk": "123456789012#us-east-1", "sk": "ec2#L-0000", "account_id": "123456789012"})
    assert len(db.query("ServiceQuotas", Key("pk").eq("123456789012#us-east-1"))) == 2
    sparse = db.query("ServiceQuotas", Key("usage_pk").eq("warning"), index_name="UsageIndex")
    assert [r["sk"] for r in sparse] == ["ec2#L-1216C47A"]


def test_service_quota_helpers_use_the_new_key(db, monkeypatch):
    from app.config import Config
    monkeypatch.setattr(Config, "REGION_ALLOWLIST", frozenset({"us-east-1", "eu-west-1"}))
    acct = "123456789012"
    for region, code, value in (("us-east-1", "L-1", 5), ("us-east-1", "L-2", 0),
                                ("eu-west-1", "L-3", 2), ("ap-south-1", "L-4", 9)):
        db.put_service_quota({"account_id": acct, "quota_key": f"ec2#{code}#{region}",
                              "service_code": "ec2", "region": region, "value": value})
    row = db.get_service_quota(acct, "ec2#L-1#us-east-1")
    assert row["pk"] == f"{acct}#us-east-1" and row["sk"] == "ec2#L-1"
    # Only allowlisted regions; the shape (legacy quota_key) is unchanged.
    assert sorted(r["quota_key"] for r in db.query_service_quotas(acct)) == [
        "ec2#L-1#us-east-1", "ec2#L-2#us-east-1", "ec2#L-3#eu-west-1"]
    monkeypatch.setattr(Config, "REGION_ALLOWLIST", frozenset())
    assert db.query_service_quotas(acct) == []


def test_accounts_by_status_index_projects_no_secret(db):
    from boto3.dynamodb.conditions import Key

    db.put_item("Accounts", {
        "account_id": "123456789012", "status": "active", "name": "A",
        "role_arn": "arn:aws:iam::123456789012:role/QuotaWarden-Direct-x",
        "external_id_ct": "Y3Q=",
    })
    rows = db.query("Accounts", Key("status").eq("active"), index_name="ByStatus")
    assert rows and rows[0]["name"] == "A"
    assert "external_id_ct" not in rows[0]


# ── Generic CRUD ─────────────────────────────────────────────────────

def test_get_item_returns_none_for_missing(db):
    assert db.get_item("QuotaWardenAccountConfig", {"account_id": "999999999999"}) is None


def test_delete_item(db):
    db.put_item("QuotaWardenAccountConfig", {"account_id": "111111111111", "customer_name": "Del"})
    db.delete_item("QuotaWardenAccountConfig", {"account_id": "111111111111"})
    assert db.get_item("QuotaWardenAccountConfig", {"account_id": "111111111111"}) is None


# ── put_item_if_changed ──────────────────────────────────────────────

def test_put_item_if_changed_writes_new_record(db):
    """A record that doesn't exist yet should always be written."""
    item = {"account_id": "111111111111", "region": "us-east-1",
            "am_status": "enabled", "am_mode": "notify_and_auto_adjust",
            "last_checked": "2026-01-01T00:00:00Z"}
    wrote = db.put_item_if_changed(
        "QuotaWardenRegionConfig",
        {"account_id": "111111111111", "region": "us-east-1"},
        item,
        change_fields=["am_status", "am_mode"],
    )
    assert wrote is True
    stored = db.get_item("QuotaWardenRegionConfig",
                         {"account_id": "111111111111", "region": "us-east-1"})
    assert stored["am_status"] == "enabled"


def test_put_item_if_changed_skips_write_when_unchanged(db):
    """No full write when change_fields are identical."""
    item = {"account_id": "111111111111", "region": "us-east-1",
            "am_status": "enabled", "am_mode": "notify_and_auto_adjust",
            "last_checked": "2026-01-01T00:00:00Z"}
    db.put_item("QuotaWardenRegionConfig", item)

    # Same am_status and am_mode — should not write
    item2 = {**item, "last_checked": "2026-01-02T00:00:00Z"}
    wrote = db.put_item_if_changed(
        "QuotaWardenRegionConfig",
        {"account_id": "111111111111", "region": "us-east-1"},
        item2,
        change_fields=["am_status", "am_mode"],
    )
    assert wrote is False
    # last_checked should be updated via update_item
    stored = db.get_item("QuotaWardenRegionConfig",
                         {"account_id": "111111111111", "region": "us-east-1"})
    assert stored["last_checked"] == "2026-01-02T00:00:00Z"


def test_put_item_if_changed_writes_when_field_changes(db):
    """Full write occurs when a change_field value differs."""
    item = {"account_id": "222222222222", "region": "eu-west-1",
            "am_status": "disabled", "am_mode": "",
            "last_checked": "2026-01-01T00:00:00Z"}
    db.put_item("QuotaWardenRegionConfig", item)

    item2 = {**item, "am_status": "enabled",
             "am_mode": "notify_and_auto_adjust",
             "last_checked": "2026-01-02T00:00:00Z"}
    wrote = db.put_item_if_changed(
        "QuotaWardenRegionConfig",
        {"account_id": "222222222222", "region": "eu-west-1"},
        item2,
        change_fields=["am_status", "am_mode"],
    )
    assert wrote is True
    stored = db.get_item("QuotaWardenRegionConfig",
                         {"account_id": "222222222222", "region": "eu-west-1"})
    assert stored["am_status"] == "enabled"


def test_put_item_if_changed_account_config(db):
    """Works correctly for single-key tables (QuotaWardenAccountConfig)."""
    item = {"account_id": "333333333333", "support_level": "business",
            "auto_management_status": "enabled",
            "last_checked": "2026-01-01T00:00:00Z"}
    db.put_item("QuotaWardenAccountConfig", item)

    # Same support_level and am_status — no write
    item2 = {**item, "last_checked": "2026-01-02T00:00:00Z"}
    wrote = db.put_item_if_changed(
        "QuotaWardenAccountConfig",
        {"account_id": "333333333333"},
        item2,
        change_fields=["support_level", "auto_management_status"],
    )
    assert wrote is False

    # support_level changes — full write
    item3 = {**item2, "support_level": "enterprise"}
    wrote = db.put_item_if_changed(
        "QuotaWardenAccountConfig",
        {"account_id": "333333333333"},
        item3,
        change_fields=["support_level", "auto_management_status"],
    )
    assert wrote is True
    stored = db.get_item("QuotaWardenAccountConfig", {"account_id": "333333333333"})
    assert stored["support_level"] == "enterprise"


# ── Scale helpers: overrides, update_fields, query_page, scan_projected ──

def test_table_override_takes_a_full_name(db, monkeypatch):
    from app.config import Config
    monkeypatch.setattr(Config, "TABLE_PREFIX", "qg-")
    monkeypatch.setattr(Config, "TABLE_ACCOUNTS", "custom-Accounts")
    assert db._table("Accounts").name == "custom-Accounts"
    assert db._table("Summaries").name == "qg-Summaries"
    monkeypatch.setattr(Config, "TABLE_ACCOUNTS", "")
    assert db._table("Accounts").name == "qg-Accounts"


def test_update_fields_writes_only_changed_attributes(db):
    key = {"account_id": "111122223333", "region": "us-east-1"}
    assert db.update_fields("QuotaWardenRegionConfig", key, {"a": 1, "b": "x"},
                            create_defaults={"created_at": "t0"}) is True
    row = db.get_item("QuotaWardenRegionConfig", key)
    assert row["a"] == 1 and row["b"] == "x" and row["created_at"] == "t0"
    # Nothing differs: no write at all.
    db._table("QuotaWardenRegionConfig").update_item(
        Key=key, UpdateExpression="SET untouched = :u", ExpressionAttributeValues={":u": "keep"})
    row = db.get_item("QuotaWardenRegionConfig", key)
    assert db.update_fields("QuotaWardenRegionConfig", key, {"a": 1, "b": "x"}, existing=row) is False
    # Only the differing attribute is SET; defaults never overwrite.
    assert db.update_fields("QuotaWardenRegionConfig", key, {"a": 2, "b": "x"}, existing=row,
                            create_defaults={"created_at": "t1"}) is True
    row = db.get_item("QuotaWardenRegionConfig", key)
    assert row["a"] == 2 and row["created_at"] == "t0" and row["untouched"] == "keep"


def test_query_page_and_scan_projected(db):
    from boto3.dynamodb.conditions import Attr, Key
    for region in ("eu-west-1", "us-east-1", "us-west-2"):
        db.put_item("QuotaWardenRegionConfig", {"account_id": "111122223333", "region": region,
                                               "enforce": True, "big": "x" * 10})
    items, last = db.query_page("QuotaWardenRegionConfig", Key("account_id").eq("111122223333"),
                                projection=["account_id", "region"], limit=2)
    assert len(items) == 2 and last
    assert all(set(i) == {"account_id", "region"} for i in items)
    rest, last = db.query_page("QuotaWardenRegionConfig", Key("account_id").eq("111122223333"),
                               start_key=last)
    assert len(rest) == 1 and last is None
    rows = db.scan_projected("QuotaWardenRegionConfig", ["account_id", "region"],
                             filter_expression=Attr("region").begins_with("us-"))
    assert sorted(r["region"] for r in rows) == ["us-east-1", "us-west-2"]
    assert all("big" not in r for r in rows)
