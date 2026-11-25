"""Tests for internal API endpoint authentication, concurrency guard, and input validation.

Covers:
- require_session decorator: 401 for unauthenticated requests, pass-through with valid cookie
- API key bypass on internal endpoints
- Collect endpoint concurrency guard: 409 when already running
- Input validation: account_id and region format rejection on mutating endpoints
"""

from __future__ import annotations
import hashlib

import base64
import json
import time
import threading
from unittest.mock import MagicMock, patch

import pytest

from app import create_app


# ---------------------------------------------------------------------------
# Test app config — Cognito enabled so require_session is active
# ---------------------------------------------------------------------------

class TestConfig:
    TESTING = True
    API_KEY = "test-api-key"
    CORS_ORIGINS = "*"
    INFRA_AWS_PROFILE = "test"
    # Cognito config — must be set for cognito_before_request to register
    COGNITO_DOMAIN = "https://test.auth.us-east-1.amazoncognito.com"
    COGNITO_APP_CLIENT_ID = "test-client-id"
    COGNITO_APP_CLIENT_SECRET = "test-client-secret"  # nosec B105 - test fixture, not a credential
    CLOUDFRONT_DOMAIN = "test.cloudfront.net"
    SECRET_KEY = "test-flask-secret"  # nosec B105 - test fixture, not a credential
    SESSION_DB = None  # set below to an in-memory store (server-side sessions)


@pytest.fixture
def app():
    application = create_app(TestConfig)
    yield application


@pytest.fixture
def client(app):
    return app.test_client()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class InMemorySessionDB:
    """Minimal stand-in for the Sessions table used by app.services.session_store."""

    def __init__(self):
        self.items = {}

    def put_item(self, table, item):
        self.items[(table, item["session_id"])] = dict(item)

    def get_item(self, table, key):
        item = self.items.get((table, key["session_id"]))
        return dict(item) if item else None

    def update_item(self, table, key, expr, values, names=None):
        """Supports the "SET a = :x, #n = :y [REMOVE b, c]" expressions session_store uses."""
        names = names or {}
        item = self.items.setdefault((table, key["session_id"]), dict(key))
        set_part, _, remove_part = expr.partition(" REMOVE ")
        set_part = set_part.removeprefix("SET ").strip()
        if remove_part == "" and expr.startswith("REMOVE "):
            set_part, remove_part = "", expr.removeprefix("REMOVE ")
        for clause in filter(None, (c.strip() for c in set_part.split(","))):
            attr, value = (x.strip() for x in clause.split("="))
            item[names.get(attr, attr)] = values[value]
        for attr in filter(None, (a.strip() for a in remove_part.split(","))):
            item.pop(names.get(attr, attr), None)


SESSION_DB = InMemorySessionDB()
TestConfig.SESSION_DB = SESSION_DB

ADMIN = ("QuotaWardenAdmins",)
SECRET = "test-flask-secret"  # nosec B105 - test fixture, not a credential


def _make_session_cookie(expired: bool = False, app=None, email: str = "eng@example.com",
                         groups=ADMIN) -> str:
    """Create a server-side session (an Admin by default) and return the signed cookie value."""
    from itsdangerous import URLSafeTimedSerializer
    from app.services import session_store

    sid = session_store.create(
        SESSION_DB, refresh_token="refresh-token", sub="user-sub", email=email,  # nosec B106 - test fixture, not a credential
        access_expires_at=int(time.time()) + 3600, groups=groups,
    )
    if expired:
        rec = SESSION_DB.get_item(session_store.TABLE, session_store._key(sid))
        rec["expires_at"] = int(time.time()) - 10
        SESSION_DB.put_item(session_store.TABLE, rec)
    return URLSafeTimedSerializer(SECRET, salt="qw-session", signer_kwargs={"digest_method": hashlib.sha256}).dumps({"s": sid})


