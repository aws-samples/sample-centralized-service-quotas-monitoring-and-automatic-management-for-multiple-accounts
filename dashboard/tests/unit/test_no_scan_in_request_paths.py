"""No GET request path reads DynamoDB with Scan.

Every GET rule under /api/v1/quotawarden-internal/ and the three API-key
routes is called on a 30-account seed with Scan forbidden at every layer
(boto3, DynamoDBClient.scan, read_cache.scan).
"""

from __future__ import annotations

from app.api.cognito_auth import is_api_key_path
from tests import fixtures_scale as fx

INTERNAL = "/api/v1/quotawarden-internal/"


def _get_rules(app):
    rules = []
    for rule in app.url_map.iter_rules():
        if "GET" not in rule.methods:
            continue
        path = rule.rule
        if path.startswith(INTERNAL) or path in ("/api/v1/quotawarden/summary", "/api/v1/quotawarden/export",
                                                  "/api/v1/accounts/<account_id>/quotawarden"):
            rules.append(rule)
    return sorted(rules, key=lambda r: r.rule)


BATCH_ID = "00000000-0000-4000-8000-000000000001"


def _fill(rule, account):
    values = {"account_id": account, "batch_id": BATCH_ID}
    path = rule.rule
    for arg in rule.arguments:
        if arg not in values:
            raise AssertionError(f"no test value for <{arg}> in {rule.rule}")
        path = path.replace(f"<{arg}>", values[arg])
    return path


def test_every_get_rule_runs_without_scan(monkeypatch):
    with fx.scale_env(monkeypatch) as res:
        info = fx.seed(res, accounts=30)
        fx.put(res, "AmRequests", {"request_id": BATCH_ID, "target": info["registered"][0] + "#*",
                                   "status": "done", "requested_at": "2026-01-01T00:00:00+00:00"})
        app = fx.make_app(fx.read_model(res))
        client = fx.signed_in_client(app)
        rules = _get_rules(app)
        assert len(rules) >= 15
        called = []
        for rule in rules:
            path = _fill(rule, info["registered"][0])
            headers = {"X-API-Key": "test-api-key"} if is_api_key_path(path) else {}
            with fx.forbid_scan(), fx.count_calls() as log:
                resp = client.get(path, headers=headers)
                resp.get_data()  # drain streamed responses inside the guard
            assert resp.status_code == 200, f"{path}: {resp.status_code} {resp.get_data(as_text=True)[:200]}"
            assert "Scan" not in log.ops(), path
            called.append(rule.rule)
        for expected in ("accounts", "quotas", "summary", "records", "events", "coverage", "export", "me"):
            assert INTERNAL + expected in called
        assert "/api/v1/quotawarden/summary" in called


def test_no_scan_calls_in_api_sources():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "app" / "api"
    offenders = [f.name for f in root.rglob("*.py") if ".scan(" in f.read_text()]
    assert offenders == []
