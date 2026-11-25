"""Login flow and server-side, revocable sessions."""

from __future__ import annotations
import hashlib

import base64
import time
import urllib.parse
from unittest.mock import patch

import pytest
from itsdangerous import URLSafeTimedSerializer

from app.api.cognito_auth import safe_return_path
from tests.unit.test_internal_api_auth import SESSION_DB, TestConfig, _make_session_cookie

SECRET = "test-flask-secret"  # nosec B105 - test fixture, not a credential
FAKE_TOKENS = {"id_token": "t", "refresh_token": "r", "expires_in": 3600}  # nosec B105 - test fixture, not a credential
FAKE_REFRESHED_TOKENS = {"id_token": "t", "expires_in": 3600}  # nosec B105 - test fixture, not a credential
FAKE_REFRESH_TOKEN = "REFRESH-SECRET-123"  # nosec B105 - test fixture, not a credential


@pytest.fixture
def client():
    from app import create_app

    return create_app(TestConfig).test_client()


def _login_cookie(state="st-123", verifier="v" * 48, rt="/quotawarden"):
    return URLSafeTimedSerializer(SECRET, salt="qw-login", signer_kwargs={"digest_method": hashlib.sha256}).dumps({"st": state, "cv": verifier, "rt": rt})


# --- Return path ---------------------------------------------------------

@pytest.mark.parametrize("value", ["https://evil.example", "//evil.example", "/\\evil.example",
                                   "evil.example", "", None, "javascript:alert(1)", "/ok\nSet-Cookie:x"])
def test_unsafe_return_paths_land_on_root(value):
    assert safe_return_path(value) == "/"


def test_relative_path_is_kept():
    assert safe_return_path("/quotawarden?x=1") == "/quotawarden?x=1"


def test_login_redirect_uses_random_state_and_pkce(client):
    resp = client.get("/quotawarden")
    assert resp.status_code == 302
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(resp.headers["Location"]).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"][0]
    assert query["state"][0] not in ("/quotawarden", "/")
    assert "qw_login=" in resp.headers.get("Set-Cookie", "")


def test_callback_without_matching_state_cookie_is_rejected(client):
    resp = client.get("/auth/callback?code=abc&state=st-123")
    assert resp.status_code == 400
    client.set_cookie("qw_login", _login_cookie(state="other"), domain="localhost", path="/auth/callback")
    assert client.get("/auth/callback?code=abc&state=st-123").status_code == 400


def test_callback_without_id_token_is_rejected(client):
    client.set_cookie("qw_login", _login_cookie(), domain="localhost", path="/auth/callback")
    with patch("app.api.cognito_auth._exchange_code_for_tokens",
               return_value={"access_token": "a", "refresh_token": "r", "expires_in": 3600}):  # nosec B105 - test fixture, not a credential
        resp = client.get("/auth/callback?code=abc&state=st-123")
    assert resp.status_code == 401
    assert "cognito_session=" not in resp.headers.get("Set-Cookie", "")


@pytest.mark.parametrize("rt", ["https://evil.example", "//evil.example", "/\\evil.example"])
def test_callback_never_redirects_off_site(client, rt):
    client.set_cookie("qw_login", _login_cookie(rt=rt), domain="localhost", path="/auth/callback")
    with patch("app.api.cognito_auth._exchange_code_for_tokens",
               return_value=dict(FAKE_TOKENS)), \
         patch("app.api.cognito_auth._verify_id_token", return_value={"sub": "s1", "email": "e@x"}):
        resp = client.get("/auth/callback?code=abc&state=st-123")
    assert resp.status_code == 302
    assert resp.headers["Location"] in ("/", "http://localhost/")


def test_callback_passes_the_pkce_verifier(client):
    client.set_cookie("qw_login", _login_cookie(verifier="my-verifier"), domain="localhost", path="/auth/callback")
    with patch("app.api.cognito_auth._exchange_code_for_tokens", return_value=None) as exchange:
        client.get("/auth/callback?code=abc&state=st-123")
    assert exchange.call_args.args == ("abc", "my-verifier")


