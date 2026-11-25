"""Account registry (Accounts table, KMS-encrypted ExternalIds)."""
from __future__ import annotations

import base64

import boto3
import pytest
from moto import mock_aws

from app import direct_accounts as da
from app.config import Config
from app.direct_role_mapping import DirectRoleMappingError
from app.models.db_client import DynamoDBClient
from app.models.tables import TABLE_DEFINITIONS

STACK = "qg-test"
ACCT = "111122223333"
ROLE = f"arn:aws:iam::{ACCT}:role/QuotaWarden-Direct-Collector"
SECRET = "ext-id-value-0123456789"  # nosec B105 - test fixture, not a credential


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(Config, "TABLE_PREFIX", "")
    monkeypatch.setattr(Config, "TABLE_ACCOUNTS", "")
    monkeypatch.setattr(Config, "STACK_NAME", STACK)
    monkeypatch.setattr(Config, "EXTERNAL_ID_KEY_ALIAS", f"alias/{STACK}-externalid")
    monkeypatch.setattr(Config, "DIRECT_ROLE_NAME_PREFIX", "QuotaWarden-Direct-")
    with mock_aws():
        kms = boto3.client("kms", region_name="us-east-1")
        key_id = kms.create_key()["KeyMetadata"]["KeyId"]
        kms.create_alias(AliasName=f"alias/{STACK}-externalid", TargetKeyId=key_id)
        ddb = boto3.client("dynamodb", region_name="us-east-1")
        d = TABLE_DEFINITIONS["Accounts"]
        ddb.create_table(
            TableName="Accounts", KeySchema=d["KeySchema"],
            AttributeDefinitions=d["AttributeDefinitions"],
            GlobalSecondaryIndexes=d["GlobalSecondaryIndexes"], BillingMode="PAY_PER_REQUEST",
        )
        yield DynamoDBClient(region="us-east-1"), kms


def _put(db, kms, account_id=ACCT, status="active", role_arn=None, secret=SECRET, prev=None, **extra):
    item = {
        "account_id": account_id, "status": status,
        "role_arn": role_arn or f"arn:aws:iam::{account_id}:role/QuotaWarden-Direct-Collector",
        "name": "Example", "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "external_id_ct": da.encrypt_external_id(kms, STACK, account_id, secret),
        **extra,
    }
    if prev:
        item["external_id_prev_ct"] = da.encrypt_external_id(kms, STACK, account_id, prev)
        item["rotation_started_at"] = "2026-01-02T00:00:00+00:00"
    db.put_item("Accounts", item)
    return item


def test_round_trip(env):
    db, kms = env
    item = _put(db, kms, am_mode="notify_only")
    assert SECRET not in item["external_id_ct"]
    entry = da.get_entry(db, ACCT, kms)
    assert entry.account_id == ACCT and entry.role_arn == ROLE
    assert entry.external_id == SECRET and entry.external_id_prev == ""
    assert entry.am_mode == "notify_only" and entry.name == "Example"


def test_wrong_encryption_context_fails_closed(env):
    db, kms = env
    # Ciphertext made for another account cannot be replayed on this one.
    other = da.encrypt_external_id(kms, STACK, "444455556666", SECRET)
    _put(db, kms)
    db.update_item("Accounts", {"account_id": ACCT}, "SET external_id_ct = :c", {":c": other})
    with pytest.raises(DirectRoleMappingError) as exc:
        da.get_entry(db, ACCT, kms)
    assert ACCT in str(exc.value) and SECRET not in str(exc.value)


def test_wrong_stack_context_fails_closed(env, monkeypatch):
    db, kms = env
    _put(db, kms)
    monkeypatch.setattr(Config, "STACK_NAME", "another-stack")
    with pytest.raises(DirectRoleMappingError):
        da.get_entry(db, ACCT, kms)


@pytest.mark.parametrize("status", ["paused", "removed"])
def test_inactive_accounts_refused(env, status):
    db, kms = env
    _put(db, kms, status=status)
    with pytest.raises(DirectRoleMappingError, match="not active"):
        da.get_entry(db, ACCT, kms)


def test_missing_account_refused(env):
    db, kms = env
    with pytest.raises(DirectRoleMappingError, match="not registered"):
        da.get_entry(db, ACCT, kms)