def csrf_for_cookie(cookie: str) -> str:
    """The X-QW-CSRF value the app expects for this session cookie."""
    import hashlib
    import hmac
    from itsdangerous import URLSafeTimedSerializer

    sid = URLSafeTimedSerializer(SECRET, salt="qw-session", signer_kwargs={"digest_method": hashlib.sha256}).loads(cookie)["s"]
    mac = hmac.new(SECRET.encode(), ("qw-csrf:" + sid).encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


def sign_in(client, email: str = "eng@example.com", groups=ADMIN, csrf: bool = True):
    """Give *client* a session cookie and (by default) send the matching CSRF header on every request."""
    cookie = _make_session_cookie(email=email, groups=groups)
    client.set_cookie("cognito_session", cookie, domain="localhost")
    if csrf:
        client.environ_base["HTTP_X_QW_CSRF"] = csrf_for_cookie(cookie)
    return client


INTERNAL_GET_ENDPOINTS = [
    "/api/v1/quotawarden-internal/summary",
    "/api/v1/quotawarden-internal/recent-events",
    "/api/v1/quotawarden-internal/quotas-overview",
    "/api/v1/quotawarden-internal/export",
    "/api/v1/quotawarden-internal/accounts/123456789012",
    "/api/v1/quotawarden-internal/accounts/123456789012/regions",
    "/api/v1/quotawarden-internal/assessment/123456789012",
    "/api/v1/quotawarden-internal/notifications/subscriptions",
]

INTERNAL_POST_ENDPOINTS = [
    "/api/v1/quotawarden-internal/collect",
    "/api/v1/quotawarden-internal/accounts/123456789012/regions/us-east-1/enable-am",
    "/api/v1/quotawarden-internal/accounts/123456789012/regions/us-east-1/disable-am",
    "/api/v1/quotawarden-internal/accounts/123456789012/regions/us-east-1/enforce",
    "/api/v1/quotawarden-internal/accounts/123456789012/rename",
    "/api/v1/quotawarden-internal/tenants/tenant-123/rename",
    "/api/v1/quotawarden-internal/notifications/subscribe",
    "/api/v1/quotawarden-internal/notifications/unsubscribe",
]


# ---------------------------------------------------------------------------
# 1. Unauthenticated requests return 401
# ---------------------------------------------------------------------------

class TestRequireSessionUnauthenticated:
    """All internal endpoints must return 401 with no session cookie."""

    @pytest.mark.parametrize("path", INTERNAL_GET_ENDPOINTS)
    def test_get_endpoints_return_401_without_cookie(self, client, path):
        resp = client.get(path)
        assert resp.status_code == 401, f"Expected 401 for GET {path}, got {resp.status_code}"
        data = resp.get_json()
        assert data["error"]["code"] == 401

    @pytest.mark.parametrize("path", INTERNAL_POST_ENDPOINTS)
    def test_post_endpoints_return_401_without_cookie(self, client, path):
        resp = client.post(path, json={})
        assert resp.status_code == 401, f"Expected 401 for POST {path}, got {resp.status_code}"
        data = resp.get_json()
        assert data["error"]["code"] == 401

    def test_expired_session_returns_401(self, client):
        cookie = _make_session_cookie(expired=True)
        client.set_cookie("cognito_session", cookie)
        resp = client.get("/api/v1/quotawarden-internal/summary")
        assert resp.status_code == 401
        data = resp.get_json()
        assert "expired" in data["error"]["message"].lower()

    def test_malformed_cookie_returns_401(self, client):
        client.set_cookie("cognito_session", "not-valid-base64!!!")
        resp = client.get("/api/v1/quotawarden-internal/summary")
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 2. API key bypasses session auth
# ---------------------------------------------------------------------------

class TestApiKeyBypass:
    """The API key never bypasses the session on internal routes."""

    @pytest.mark.parametrize("path", INTERNAL_GET_ENDPOINTS)
    def test_api_key_does_not_bypass_session_on_internal_get(self, client, path):
        resp = client.get(path, headers={"X-API-Key": "test-api-key"})
        assert resp.status_code == 401

    @pytest.mark.parametrize("path", INTERNAL_POST_ENDPOINTS)
    def test_api_key_does_not_bypass_session_on_internal_post(self, client, path):
        resp = client.post(path, json={}, headers={"X-API-Key": "test-api-key"})
        assert resp.status_code == 401

    @pytest.mark.parametrize("path", [
        "/api/v1/quotawarden/summary",
        "/api/v1/accounts/123456789012/quotawarden",
        "/api/v1/quotawarden/export",
    ])
    def test_api_key_works_on_read_only_external_routes(self, client, path, monkeypatch):
        from tests import fixtures_scale as fx
        with fx.seeded_model(monkeypatch) as model:
            client.application.config["READ_MODEL"] = model
            resp = client.get(path, headers={"X-API-Key": "test-api-key"})
            resp.get_data()
        assert resp.status_code != 401
        assert client.get(path).status_code == 401

    def test_wrong_api_key_still_requires_session(self, client):
        resp = client.get(
            "/api/v1/quotawarden-internal/summary",
            headers={"X-API-Key": "wrong-key"},
        )
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 3. Valid session cookie passes through
# ---------------------------------------------------------------------------

class TestRequireSessionAuthenticated:
    """Requests with a valid session cookie reach the endpoint handler."""

    def test_valid_cookie_passes_through(self, client, monkeypatch):
        from tests import fixtures_scale as fx
        cookie = _make_session_cookie()
        client.set_cookie("cognito_session", cookie)
        with fx.seeded_model(monkeypatch) as model:
            client.application.config["READ_MODEL"] = model
            resp = client.get("/api/v1/quotawarden-internal/summary")
        # Not 401 — auth passed, handler ran
        assert resp.status_code != 401


# ---------------------------------------------------------------------------
# 4. Collect endpoint concurrency guard
# ---------------------------------------------------------------------------

class TestCollectConcurrencyGuard:
    """POST /collect queues one request for the scheduler service
    and returns 409 when one is already queued/running."""

    def _post(self, client, queued: bool):
        sign_in(client)
        with patch("app.api.quotawarden._get_db_client") as mock_db, \
                patch("app.services.quota_dispatcher.QuotaDispatcher.check_cooldown",
                      return_value=(True, 0)), \
                patch("app.services.collection_state.request_collection",
                      return_value=queued) as req:
            resp = client.post("/api/v1/quotawarden-internal/collect", json={})
        return resp, req, mock_db

    def test_concurrent_collect_returns_409(self, client):
        resp, _req, _db = self._post(client, queued=False)
        assert resp.status_code == 409
        assert resp.get_json()["status"] == "already_running"

    def test_collect_queues_and_runs_nothing_in_web_worker(self, client):
        with patch("app.services.quotawarden_orchestrator.QuotaWardenOrchestrator") as orch:
            resp, req, _db = self._post(client, queued=True)
        assert resp.status_code == 202
        assert resp.get_json()["status"] == "queued"
        req.assert_called_once()
        orch.assert_not_called()


# ---------------------------------------------------------------------------
# 5. Input validation — account_id and region format
# ---------------------------------------------------------------------------

class TestInputValidation:
    """Mutating endpoints reject malformed account_id and region values."""

    @pytest.fixture(autouse=True)
    def set_cookie(self, client):
        sign_in(client)

    @pytest.mark.parametrize("bad_account_id", [
        "not-an-account",
        "12345",                  # too short
        "1234567890123",          # too long
        "12345678901a",           # contains letter
        "'; DROP TABLE accounts;",
    ])
    def test_enable_am_rejects_bad_account_id(self, client, bad_account_id):
        resp = client.post(
            f"/api/v1/quotawarden-internal/accounts/{bad_account_id}/regions/us-east-1/enable-am",
            json={},
        )
        assert resp.status_code == 400
        data = resp.get_json()
        assert "account_id" in data["error"]["message"].lower()

    @pytest.mark.parametrize("bad_region", [
        "not-a-region",
        "US-EAST-1",              # uppercase
        "us_east_1",              # underscores
        "us-east",                # missing digit
    ])
    def test_enable_am_rejects_bad_region(self, client, bad_region):
        resp = client.post(
            f"/api/v1/quotawarden-internal/accounts/123456789012/regions/{bad_region}/enable-am",
            json={},
        )
        assert resp.status_code == 400
        data = resp.get_json()
        assert "region" in data["error"]["message"].lower()

    @pytest.mark.parametrize("bad_account_id", [
        "not-an-account",
        "12345",
        "1234567890123",
    ])
    def test_disable_am_rejects_bad_account_id(self, client, bad_account_id):
        resp = client.post(
            f"/api/v1/quotawarden-internal/accounts/{bad_account_id}/regions/us-east-1/disable-am",
            json={},
        )
        assert resp.status_code == 400

    @pytest.mark.parametrize("bad_region", [
        "not-a-region",
        "US-EAST-1",
    ])
    def test_disable_am_rejects_bad_region(self, client, bad_region):
        resp = client.post(
            f"/api/v1/quotawarden-internal/accounts/123456789012/regions/{bad_region}/disable-am",
            json={},
        )
        assert resp.status_code == 400

    @pytest.mark.parametrize("bad_account_id", [
        "not-an-account",
        "12345",
    ])
    def test_enforce_toggle_rejects_bad_account_id(self, client, bad_account_id):
        resp = client.post(
            f"/api/v1/quotawarden-internal/accounts/{bad_account_id}/regions/us-east-1/enforce",
            json={"enforce": True},
        )
        assert resp.status_code == 400

    @pytest.mark.parametrize("bad_region", [
        "not-a-region",
        "US-EAST-1",
    ])
    def test_enforce_toggle_rejects_bad_region(self, client, bad_region):
        resp = client.post(
            f"/api/v1/quotawarden-internal/accounts/123456789012/regions/{bad_region}/enforce",
            json={"enforce": True},
        )
        assert resp.status_code == 400

    @pytest.mark.parametrize("bad_account_id", [
        "not-an-account",
        "12345",
    ])
    def test_rename_account_rejects_bad_account_id(self, client, bad_account_id):
        resp = client.post(
            f"/api/v1/quotawarden-internal/accounts/{bad_account_id}/rename",
            json={"custom_name": "Test"},
        )
        assert resp.status_code == 400

    @pytest.mark.parametrize("valid_account_id", [
        "123456789012",
        "000000000000",
        "999999999999",
    ])
    def test_valid_account_id_passes_validation(self, client, valid_account_id, monkeypatch):
        """Valid account IDs are not rejected by input validation
        (an unregistered one is a 404, never a 400)."""
        from tests import fixtures_scale as fx
        with fx.seeded_model(monkeypatch) as model:
            client.application.config["READ_MODEL"] = model
            resp = client.get(
                f"/api/v1/quotawarden-internal/accounts/{valid_account_id}/regions"
            )
        assert resp.status_code in (200, 404)

    @pytest.mark.parametrize("valid_region", [
        "us-east-1",
        "eu-west-2",
        "ap-southeast-1",
        "us-gov-west-1",
    ])
    def test_valid_region_passes_validation(self, client, valid_region, monkeypatch):
        """Valid regions should not be rejected by input validation."""
        from tests import fixtures_scale as fx
        with fx.seeded_model(monkeypatch) as model, \
                patch("app.api.quotawarden._get_db_client") as mock_db:
            client.application.config["READ_MODEL"] = model
            mock_db.return_value.get_item.return_value = None
            # Use enforce toggle as a lightweight POST that hits region validation
            resp = client.post(
                f"/api/v1/quotawarden-internal/accounts/123456789012/regions/{valid_region}/enforce",
                json={"enforce": True},
            )
        assert resp.status_code != 400


# ---------------------------------------------------------------------------
# Freshness is based on the last completed cycle
# ---------------------------------------------------------------------------

class TestFreshnessFromCompletedCycle:
    ACCOUNT = "111111111111"

    def _summary(self, client, monkeypatch, completed_at, account_last_updated):
        from tests import fixtures_scale as fx
        cookie = _make_session_cookie()
        client.set_cookie("cognito_session", cookie)
        with fx.scale_env(monkeypatch) as res:
            fx.register(res, self.ACCOUNT)
            fx.put(res, "QuotaWardenAccountConfig",
                   {"account_id": self.ACCOUNT, "last_updated": account_last_updated})
            if completed_at:
                fx.put(res, "QuotaWardenAccountConfig",
                       {"account_id": "_collection_status", "last_cycle_completed_at": completed_at})
            client.application.config["READ_MODEL"] = fx.read_model(res)
            resp = client.get("/api/v1/quotawarden-internal/summary")
        assert resp.status_code == 200, resp.get_data(as_text=True)
        return resp.get_json()

    def test_recent_completed_cycle_is_fresh_even_if_accounts_unchanged(self, client, monkeypatch):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        data = self._summary(client, monkeypatch, completed_at=now,
                             account_last_updated="2026-01-01T00:00:00+00:00")
        assert data["last_collection"] == now
        assert data["freshness"]["stale"] is False

    def test_falls_back_to_account_last_updated(self, client, monkeypatch):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        data = self._summary(client, monkeypatch, completed_at=None, account_last_updated=now)
        assert data["last_collection"] == now