# --- The cookie holds no refresh token; logout revokes ---------------------

def _cookie_value(resp):
    header = [h for h in resp.headers.getlist("Set-Cookie") if h.startswith("cognito_session=")][0]
    return header.split(";", 1)[0].split("=", 1)[1]


def test_session_cookie_has_no_readable_refresh_token(client):
    client.set_cookie("qw_login", _login_cookie(), domain="localhost", path="/auth/callback")
    with patch("app.api.cognito_auth._exchange_code_for_tokens",
               return_value=dict(FAKE_TOKENS, refresh_token=FAKE_REFRESH_TOKEN)), \
         patch("app.api.cognito_auth._verify_id_token", return_value={"sub": "s1", "email": "e@x"}):
        resp = client.get("/auth/callback?code=abc&state=st-123")
    value = _cookie_value(resp)
    payload = value.split(".")[0]
    decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    assert FAKE_REFRESH_TOKEN.encode() not in decoded and FAKE_REFRESH_TOKEN not in value
    assert "Max-Age=43200" in [h for h in resp.headers.getlist("Set-Cookie") if h.startswith("cognito_session=")][0]


def test_copied_cookie_is_rejected_after_logout(client, monkeypatch):
    from tests import fixtures_scale as fx
    cookie = _make_session_cookie()
    client.set_cookie("cognito_session", cookie, domain="localhost")
    with fx.seeded_model(monkeypatch) as model:
        client.application.config["READ_MODEL"] = model
        assert client.get("/api/v1/quotawarden-internal/summary").status_code == 200
    with patch("app.api.cognito_auth.http_requests.post") as post:
        client.get("/auth/logout")
    assert any("/oauth2/revoke" in c.args[0] for c in post.call_args_list)
    client.set_cookie("cognito_session", cookie, domain="localhost")  # the copied cookie
    assert client.get("/api/v1/quotawarden-internal/summary").status_code == 401


def test_refresh_requires_a_valid_id_token_for_the_same_user(client):
    from app.services import session_store

    cookie = _make_session_cookie()
    sid = URLSafeTimedSerializer(SECRET, salt="qw-session", signer_kwargs={"digest_method": hashlib.sha256}).loads(cookie)["s"]
    rec = SESSION_DB.get_item(session_store.TABLE, session_store._key(sid))
    rec["access_expires_at"] = int(time.time()) - 1
    SESSION_DB.put_item(session_store.TABLE, rec)
    client.set_cookie("cognito_session", cookie, domain="localhost")
    with patch("app.api.cognito_auth._refresh_tokens", return_value=dict(FAKE_REFRESHED_TOKENS)), \
         patch("app.api.cognito_auth._verify_id_token", return_value={"sub": "someone-else"}):
        assert client.get("/api/v1/quotawarden-internal/summary").status_code == 401
    assert session_store.get(SESSION_DB, sid) is None  # revoked


def test_state_changing_calls_are_audited_with_the_user_sub_only(client, caplog):
    from tests.unit.test_internal_api_auth import sign_in
    sign_in(client, email="auditor@example.com")
    with caplog.at_level("INFO"):
        resp = client.post("/api/v1/quotawarden-internal/accounts/123456789012/regions/us-east-1/enforce",
                           json={"enforce": "x"})
    assert resp.status_code == 400  # reached the handler (session, CSRF and Admin checks passed)
    assert any("audit:" in r.getMessage() and "by sub=user-sub" in r.getMessage() for r in caplog.records)
    assert "auditor@example.com" not in caplog.text


def test_anonymous_state_changing_call_is_audited_as_anonymous(client, caplog):
    with caplog.at_level("INFO", logger="app.api.cognito_auth"):
        client.post("/api/v1/quotawarden-internal/collect", json={})
    assert any("audit:" in r.getMessage() and "by anonymous" in r.getMessage() for r in caplog.records)


