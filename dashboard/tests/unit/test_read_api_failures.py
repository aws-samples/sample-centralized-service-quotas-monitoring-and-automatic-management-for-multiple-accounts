"""Read API failure mode and data-changing cases (each test has its own seed)."""

from __future__ import annotations

import csv
import io
import logging

import pytest

from tests import fixtures_scale as fx

BASE = "/api/v1/quotawarden-internal"


def _env(res, info):
    model = fx.read_model(res)
    app = fx.make_app(model)
    return res, info, model, app, fx.signed_in_client(app)


def _csv(resp):
    return list(csv.reader(io.StringIO(resp.get_data(as_text=True))))


@pytest.fixture
def fresh_env(monkeypatch):
    """A private seed for tests that change or delete data."""
    with fx.scale_env(monkeypatch) as res:
        yield _env(res, fx.seed(res, accounts=12))


def test_summary_shape(fresh_env):
    res, info, _, _, client = fresh_env
    res.Table(fx.PREFIX + "QuotaWardenAccountConfig").put_item(Item={
        "account_id": "_collection_status", "last_cycle_completed_at": fx.NOW.isoformat(),
        "last_cycle_status": "partial", "last_cycle_issues": ["one region failed"]})
    res.Table(fx.PREFIX + "QuotaWardenAccountConfig").put_item(Item={
        "account_id": "_collect_request", "status": "pending", "requested_at": fx.NOW.isoformat()})
    data = client.get(f"{BASE}/summary").get_json()
    assert data["portfolio"]["accounts"] == len(info["registered"])
    assert data["portfolio"]["quotas_by_level"]["critical"] == info["quotas_by_level"]["critical"]
    assert data["last_collection"] == fx.NOW.isoformat()
    assert data["freshness"]["cycle_status"] == "partial"
    assert data["freshness"]["cycle_issues"] == ["one region failed"]
    assert data["collect_status"]["status"] == "pending"
    assert data["mode"] in ("observe", "notify_only", "notify_and_adjust")
    assert set(data["thresholds"]) == {"watch", "warning", "critical"}
    assert data["regions"] == sorted(fx.REGIONS)
    assert 0 < len(data["top_quotas"]) <= 10 and data["top_quotas"][0]["level"] == "critical"
    assert len(data["needs_attention"]) <= 20


def test_read_failure_is_503_with_retry_after_and_log(fresh_env, caplog):
    res, _, _, _, client = fresh_env
    res.Table(fx.PREFIX + "ServiceQuotas").delete()
    with caplog.at_level(logging.WARNING):
        resp = client.get(f"{BASE}/quotas")
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "5"
    assert resp.get_json()["error"]["code"] == 503
    assert "QW_READ_FAILED route=/api/v1/quotawarden-internal/quotas source=ServiceQuotas" in caplog.text


def test_accounts_table_unreadable_without_fallback_is_503(fresh_env, caplog):
    """Accounts table unreadable and no _direct_scope row: 503, never an empty list."""
    res, info, _, _, client = fresh_env
    res.Table(fx.PREFIX + "AccountScope").delete_item(Key={"account_id": "_direct_scope"})
    res.Table(fx.PREFIX + "Accounts").delete()
    with caplog.at_level(logging.WARNING):
        resp = client.get(f"{BASE}/accounts")
    assert resp.status_code == 503, resp.get_data(as_text=True)[:300]
    assert "QW_READ_FAILED" in caplog.text and "source=Accounts" in caplog.text
    assert client.get(f"{BASE}/accounts/{info['registered'][0]}").status_code == 503


def test_export_streams_each_type(fresh_env):
    res, info, _, _, client = fresh_env
    aid = info["registered"][0]
    res.Table(fx.PREFIX + "QuotaWardenAccountConfig").update_item(
        Key={"account_id": aid}, UpdateExpression="SET customer_name = :n",
        ExpressionAttributeValues={":n": "=HYPERLINK(\"http://x\")"})
    resp = client.get(f"{BASE}/export")
    assert resp.is_streamed and resp.mimetype == "text/csv"
    rows = _csv(resp)
    assert rows[0][0] == "account_id" and len(rows) == 2 + len(info["registered"])
    bad = next(r for r in rows if r[0] == aid)
    assert bad[1].startswith("'=")

    quotas = client.get(f"{BASE}/export?type=quotas&account_id={aid}")
    assert quotas.is_streamed
    qrows = _csv(quotas)
    assert qrows[0][:3] == ["account_id", "account_name", "region"] and len(qrows) == 12
    assert {r[0] for r in qrows[1:-1]} == {aid} and qrows[-1] == ["#rows", "10"]
    qq = _csv(client.get(f"{BASE}/export?type=quotas&q=concurrent"))
    assert len(qq) > 2 and all("Concurrent" in r[6] for r in qq[1:-1])

    recs = _csv(client.get(f"{BASE}/export?type=records&path_status=unhappy_path_alert"))
    assert recs[0][0] == "account_id" and len(recs) - 2 == info["records_by_path_status"]["unhappy_path_alert"]
    assert _csv(client.get(f"{BASE}/export?type=events")) == _csv(client.get(f"{BASE}/export?type=records"))
    assert client.get(f"{BASE}/export?type=nope").status_code == 400


@pytest.mark.parametrize("table,path", [
    ("QuotaWardenRecords", "records"), ("QuotaWardenRecords", "events"),
    ("QuotaWardenRegionConfig", "coverage"), ("Summaries", "summary"),
    ("QuotaWardenAccountConfig", "accounts"), ("QuotaWardenAssessments", "assessment/{a}"),
    ("ServiceQuotas", "accounts/{a}/report"), ("QuotaWardenRecords", "accounts/{a}"),
    ("QuotaWardenRegionConfig", "accounts/{a}/regions"), ("ServiceQuotas", "export?type=quotas"),
])
def test_no_read_path_answers_an_error_with_an_empty_list(fresh_env, table, path):
    res, info, _, _, client = fresh_env
    res.Table(fx.PREFIX + table).delete()
    resp = client.get(f"{BASE}/" + path.format(a=info["registered"][0]))
    assert resp.status_code == 503, resp.get_data(as_text=True)[:300]