@pytest.mark.parametrize("role_arn", [
    "arn:aws:iam::999988887777:role/QuotaWarden-Direct-Collector",  # other account
    f"arn:aws:iam::{ACCT}:role/Admin",                              # no prefix
    "not-an-arn",
])
def test_invalid_role_arn_refused_without_leaking_the_external_id(env, role_arn):
    db, kms = env
    _put(db, kms, role_arn=role_arn)
    with pytest.raises(DirectRoleMappingError) as exc:
        da.get_entry(db, ACCT, kms)
    assert SECRET not in str(exc.value)


def test_missing_ciphertext_refused(env):
    db, kms = env
    _put(db, kms)
    db._table("Accounts").update_item(Key={"account_id": ACCT}, UpdateExpression="REMOVE external_id_ct")
    with pytest.raises(DirectRoleMappingError, match="no ExternalId"):
        da.get_entry(db, ACCT, kms)


def test_garbage_ciphertext_refused(env):
    db, kms = env
    _put(db, kms)
    bogus = base64.b64encode(b"not a kms blob").decode()
    db.update_item("Accounts", {"account_id": ACCT}, "SET external_id_ct = :c", {":c": bogus})
    with pytest.raises(DirectRoleMappingError, match="decrypt"):
        da.get_entry(db, ACCT, kms)


def test_previous_external_id_returned_during_rotation(env):
    db, kms = env
    _put(db, kms, secret="new-external-id-0001", prev="old-external-id-0001")  # nosec B106 - test fixture, not a credential
    entry = da.get_entry(db, ACCT, kms)
    assert entry.external_id == "new-external-id-0001"
    assert entry.external_id_prev == "old-external-id-0001"


def test_public_reads_never_return_secrets(env):
    db, kms = env
    _put(db, kms, prev="old-external-id-0001", tags={"team": "a"})
    _put(db, kms, account_id="444455556666", status="paused")
    _put(db, kms, account_id="777788889999", status="removed")
    active = da.list_public(db)
    assert [i["account_id"] for i in active] == [ACCT]
    for item in active + da.list_public(db, "paused") + [da.get_public(db, ACCT)]:
        assert not [k for k in item if k.startswith(("external_id", "rotation"))]
        assert set(item) <= {"account_id", "status", *da.PUBLIC_FIELDS}
    assert active[0]["tags"] == {"team": "a"}
    assert da.get_public(db, "444455556666")["status"] == "paused"
    assert da.get_public(db, "777788889999") is None
    assert da.registered_ids(db) == [ACCT, "444455556666"]


def test_list_public_paginates(env, monkeypatch):
    db, kms = env
    for n in range(5):
        _put(db, kms, account_id=f"10000000000{n}")
    original = db.query_page
    calls = []

    def small_pages(*args, **kwargs):
        calls.append(kwargs.get("start_key"))
        return original(*args, **{**kwargs, "limit": 2})

    monkeypatch.setattr(db, "query_page", small_pages)
    assert len(da.list_public(db)) == 5
    assert len(calls) >= 3


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_registry_cache_ttl_and_miss_refresh():
    clock = _Clock()
    loads = []
    data = {"111122223333": {"account_id": "111122223333"}}

    def loader(_db):
        loads.append(clock.now)
        return dict(data)

    cache = da.RegistryCache(object(), ttl=300, miss_refresh=30, loader=loader, clock=clock)
    assert "111122223333" in cache and len(loads) == 1
    # A miss within miss_refresh does not reload.
    clock.now = 10
    assert cache.get("444455556666") is None and len(loads) == 1
    # A new account is seen on the first miss after miss_refresh.
    data["444455556666"] = {"account_id": "444455556666"}
    clock.now = 31
    assert cache.get("444455556666") is not None and len(loads) == 2
    # Hits do not reload until the TTL.
    clock.now = 300
    assert "111122223333" in cache and len(loads) == 2
    # A removed account disappears after the TTL.
    del data["111122223333"]
    clock.now = 332
    assert cache.get("111122223333") is None and len(loads) == 3
    assert cache.ids() == ["444455556666"]
    cache.invalidate()
    cache.ids()
    assert len(loads) == 4


def test_registry_cache_default_loader_reads_active_accounts(env):
    db, kms = env
    _put(db, kms)
    _put(db, kms, account_id="444455556666", status="paused")
    cache = da.RegistryCache(db)
    assert ACCT in cache and "444455556666" not in cache
    assert "external_id_ct" not in cache.get(ACCT)
