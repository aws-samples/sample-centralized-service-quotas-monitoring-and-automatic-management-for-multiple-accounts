"""Follow-up hardening: CSP sources, console links, input length caps and
the fail-closed Collect Now cooldown."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError

from app.api import guards
from tests.unit.test_internal_api_auth import TestConfig, sign_in

APP_DIR = Path(__file__).resolve().parents[2] / "app"


# --- CSP --------------------------------------------------------------------------

def test_csp_has_no_third_party_style_or_font_source():
    from app.security_headers import CONTENT_SECURITY_POLICY as csp
    directives = {}
    for part in csp.split(";"):
        words = part.split()
        if words:
            directives[words[0]] = words[1:]
    assert directives["style-src"] == ["'self'", "'unsafe-inline'"]
    assert directives["font-src"] == ["'self'", "data:"]
    assert not re.search(r"https?://", csp)


def test_no_template_script_or_stylesheet_loads_from_cdnjs():
    files = [p for ext in ("*.html", "*.js", "*.css") for p in APP_DIR.rglob(ext)]
    assert files
    for path in files:
        assert "cdnjs" not in path.read_text(encoding="utf-8"), path


# --- console links ----------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "javascript:alert(1)",
    "JavaScript:alert(1)",
    "https://evil.example/servicequotas",
    "https://console.aws.amazon.com.evil.example/x",
    "https://x@evil.example/.console.aws.amazon.com/",
    "http://us-east-1.console.aws.amazon.com/servicequotas",
    "https://us-east-1.console.aws.amazon.com/servicequotas\n",
    "", None, 42,
])
def test_non_console_urls_are_dropped(url):
    from app.api.quotawarden import _safe_console_url
    assert _safe_console_url(url) == ""


def test_console_url_is_kept():
    from app.api.quotawarden import _safe_console_url
    url = ("https://us-east-1.console.aws.amazon.com/servicequotas/home/services/ec2/"
           "quotas/L-1216C47A?region=us-east-1")
    assert _safe_console_url(url) == url


def _insight(region="us-east-1"):
    from app import quota_insights as qi
    from app.api.quotawarden import _insight_row
    q = {"service_code": "ec2", "quota_code": "L-1", "quota_name": "Q", "region": region,
         "value": 99, "limit": 100, "is_adjustable": True}
    return _insight_row("123456789012", q, qi.DEFAULT_THRESHOLDS)


def test_recommendation_keeps_the_console_link():
    rec = _insight()["recommendation"]
    assert rec["console_url"].startswith("https://us-east-1.console.aws.amazon.com/servicequotas/")


@pytest.mark.parametrize("region", ["x@evil.example/#", "javascript:alert(1)//", "evil.example/x?"])
def test_recommendation_built_from_a_hostile_region_has_no_link(region):
    rec = _insight(region)["recommendation"]
    assert rec["text"]  # the advice stays
    assert rec["console_url"] == ""


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "https://evil.example/servicequotas"])
def test_quota_json_for_the_dashboard_has_no_non_console_link(monkeypatch, bad):
    from app import quota_insights
    monkeypatch.setattr(quota_insights, "console_url", lambda *_a: bad)
    assert _insight()["recommendation"]["console_url"] == ""


def test_health_event_entity_with_a_non_console_url_has_no_link():
    from app.api.quotawarden import _health_event_details
    he = {"affected_entities": [
        {"entity_url": "javascript:alert(1)", "quota_name": "A"},
        {"entity_url": "https://evil.example/", "quota_name": "B"},
        {"entity_url": "https://us-east-1.console.aws.amazon.com/servicequotas/", "quota_name": "C"},
    ]}
    urls = [a["console_url"] for a in _health_event_details(he, "T", "")["affected"]]
    assert urls == ["", "", "https://us-east-1.console.aws.amazon.com/servicequotas/"]


# --- input length caps ------------------------------------------------------------

@pytest.mark.parametrize("fn,value", [
    (guards.valid_account_id, "1" * 13),
    (guards.valid_account_id, "1" * 100_000),
    (guards.valid_account_id, "123456789012\n"),
    (guards.valid_region, "us-" + "a" * 21 + "-1"),  # 26 characters
    (guards.valid_region, "us-" + "east-" * 20_000 + "1"),
    (guards.valid_region, "us-east-1\n"),
    (guards.valid_uuid, str(uuid4()) + "0"),
    (guards.valid_uuid, "a" * 100_000),
    (guards.valid_service, "a" * 65),
    (guards.valid_service, "a" * 100_000),
])
def test_over_long_input_is_rejected(fn, value):
    assert fn(value) is False


def test_length_is_checked_before_the_regex(monkeypatch):
    class _NoRegex:
        def fullmatch(self, _value):
            raise AssertionError("regex evaluated on over-long input")
        match = fullmatch

    for name in ("ACCOUNT_ID_RE", "REGION_RE", "UUID_RE", "SERVICE_RE"):
        monkeypatch.setattr(guards, name, _NoRegex())
    assert guards.valid_account_id("1" * 13) is False
    assert guards.valid_region("a" * 26) is False
    assert guards.valid_uuid("a" * 37) is False
    assert guards.valid_service("a" * 65) is False


def test_valid_values_still_pass():
    assert guards.valid_account_id("123456789012")
    assert guards.valid_region("ap-southeast-5") and guards.valid_region("us-gov-west-1")
    assert guards.valid_uuid(str(uuid4()))
    assert guards.valid_service("ec2") and guards.valid_service("a" * 64)
    assert not guards.valid_account_id(None) and not guards.valid_region(None)


# --- fail-closed cooldown ---------------------------------------------------------

class _Cfg:
    QUOTAWARDEN_COLLECT_COOLDOWN = 8 * 3600
    AWS_REGION = "us-east-1"


def _dispatcher(get_item):
    from app.services.quota_dispatcher import QuotaDispatcher
    db = MagicMock()
    if isinstance(get_item, BaseException):
        db.get_item.side_effect = get_item
    else:
        db.get_item.return_value = get_item
    with patch("app.services.quota_dispatcher.boto3.client"):
        return QuotaDispatcher("https://sqs.example/queue", db, config=_Cfg)


def _read_error():
    return ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "GetItem")


def _meta(ts):
    return {"account_id": "_dispatch_metadata", "last_dispatch_timestamp": ts}


def test_first_run_without_a_record_is_allowed():
    assert _dispatcher(None).check_cooldown() == (True, 0)
    assert _dispatcher({"account_id": "_dispatch_metadata"}).check_cooldown() == (True, 0)


def test_recent_dispatch_blocks_and_old_dispatch_allows():
    now = datetime.now(timezone.utc)
    allowed, remaining = _dispatcher(_meta((now - timedelta(hours=1)).isoformat())).check_cooldown()
    assert allowed is False and 6 * 3600 < remaining <= 7 * 3600
    assert _dispatcher(_meta((now - timedelta(hours=9)).isoformat())).check_cooldown() == (True, 0)


def test_read_error_blocks_dispatch_and_logs_a_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="app.services.quota_dispatcher"):
        allowed, remaining = _dispatcher(_read_error()).check_cooldown()
    assert allowed is False and remaining > 0
    assert "could not read the dispatch cooldown record; blocking dispatch" in caplog.text


@pytest.mark.parametrize("ts", ["not-a-time", "", Decimal("5"), "2026-11-01T00:00:00", ["x"]])
def test_unparseable_timestamp_blocks_dispatch_and_logs_a_warning(caplog, ts):
    with caplog.at_level(logging.WARNING, logger="app.services.quota_dispatcher"):
        allowed, remaining = _dispatcher(_meta(ts)).check_cooldown()
    assert allowed is False and remaining > 0
    assert "invalid last_dispatch_timestamp" in caplog.text and "blocking dispatch" in caplog.text


@pytest.mark.parametrize("state", ["read_error", "bad_timestamp"])
def test_dispatch_if_allowed_sends_nothing_when_the_cooldown_is_unknown(state):
    from app.services.quota_dispatcher import CooldownUnavailable
    d = _dispatcher(_read_error() if state == "read_error" else _meta("garbage"))
    with patch.object(d, "dispatch_due") as due, pytest.raises(CooldownUnavailable):
        d.dispatch_if_allowed()
    due.assert_not_called()


def test_dispatch_if_allowed_skips_quietly_during_an_active_cooldown():
    d = _dispatcher(_meta(datetime.now(timezone.utc).isoformat()))
    with patch.object(d, "dispatch_due") as due:
        assert d.dispatch_if_allowed() is None
    due.assert_not_called()


@pytest.fixture
def client():
    from app import create_app
    return create_app(TestConfig).test_client()


def _collect(client, db=None, client_error=None):
    sign_in(client)
    db = db or MagicMock()
    with patch("app.api.quotawarden._get_db_client", return_value=db), \
            patch("app.services.quota_dispatcher.boto3.client", side_effect=client_error), \
            patch("app.services.collection_state.request_collection", return_value=True) as req:
        resp = client.post("/api/v1/quotawarden-internal/collect", json={})
    return resp, req


def test_collect_now_is_not_queued_when_the_cooldown_cannot_be_read(client):
    db = MagicMock()
    db.get_item.side_effect = _read_error()
    resp, req = _collect(client, db)
    assert resp.status_code == 429
    assert resp.get_json()["error"] == "cooldown_active"
    req.assert_not_called()


def test_collect_now_is_not_queued_when_the_cooldown_check_fails(client):
    resp, req = _collect(client, client_error=RuntimeError("no client"))
    assert resp.status_code == 503
    req.assert_not_called()


def test_collect_now_first_run_is_queued(client):
    db = MagicMock()
    db.get_item.return_value = None
    resp, req = _collect(client, db)
    assert resp.status_code == 202
    req.assert_called_once()
