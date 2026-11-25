"""Serving the dashboard under the API Gateway stage (QW_BASE_PATH=/prod)."""
from __future__ import annotations

import hashlib
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import pytest
from itsdangerous import URLSafeTimedSerializer

from tests.unit.test_internal_api_auth import TestConfig, sign_in
from tests.unit.test_login_and_sessions import FAKE_TOKENS

SIGNING_KEY = TestConfig.SECRET_KEY
DOMAIN = "abc123.execute-api.us-east-1.amazonaws.com"


class StageConfig(TestConfig):
    QW_BASE_PATH = "/prod"
    DASHBOARD_DOMAIN = DOMAIN


@pytest.fixture
def app():
    from app import create_app
    return create_app(StageConfig)


def _cookies(resp):
    return resp.headers.getlist("Set-Cookie")


def _cookie(resp, name):
    return next(c for c in _cookies(resp) if c.startswith(name + "="))


def test_health_with_and_without_the_prefix(app):
    c = app.test_client()
    assert c.get("/prod/api/v1/health").status_code == 200
    assert c.get("/api/v1/health").status_code == 200


def test_signed_out_page_redirects_to_cognito_with_the_stage_callback(app):
    resp = app.test_client().get("/prod/")
    assert resp.status_code == 302
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(resp.headers["Location"]).query)
    assert query["redirect_uri"] == [f"https://{DOMAIN}/prod/auth/callback"]
    login = _cookie(resp, "qw_login")
    assert "Path=/prod/auth/callback" in login and "Secure" in login and "HttpOnly" in login


def test_auth_login_starts_sign_in(app):
    c = app.test_client()
    resp = c.get("/prod/auth/login?rt=/x")
    assert resp.status_code == 302 and resp.headers["Location"].startswith(StageConfig.COGNITO_DOMAIN + "/login?")
    assert "Path=/prod/auth/callback" in _cookie(resp, "qw_login")


def _login_cookie(rt="/"):
    return URLSafeTimedSerializer(SIGNING_KEY, salt="qw-login", signer_kwargs={"digest_method": hashlib.sha256}).dumps(
        {"st": "st-1", "cv": "v" * 48, "rt": rt})


def test_callback_sets_stage_scoped_cookies_and_redirects_under_the_stage(app):
    c = app.test_client()
    c.set_cookie("qw_login", _login_cookie("/x?y=1"), domain="localhost", path="/prod/auth/callback")
    with patch("app.api.cognito_auth._exchange_code_for_tokens", return_value=dict(FAKE_TOKENS)), \
         patch("app.api.cognito_auth._verify_id_token", return_value={"sub": "s1", "email": "e@x"}):
        resp = c.get("/prod/auth/callback?code=abc&state=st-1")
    assert resp.status_code == 302
    assert urllib.parse.urlsplit(resp.headers["Location"]).path == "/prod/x"
    session = _cookie(resp, "cognito_session")
    for part in ("Path=/prod", "Secure", "HttpOnly", "SameSite=Lax"):
        assert part in session
    csrf = _cookie(resp, "qw_csrf")
    assert "Path=/prod" in csrf and "SameSite=Strict" in csrf and "Secure" in csrf
    cleared = [x for x in _cookies(resp) if x.startswith("qw_login=")]
    assert cleared and "Path=/prod/auth/callback" in cleared[0]


def test_logout_returns_to_the_stage_url_and_clears_stage_cookies(app):
    c = sign_in(app.test_client())
    resp = c.get("/prod/auth/logout")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(resp.headers["Location"]).query)
    assert query["logout_uri"] == [f"https://{DOMAIN}/prod/"]
    assert all("Path=/prod" in x for x in _cookies(resp))


def test_dashboard_html_uses_the_stage_root(app):
    c = sign_in(app.test_client())
    resp = c.get("/prod/")
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200, html[:200]
    assert 'data-root="/prod"' in html
    assert 'src="/prod/static/quotawarden.js"' in html and 'href="/prod/auth/logout"' in html
    assert c.get("/prod/static/quotawarden.js").status_code == 200
    assert resp.headers["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"


def test_unauthenticated_api_call_is_401_json(app):
    resp = app.test_client().get("/prod/api/v1/quotawarden-internal/summary")
    assert resp.status_code == 401
    assert resp.get_json()["error"]["code"] == 401


@pytest.mark.parametrize("value", ["prod", "/prod/../x", "/pr od", "/prod?x"])
def test_invalid_base_path_is_rejected(value):
    from app import create_app
    cfg = type("BadConfig", (TestConfig,), {"QW_BASE_PATH": value})
    with pytest.raises(RuntimeError):
        create_app(cfg)


def test_no_prefix_by_default():
    from app import create_app
    app = create_app(TestConfig)
    assert app.config.get("SESSION_COOKIE_PATH") in (None, "/")
    resp = app.test_client().get("/")
    assert "Path=/auth/callback" in _cookie(resp, "qw_login")


def test_dashboard_script_reloads_under_the_stage_on_401():
    js = (Path(__file__).resolve().parents[2] / "app" / "static" / "quotawarden.js").read_text()
    assert "var ROOT = document.documentElement.getAttribute('data-root') || '';" in js
    assert "var BASE = ROOT + '/api/v1/quotawarden-internal';" in js
    # The API Gateway authorizer answers signed-out API calls with 401; the
    # script then loads the page, which the authorizer sends to sign-in.
    assert "if (r.status === 401) { window.location.href = ROOT + '/';" in js
