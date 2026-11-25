"""Every DynamoDB write of the web tier is allowed for the web role.

With ``SeparateScheduler=true`` the dashboard runs as ``WebTaskRole``
(03-iam.yaml). A route whose write that role does not allow fails with HTTP
500 in production only (moto has no IAM), so this test ties the three parts
together:

1. ``WEB_WRITES`` lists, per Flask endpoint, the DynamoDB writes it makes
   (table, action, attribute names). Every endpoint that accepts a non-GET
   method, and the sign-in endpoints, must be listed: a new route fails here
   until its writes are listed.
2. Each write route runs against moto while every DynamoDB call is recorded
   at the botocore level. Each recorded write must be in the route's entry,
   so the list follows the code.
3. Every listed write is allowed by ``WebTaskRole``, conditions included
   (``RecordsResolve`` and ``AmRequestsPut`` are limited to attribute lists).
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from tests import fixtures_scale as fx
from tests.unit import iam_eval
from tests.unit.test_web_tier_isolation import _web_statements

BASE = "/api/v1/quotawarden-internal"

_AM_REQUEST = frozenset({"request_id", "target", "batch_id", "action", "status",
                         "requested_by", "requested_at", "expires_ttl"})
_AM_REQUEST_WITH_MODE = _AM_REQUEST | {"mode"}

# endpoint -> ((logical table, DynamoDB action, attribute names), ...)
WEB_WRITES: dict[str, tuple[tuple[str, str, frozenset], ...]] = {
    "quotawarden.quotawarden_internal_resolve_record": (
        ("QuotaWardenRecords", "UpdateItem", frozenset({
            "account_id", "quota_key", "path_status", "resolved_by", "resolved_at",
            "resolved_note", "resolved_version", "last_updated"})),
        # Cross-instance cache invalidation (services/cache_generation.py).
        ("QuotaWardenAccountConfig", "UpdateItem", frozenset({"account_id", "generation", "updated_at"})),
    ),
    "quotawarden.quotawarden_internal_reopen_record": (
        ("QuotaWardenRecords", "UpdateItem", frozenset({
            "account_id", "quota_key", "path_status", "resolved_version", "reopened_by",
            "reopened_at", "last_updated"})),
        # Cross-instance cache invalidation (services/cache_generation.py).
        ("QuotaWardenAccountConfig", "UpdateItem", frozenset({"account_id", "generation", "updated_at"})),
    ),
    "quotawarden.quotawarden_internal_rename_account": (
        ("QuotaWardenAccountConfig", "UpdateItem", frozenset({"account_id", "custom_name"})),
        # Cross-instance cache invalidation (services/cache_generation.py).
        ("QuotaWardenAccountConfig", "UpdateItem", frozenset({"account_id", "generation", "updated_at"})),
    ),
    "quotawarden.quotawarden_internal_rename_tenant": (
        ("QuotaWardenAccountConfig", "UpdateItem", frozenset({"account_id", "tenant_custom_name"})),
        # Cross-instance cache invalidation (services/cache_generation.py).
        ("QuotaWardenAccountConfig", "UpdateItem", frozenset({"account_id", "generation", "updated_at"})),
    ),
    "quotawarden.quotawarden_internal_toggle_enforce": (
        ("QuotaWardenRegionConfig", "UpdateItem", frozenset({"account_id", "region", "enforce",
                                                            "last_updated"})),
    ),
    "quotawarden.quotawarden_internal_enable_am_region": (
        ("AmRequests", "BatchWriteItem", _AM_REQUEST_WITH_MODE),
    ),
    "quotawarden.quotawarden_internal_disable_am_region": (
        ("AmRequests", "BatchWriteItem", _AM_REQUEST),
    ),
    "actions_api.bulk": (
        ("AmRequests", "BatchWriteItem", _AM_REQUEST_WITH_MODE),
    ),
    "actions_api.collect_now": (
        ("AmRequests", "BatchWriteItem", _AM_REQUEST),
    ),
    "quotawarden.quotawarden_trigger_collect": (
        ("QuotaWardenAccountConfig", "UpdateItem", frozenset({"account_id", "status", "requested_at",
                                                             "requested_by"})),
    ),
    # SNS only: no DynamoDB write.
    "quotawarden.quotawarden_add_subscription": (),
    "quotawarden.quotawarden_remove_subscription": (),
    # Sessions (session_store): sign-in, hourly refresh on any request, logout.
    "cognito_auth.auth_callback": (
        ("Sessions", "PutItem", frozenset({
            "session_id", "refresh_token", "sub", "email", "username", "groups", "created_at",
            "access_expires_at", "expires_at", "expires_ttl", "revoked"})),
        ("Sessions", "UpdateItem", frozenset({"session_id", "access_expires_at", "username",
                                              "email", "groups"})),
    ),
    # Sign-in start: only a signed login cookie, no DynamoDB write.
    "cognito_auth.auth_login": (),
    "cognito_auth.auth_logout": (
        ("Sessions", "UpdateItem", frozenset({"session_id", "revoked", "refresh_token"})),
    ),
}

_WRITE_OPS = ("PutItem", "UpdateItem", "DeleteItem", "BatchWriteItem", "TransactWriteItems")
_EXPR_WORDS = {"SET", "REMOVE", "ADD", "DELETE", "AND", "OR", "NOT", "IN", "BETWEEN",
               "attribute_exists", "attribute_not_exists", "attribute_type", "begins_with",
               "contains", "size", "if_not_exists", "list_append"}
_BARE_NAME = re.compile(r"(?<![#:\w])([A-Za-z_][A-Za-z0-9_]*)")


def _expression_names(params: dict) -> set[str]:
    names = set((params.get("ExpressionAttributeNames") or {}).values())
    for key in ("UpdateExpression", "ConditionExpression"):
        names.update(w for w in _BARE_NAME.findall(params.get(key) or "") if w not in _EXPR_WORDS)
    return names


def _logical(table_name: str) -> str:
    return table_name[len(fx.PREFIX):] if table_name.startswith(fx.PREFIX) else table_name


def _writes_of(op: str, params: dict) -> list[tuple[str, str, frozenset]]:
    if op == "PutItem":
        return [(_logical(params["TableName"]), op, frozenset(params["Item"]))]
    if op in ("UpdateItem", "DeleteItem"):
        attrs = set(params["Key"]) | _expression_names(params)
        return [(_logical(params["TableName"]), op, frozenset(attrs))]
    if op == "BatchWriteItem":
        out = []
        for table, requests in params["RequestItems"].items():
            for r in requests:
                item = (r.get("PutRequest") or {}).get("Item") or (r.get("DeleteRequest") or {}).get("Key")
                out.append((_logical(table), op, frozenset(item)))
        return out
    raise AssertionError(f"unexpected DynamoDB write {op}")


@contextmanager
def _record_writes():
    from botocore.client import BaseClient
    original = BaseClient._make_api_call
    writes: list[tuple[str, str, frozenset]] = []

    def wrapper(self, operation_name, api_params):
        if self.meta.service_model.service_name == "dynamodb" and operation_name in _WRITE_OPS:
            writes.extend(_writes_of(operation_name, api_params))
        return original(self, operation_name, api_params)

    with patch.object(BaseClient, "_make_api_call", wrapper):
        yield writes


def _assert_listed(endpoint: str, writes) -> None:
    listed = WEB_WRITES[endpoint]
    assert writes, f"{endpoint} made no DynamoDB write; list it with ()"
    for table, op, attrs in writes:
        assert any(t == table and o == op and attrs <= a for t, o, a in listed), (
            f"{endpoint} writes {op} {table} {sorted(attrs)}, which WEB_WRITES does not list")


# --- 1. every route is listed ------------------------------------------------------


def _app():
    from app import create_app
    from tests.unit.test_internal_api_auth import TestConfig
    return create_app(TestConfig)


def test_every_write_capable_endpoint_is_listed():
    endpoints = set()
    for rule in _app().url_map.iter_rules():
        methods = (rule.methods or set()) - {"GET", "HEAD", "OPTIONS"}
        if methods or rule.endpoint.startswith("cognito_auth."):
            endpoints.add(rule.endpoint)
    missing = sorted(endpoints - set(WEB_WRITES))
    assert not missing, f"list the DynamoDB writes of {missing} in WEB_WRITES"
    assert not sorted(set(WEB_WRITES) - endpoints), "WEB_WRITES lists endpoints that no longer exist"


# --- 2. the list follows the code ----------------------------------------------------

ACCT = "123456789012"
QKEY = "rds#Subnets per DB subnet group#us-east-1"


@pytest.fixture
def client(monkeypatch):
    from app.models import db_client
    monkeypatch.delenv("QUOTAWARDEN_PAUSED", raising=False)
    with fx.scale_env(monkeypatch) as resource:
        # The write routes' DynamoDBClient reads the Config its module
        # imported (another test may have reloaded app.config).
        cfg = db_client.Config
        monkeypatch.setattr(cfg, "AWS_REGION", "us-east-1", raising=False)
        monkeypatch.setattr(cfg, "TABLE_PREFIX", fx.PREFIX, raising=False)
        for attr in db_client.DynamoDBClient._TABLE_OVERRIDES.values():
            monkeypatch.setattr(cfg, attr, "", raising=False)
        fx.register(resource, ACCT)
        fx.put(resource, "QuotaWardenAccountConfig",
               {"account_id": ACCT, "tenant_id": "t-1", "customer_name": "Example"})
        fx.put(resource, "QuotaWardenRecords", {
            "account_id": ACCT, "quota_key": QKEY, "path_status": "unhappy_path_alert",
            "last_updated": "2026-01-15T00:00:00+00:00", "notified_version": "v1"})
        app = fx.make_app(fx.read_model(resource))
        c = fx.signed_in_client(app)
        c.app_under_test = app
        yield c


def _endpoint(client, path: str) -> str:
    adapter = client.app_under_test.url_map.bind("localhost")
    return adapter.match(path, method="POST")[0]


@pytest.mark.parametrize("path, body", [
    (f"{BASE}/accounts/{ACCT}/records/resolve", {"quota_key": QKEY, "note": "raised"}),
    (f"{BASE}/accounts/{ACCT}/rename", {"custom_name": "Example prod"}),
    (f"{BASE}/accounts/{ACCT}/regions/us-east-1/enforce", {"enforce": True}),
    (f"{BASE}/accounts/{ACCT}/regions/us-east-1/enable-am", {"mode": "notify_only"}),
    (f"{BASE}/accounts/{ACCT}/regions/us-east-1/disable-am", {}),
    (f"{BASE}/accounts/{ACCT}/collect-now", {}),
    (f"{BASE}/bulk", {"action": "set_mode", "mode": "observe", "filter": {"account_ids": [ACCT]}}),
    (f"{BASE}/collect", {}),
])
def test_route_writes_are_listed(client, path, body):
    with _record_writes() as writes:
        resp = client.post(path, json=body)
    assert resp.status_code < 300, (path, resp.status_code, resp.get_data(as_text=True))
    _assert_listed(_endpoint(client, path), writes)


def test_reopen_writes_are_listed(client):
    client.post(f"{BASE}/accounts/{ACCT}/records/resolve", json={"quota_key": QKEY})
    path = f"{BASE}/accounts/{ACCT}/records/reopen"
    with _record_writes() as writes:
        resp = client.post(path, json={"quota_key": QKEY})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    _assert_listed(_endpoint(client, path), writes)


def test_tenant_rename_writes_are_listed(client, monkeypatch):
    from app.api import guards
    monkeypatch.setattr(guards, "account_index", lambda: [{"account_id": ACCT, "tenant_id": "t-1"}])
    path = f"{BASE}/tenants/t-1/rename"
    with _record_writes() as writes:
        resp = client.post(path, json={"custom_name": "Example group"})
    assert resp.status_code == 200 and resp.get_json()["accounts_updated"] == 1
    _assert_listed(_endpoint(client, path), writes)


def test_session_store_writes_are_listed(monkeypatch):
    from app.services import session_store
    with fx.scale_env(monkeypatch) as resource:
        db = session_store.SessionDB.from_read_model(fx.read_model(resource))
        with _record_writes() as signin:
            sid = session_store.create(db, refresh_token="r", sub="s", email="e@example.com",  # nosec B106 - test fixture, not a credential
                                       access_expires_at=1, username="u", groups=["QuotaWardenAdmins"])
            session_store.update_access(db, sid, session_store.get(db, sid), 2)
        with _record_writes() as logout:
            session_store.revoke(db, sid)
    _assert_listed("cognito_auth.auth_callback", signin)
    _assert_listed("cognito_auth.auth_logout", logout)


# --- 3. the web role allows every listed write ----------------------------------------


@pytest.mark.parametrize("endpoint", sorted(WEB_WRITES))
def test_web_role_allows_the_writes_of(endpoint):
    statements = _web_statements()
    for table, op, attrs in WEB_WRITES[endpoint]:
        assert iam_eval.allows(statements, f"dynamodb:{op}", iam_eval.table_arn(table), attributes=attrs), (
            endpoint, table, op, sorted(attrs))


def test_record_grant_is_limited_to_the_resolution_attributes():
    statements = _web_statements()
    arn = iam_eval.table_arn("QuotaWardenRecords")
    resolve = WEB_WRITES["quotawarden.quotawarden_internal_resolve_record"][0][2]
    for extra in ("notified_version", "delivery_slack", "utilization_pct", "jira_ticket_key"):
        assert not iam_eval.allows(statements, "dynamodb:UpdateItem", arn, attributes=resolve | {extra}), extra
    assert not iam_eval.allows(statements, "dynamodb:UpdateItem", arn, attributes=resolve,
                               return_values="ALL_NEW")
    for op in ("PutItem", "DeleteItem", "BatchWriteItem"):
        assert not iam_eval.allows(statements, f"dynamodb:{op}", arn, attributes=resolve), op


def test_am_request_puts_are_limited_to_the_request_attributes():
    statements = _web_statements()
    arn = iam_eval.table_arn("AmRequests")
    assert not iam_eval.allows(statements, "dynamodb:BatchWriteItem", arn,
                               attributes=_AM_REQUEST_WITH_MODE | {"result"})
    assert not iam_eval.allows(statements, "dynamodb:UpdateItem", arn, attributes=_AM_REQUEST)


def test_web_role_writes_no_other_table():
    statements = _web_statements()
    listed = {table for writes in WEB_WRITES.values() for table, _, _ in writes}
    for table in ("Accounts", "AccountScope", "ServiceQuotas", "Summaries", "Outbox", "HealthEvents",
                  "QuotaWardenAssessments"):
        assert table not in listed
        for op in _WRITE_OPS[:4]:
            assert not iam_eval.allows(statements, f"dynamodb:{op}", iam_eval.table_arn(table),
                                       attributes={"account_id"}), (table, op)
