"""Quotas overview returns levels (partner thresholds), trend and advice."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest

from app import create_app
from app import quota_insights as qi
from tests.unit.test_internal_api_auth import TestConfig, _make_session_cookie

ACCOUNT = "123456789012"


@pytest.fixture
def client():
    return create_app(TestConfig).test_client()


def _rows():
    return [
        {"account_id": ACCOUNT, "quota_key": f"ec2#L-1216C47A#us-east-1", "service_code": "ec2",
         "service_name": "EC2", "quota_name": "Running On-Demand Standard vCPUs", "region": "us-east-1",
         "value": Decimal("90"), "limit": Decimal("100"), "is_adjustable": True,
         "trend": "rising", "daily_growth": Decimal("2.5"), "days_to_breach": Decimal("4")},
        {"account_id": ACCOUNT, "quota_key": "vpc#L-F678F1CE#us-east-1", "service_code": "vpc",
         "service_name": "VPC", "quota_name": "VPCs per Region", "region": "us-east-1",
         "value": Decimal("5"), "limit": Decimal("5"), "is_adjustable": False},
        {"account_id": ACCOUNT, "quota_key": "lambda#L-B99A9384#us-east-1", "service_code": "lambda",
         "service_name": "Lambda", "quota_name": "Concurrent executions", "region": "us-east-1",
         "value": Decimal("100"), "limit": Decimal("1000"), "is_adjustable": True},
    ]


@pytest.fixture
def get_overview(client, monkeypatch):
    """Quotas overview for one account whose rows are stored with the table keys."""
    from tests import fixtures_scale as fx
    with fx.scale_env(monkeypatch) as res:
        fx.register(res, ACCOUNT)
        for row in _rows():
            service_code, quota_code, region = row.pop("quota_key").split("#")
            pct = float(row["value"]) / float(row["limit"]) * 100
            fx.put(res, "ServiceQuotas", dict(
                row, pk=f"{ACCOUNT}#{region}", sk=f"{service_code}#{quota_code}",
                usage_pk=fx.level_for(pct), usage_acct=f"{ACCOUNT}#{region}", usage_sk=fx.usage_sk(pct, ACCOUNT, region, service_code, quota_code)))
        client.application.config["READ_MODEL"] = fx.read_model(res)

        def _get(thresholds=qi.DEFAULT_THRESHOLDS):
            client.set_cookie("cognito_session", _make_session_cookie())
            with patch("app.config.Config.QUOTA_THRESHOLDS", thresholds):
                resp = client.get(f"/api/v1/quotawarden-internal/quotas-overview?account_id={ACCOUNT}")
            assert resp.status_code == 200, resp.get_data(as_text=True)
            return resp.get_json()
        yield _get


def test_levels_trend_and_recommendations(get_overview):
    data = get_overview()
    rows = {r["quota_code"]: r for r in data["quotas"]}
    vcpu, vpc, lam = rows["L-1216C47A"], rows["L-F678F1CE"], rows["L-B99A9384"]
    assert vcpu["level"] == "warning" and vcpu["days_to_breach"] == 4.0 and vcpu["trend"] == "rising"
    assert vcpu["recommendation"]["action"] == "request_increase"
    assert vcpu["recommendation"]["suggested_limit"] == 150
    assert vpc["level"] == "critical" and vpc["recommendation"]["action"] == "not_adjustable"
    assert lam["level"] == "ok" and lam["recommendation"] is None
    assert lam["trend"] == "insufficient_data"
    ov = data["overview"]
    assert ov["level_counts"]["critical"] == 1 and ov["level_counts"]["warning"] == 1
    assert ov["breach_within_30_days"] == 1
    assert ov["thresholds"] == {"watch": 70, "warning": 80, "critical": 95}


def test_partner_thresholds_change_levels(get_overview):
    data = get_overview(qi.Thresholds(watch=5, warning=9, critical=99))
    rows = {r["quota_code"]: r for r in data["quotas"]}
    assert rows["L-1216C47A"]["level"] == "warning"
    assert rows["L-B99A9384"]["level"] == "warning"   # 10% >= 9%
    assert rows["L-F678F1CE"]["level"] == "critical"
    assert data["overview"]["thresholds"]["critical"] == 99
