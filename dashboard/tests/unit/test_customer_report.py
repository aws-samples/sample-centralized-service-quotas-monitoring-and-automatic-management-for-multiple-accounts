"""Per-account customer report (HTML download, no scripts, one account only)."""
from __future__ import annotations

from decimal import Decimal

import pytest

from app import create_app
from tests.unit.test_internal_api_auth import TestConfig, _make_session_cookie
from tests.unit.test_web_tier_isolation import REPO

ACCOUNT = "123456789012"
OTHER = "210987654321"
URL = f"/api/v1/quotawarden-internal/accounts/{ACCOUNT}/report"


@pytest.fixture
def client():
    return create_app(TestConfig).test_client()


def _quota(code, value, limit, **extra):
    q = {"account_id": ACCOUNT, "quota_key": f"ec2#{code}#us-east-1", "service_code": "ec2",
         "service_name": "EC2", "quota_name": f"Quota {code}", "region": "us-east-1",
         "value": Decimal(str(value)), "limit": Decimal(str(limit)), "is_adjustable": True}
    q.update(extra)
    return q


def _seed(res, in_scope=True):
    from tests import fixtures_scale as fx
    if in_scope:
        fx.register(res, ACCOUNT)
    else:
        res.Table(fx.PREFIX + "Accounts").delete_item(Key={"account_id": ACCOUNT})
    fx.register(res, OTHER)
    fx.put(res, "QuotaWardenAccountConfig", {
        "account_id": ACCOUNT, "customer_name": "Acme <script>alert(1)</script>",
        "region_gap_status": "gap", "region_gap_regions": [{"region": "eu-central-1", "cost_usd": "13.35"}],
    })
    rows = [
        _quota("L-CRIT", 99, 100),
        _quota("L-WARN", 85, 100),
        _quota("L-SOON", 40, 100, days_to_breach=Decimal("12"), trend="rising"),
        _quota("L-OK", 10, 100),
        _quota("L-OTHER", 99, 100, account_id=OTHER),  # another account's partition: never read
        {"account_id": ACCOUNT, "quota_key": "servicequotas#L-T#us-east-1", "service_code": "servicequotas",
         "quota_name": "Throttle rate for X", "value": Decimal("99"), "limit": Decimal("100")},
    ]
    for q in rows:
        service_code, quota_code, region = q.pop("quota_key").split("#")
        pct = float(q["value"]) / float(q["limit"]) * 100
        fx.put(res, "ServiceQuotas", dict(
            q, pk=f"{q['account_id']}#{region}", sk=f"{service_code}#{quota_code}",
            usage_pk=fx.level_for(pct),
            usage_sk=fx.usage_sk(pct, q["account_id"], region, service_code, quota_code)))
    fx.put(res, "QuotaWardenRegionConfig", {
        "account_id": ACCOUNT, "region": "us-east-1", "coverage_updated_at": "2026-09-01T10:00:00",
        "coverage_status": "incomplete", "coverage_missing_key_quotas": ["VPCs per Region"]})


@pytest.fixture
def report(client, monkeypatch):
    from tests import fixtures_scale as fx
    with fx.scale_env(monkeypatch) as res:
        def _get(url=URL, in_scope=True):
            _seed(res, in_scope)
            client.application.config["READ_MODEL"] = fx.read_model(res)
            client.set_cookie("cognito_session", _make_session_cookie())
            return client.get(url)
        yield _get


def test_report_is_a_scriptless_download(report):
    resp = report()
    assert resp.status_code == 200
    assert resp.mimetype == "text/html"
    assert resp.headers["Content-Disposition"].startswith(f'attachment; filename="quotawarden-report-{ACCOUNT}-')
    assert "default-src 'none'" in resp.headers["Content-Security-Policy"]
    assert "script-src" not in resp.headers["Content-Security-Policy"]
    assert resp.headers["Cache-Control"] == "no-store"
    body = resp.get_data(as_text=True)
    assert "<script" not in body.lower()
    assert "&lt;script&gt;" in body  # account name is escaped
    assert 'http-equiv="Content-Security-Policy"' in body


def test_report_lists_at_risk_quotas_in_order_with_advice(report):
    body = report().get_data(as_text=True)
    crit, warn, soon = body.index("L-CRIT"), body.index("L-WARN"), body.index("L-SOON")
    assert crit < warn < soon
    assert "L-OK" not in body
    assert "Request an increase to 150" in body
    assert "About 12 days to the limit" in body
    assert "servicequotas/home/services/ec2/quotas/L-CRIT" in body


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "https://evil.example/servicequotas"])
def test_report_renders_no_link_for_a_non_console_url(report, monkeypatch, bad):
    from app import quota_insights
    monkeypatch.setattr(quota_insights, "console_url", lambda *_a: bad)
    body = report().get_data(as_text=True)
    assert "Request an increase to 150" in body  # the advice stays
    assert "Open in Service Quotas" not in body
    assert bad not in body
    assert "eu-central-1" in body and "13.35" in body
    assert "VPCs per Region" in body


def test_report_contains_only_this_account(report):
    body = report().get_data(as_text=True)
    assert OTHER not in body and "L-OTHER" not in body
    assert "Throttle rate" not in body


def test_report_rejects_bad_or_unknown_accounts(report):
    assert report("/api/v1/quotawarden-internal/accounts/abc/report").status_code == 400
    assert report(in_scope=False).status_code == 404


def test_report_requires_session(client):
    assert client.get(URL).status_code in (401, 302, 403)


def test_dashboard_links_to_report():
    js = (REPO / "dashboard" / "app" / "static" / "quotawarden.js").read_text()
    assert "/report\" download" in js and "encodeURIComponent(id)" in js