def test_sign_in_log_names_the_sub_not_the_email_or_username(client, caplog):
    with caplog.at_level("INFO"):
        resp = _sign_in_through_callback(client, ["QuotaWardenAdmins"])
    assert resp.status_code == 302
    assert any(r.getMessage() == "Authenticated user: sub=s1" for r in caplog.records)
    assert "e@x" not in caplog.text
    assert not any("u1" in r.getMessage() for r in caplog.records if "user" in r.getMessage().lower())


# --- roles and CSRF cookie ----------------------------------------------------------

def _sign_in_through_callback(client, groups):
    client.set_cookie("qw_login", _login_cookie(), domain="localhost", path="/auth/callback")
    claims = {"sub": "s1", "email": "e@x", "cognito:username": "u1"}
    if groups is not None:
        claims["cognito:groups"] = groups
    with patch("app.api.cognito_auth._exchange_code_for_tokens",
               return_value=dict(FAKE_TOKENS)), \
         patch("app.api.cognito_auth._verify_id_token", return_value=claims):
        return client.get("/auth/callback?code=abc&state=st-123")


@pytest.mark.parametrize("groups, stored", [
    (["QuotaWardenAdmins"], ["QuotaWardenAdmins"]),
    (["QuotaWardenViewers"], ["QuotaWardenViewers"]),
    (None, []),
])
def test_callback_stores_the_cognito_groups(client, groups, stored):
    from app.services import session_store
    resp = _sign_in_through_callback(client, groups)
    sid = URLSafeTimedSerializer(SECRET, salt="qw-session", signer_kwargs={"digest_method": hashlib.sha256}).loads(_cookie_value(resp))["s"]
    assert session_store.get(SESSION_DB, sid)["groups"] == stored


def test_callback_sets_a_strict_script_readable_csrf_cookie(client):
    from app.api.cognito_auth import csrf_token_for
    resp = _sign_in_through_callback(client, ["QuotaWardenAdmins"])
    header = [h for h in resp.headers.getlist("Set-Cookie") if h.startswith("qw_csrf=")][0]
    assert "Secure" in header and "SameSite=Strict" in header and "HttpOnly" not in header
    sid = URLSafeTimedSerializer(SECRET, salt="qw-session", signer_kwargs={"digest_method": hashlib.sha256}).loads(_cookie_value(resp))["s"]
    with client.application.test_request_context():
        assert header.split(";", 1)[0] == "qw_csrf=" + csrf_token_for(sid)


def test_hourly_refresh_updates_groups(client, monkeypatch):
    """Removing a user from QuotaWardenAdmins takes effect at the next hourly refresh."""
    from app.services import session_store
    from tests import fixtures_scale as fx

    cookie = _make_session_cookie()
    sid = URLSafeTimedSerializer(SECRET, salt="qw-session", signer_kwargs={"digest_method": hashlib.sha256}).loads(cookie)["s"]
    rec = SESSION_DB.get_item(session_store.TABLE, session_store._key(sid))
    rec["access_expires_at"] = int(time.time()) - 1
    SESSION_DB.put_item(session_store.TABLE, rec)
    client.set_cookie("cognito_session", cookie, domain="localhost")
    with fx.seeded_model(monkeypatch) as model, \
            patch("app.api.cognito_auth._refresh_tokens", return_value=dict(FAKE_REFRESHED_TOKENS)), \
            patch("app.api.cognito_auth._verify_id_token",
                  return_value={"sub": "user-sub", "cognito:groups": ["QuotaWardenViewers"]}):
        client.application.config["READ_MODEL"] = model
        me = client.get("/api/v1/quotawarden-internal/me").get_json()
    assert me["is_admin"] is False and me["groups"] == ["QuotaWardenViewers"]
    assert session_store.get(SESSION_DB, sid)["groups"] == ["QuotaWardenViewers"]
