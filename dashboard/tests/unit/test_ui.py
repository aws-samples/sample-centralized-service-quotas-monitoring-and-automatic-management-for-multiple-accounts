"""The dashboard at /: Cognito sign-in, no inline script, uses only existing APIs.

"""
from __future__ import annotations

import re
import urllib.parse
from pathlib import Path

from tests.unit.test_internal_api_auth import TestConfig, _make_session_cookie  # noqa: F401
from app import create_app
from app.api.cognito_auth import COOKIE_NAME

APP = Path(__file__).resolve().parents[2] / "app"
TEMPLATE = (APP / "templates/quotawarden_dashboard.html").read_text()
JS = (APP / "static/quotawarden.js").read_text()


def _client():
    return create_app(TestConfig).test_client()


def test_root_requires_sign_in_and_redirects_to_login():
    r = _client().get("/")
    assert r.status_code == 302
    loc = urllib.parse.urlsplit(r.headers["Location"])
    assert f"{loc.scheme}://{loc.netloc}" == TestConfig.COGNITO_DOMAIN and loc.path == "/login"
    query = urllib.parse.parse_qs(loc.query)
    assert query["response_type"] == ["code"] and query["code_challenge_method"] == ["S256"]
    assert "qw_login=" in r.headers.get("Set-Cookie", "")


def test_root_serves_the_dashboard_with_session():
    c = _client()
    c.set_cookie(COOKIE_NAME, _make_session_cookie())
    for path in ("/", "/quotawarden"):
        r = c.get(path)
        assert r.status_code == 200, path
        assert b"/static/quotawarden.js" in r.data and b"/static/quotawarden.css" in r.data
        assert "script-src 'self'" in r.headers.get("Content-Security-Policy", "")


def test_only_one_dashboard_design_ships():
    assert sorted(p.name for p in (APP / "templates").iterdir()) == [
        "customer_report.html", "quotawarden_dashboard.html"]
    assert sorted(p.name for p in (APP / "static").glob("*.js")) == ["quotawarden.js", "qw_components.js"]
    assert not list(APP.rglob("*_v2.*"))
    for text in (TEMPLATE, JS, (APP / "static/quotawarden.css").read_text()):
        assert "classic" not in text.lower() and "preview" not in text.lower()
    assert "window.location.href = ROOT + '/';" in JS


def test_no_inline_script_or_handlers():
    assert not re.search(r"<script(?![^>]*\bsrc=)", TEMPLATE)
    assert not re.search(r"\son(click|change|input|submit|load)=", TEMPLATE)
    # Markup reaches the page only through QW.setSafeHTML (html`` templates).
    assert "setSafeHTML(" in JS and not re.search(r"\son(click|change|input)=\\?[\"']", JS)


def test_v2_uses_only_existing_internal_endpoints():
    from app.api.quotawarden import quotawarden_bp  # noqa: F401
    app = create_app(TestConfig)
    rules = {re.sub(r"<[^>]+>", "X", r.rule) for r in app.url_map.iter_rules()}
    used = set(re.findall(r"api\('(/[a-z\-/]+)", JS))
    for path in used:
        full = "/api/v1/quotawarden-internal" + path
        assert any(rule.startswith(full.rstrip("/")) or full.startswith(rule.split("X")[0].rstrip("/"))
                   for rule in rules), path


def test_user_text_is_escaped():
    # Every value from the API that lands in HTML is a ${...} interpolation in
    # an html`` template; html (qw_components.js) escapes each one with esc().
    components = (APP / "static/qw_components.js").read_text()
    assert "function esc(" in components and "function html(strings)" in components
    assert "function esc(" not in JS and "esc(" not in JS
    for expr in ("q.quota_name", "e.description", "cust", "name"):
        assert re.search(r"html`[^`]*\$\{\s*" + re.escape(expr) + r"\s*\}", JS), expr
    assert not re.search(r"\.innerHTML\s*=", JS)
    # The account filter is the search combobox; its options are built from
    # escaped, highlighted segments (qw_components.js) and the hidden select
    # gets values through the DOM, not through markup.
    assert "highlight(name, ws)" in components and "highlight(cust, ws)" in components
    assert "o.textContent = label || id" in components


def test_event_details_keep_plain_fields_and_console_links_only():
    from app.api.quotawarden import _health_event_details, _quota_record_details
    he = {
        "service": "SERVICEQUOTAS", "status_code": "closed", "event_arn": "arn:aws:health:us-east-1::event/X",
        "start_time": "2026-09-02T17:30:21Z", "end_time": "2026-09-09T17:30:21Z",
        "affected_entities": [
            {"service_code": "vpc", "quota_name": "VPCs per Region", "utilization_pct": 100,
             "entity_url": "https://us-east-1.console.aws.amazon.com/servicequotas/home/services/vpc/quotas/L-F678F1CE"},
            {"service_code": "ec2", "quota_name": "x", "entity_url": "javascript:alert(1)"},
            {"service_code": "ec2", "quota_name": "y", "entity_url": "https://evil.example/console.aws.amazon.com/"},
        ],
    }
    d = _health_event_details(he, "AWS_SERVICEQUOTAS_APPROACHING_THRESHOLD", "m" * 5000)
    assert d["kind"] == "health" and d["status"] == "closed" and len(d["description"]) == 4000
    assert d["affected"][0]["console_url"].startswith("https://us-east-1.console.aws.amazon.com/")
    assert d["affected"][0]["utilization_pct"] == "100"
    assert d["affected"][1]["console_url"] == "" and d["affected"][2]["console_url"] == ""
    r = _quota_record_details({"quota_name": "VPCs per Region", "service_name": "vpc", "path_status": "unhappy_path_alert",
                               "jira_ticket_key": True, "sns_delivery_status": "skipped_too_old", "notification_status": True})
    assert r["kind"] == "record" and r["service_code"] == "vpc" and r["notification_status"] == ""
    assert "jira_ticket_key" not in r


def test_event_rows_open_a_drawer():
    assert 'data-event="' in JS and "function openEvent" in JS


def test_record_rows_open_a_drawer_with_next_steps():
    assert 'data-record="' in JS and "function openRecord" in JS and "What to do" in JS
    # Console links are built only for the AWS console host.
    assert "'.console.aws.amazon.com/servicequotas/home/services/'" in JS
