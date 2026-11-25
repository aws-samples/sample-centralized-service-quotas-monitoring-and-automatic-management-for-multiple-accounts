"""Sessions live in their own table (moto), never in the account tables."""

from __future__ import annotations

import hashlib
import time
from unittest.mock import patch

from itsdangerous import URLSafeTimedSerializer

from app.services import session_store
from tests import fixtures_scale as fx

FAKE_TOKENS = {"id_token": "t", "refresh_token": "r", "expires_in": 3600}  # nosec B105 - test fixture, not a credential


def _items(resource, logical):
    return resource.Table(fx.PREFIX + logical).scan()["Items"]


def _store(resource):
    return session_store.SessionDB.from_read_model(fx.read_model(resource))


def test_round_trip_keys_on_the_hash_of_the_session_id(monkeypatch):
    with fx.scale_env(monkeypatch) as res:
        db = _store(res)
        sid = session_store.create(db, refresh_token="r-1", sub="s", email="a@example.com",  # nosec B106 - test fixture, not a credential
                                   username="u", access_expires_at=int(time.time()) + 60,
                                   groups=["QuotaWardenAdmins"])
        [item] = _items(res, "Sessions")
        assert item["session_id"] == hashlib.sha256(sid.encode()).hexdigest()
        assert sid not in str(item)
        assert item["groups"] == ["QuotaWardenAdmins"]
        assert int(item["expires_ttl"]) > int(item["expires_at"]) > time.time()
        assert session_store.get(db, sid)["email"] == "a@example.com"
        assert _items(res, "QuotaWardenAccountConfig") == []


def test_update_access_changes_only_named_fields(monkeypatch):
    with fx.scale_env(monkeypatch) as res:
        db = _store(res)
        sid = session_store.create(db, refresh_token="r-1", sub="s", email="", access_expires_at=1)  # nosec B106 - test fixture, not a credential
        record = session_store.get(db, sid)
        session_store.update_access(db, sid, {**record, "username": "admin",
                                              "groups": ["QuotaWardenViewers"]}, 12345)
        after = session_store.get(db, sid)
        assert int(after["access_expires_at"]) == 12345
        assert after["username"] == "admin" and after["groups"] == ["QuotaWardenViewers"]
        assert after["refresh_token"] == "r-1"


def test_revoke_clears_the_refresh_token(monkeypatch):
    with fx.scale_env(monkeypatch) as res:
        db = _store(res)
        sid = session_store.create(db, refresh_token="r-1", sub="s", email="", access_expires_at=1)  # nosec B106 - test fixture, not a credential
        old = session_store.revoke(db, sid)
        assert old["refresh_token"] == "r-1"
        assert session_store.get(db, sid) is None
        [item] = _items(res, "Sessions")
        assert item["revoked"] is True and "refresh_token" not in item


def test_table_sessions_env_is_honoured(monkeypatch):
    with fx.scale_env(monkeypatch) as res:
        res.create_table(TableName="custom-sessions", BillingMode="PAY_PER_REQUEST",
                         KeySchema=[{"AttributeName": "session_id", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "session_id", "AttributeType": "S"}])
        monkeypatch.setenv("TABLE_SESSIONS", "custom-sessions")
        session_store.create(_store(res), refresh_token="r", sub="s", email="", access_expires_at=1)  # nosec B106 - test fixture, not a credential
        assert len(res.Table("custom-sessions").scan()["Items"]) == 1
        assert _items(res, "Sessions") == []


def test_app_uses_the_sessions_table_end_to_end(monkeypatch):
    """Login through the callback, call the API, log out: only the Sessions table is written."""
    with fx.scale_env(monkeypatch) as res:
        app = fx.make_app(fx.read_model(res), SESSION_DB=None)
        client = app.test_client()
        login = URLSafeTimedSerializer(fx.SECRET, salt="qw-login", signer_kwargs={"digest_method": hashlib.sha256}).dumps({"st": "st", "cv": "v", "rt": "/"})
        client.set_cookie("qw_login", login, domain="localhost", path="/auth/callback")
        with patch("app.api.cognito_auth._exchange_code_for_tokens",
                   return_value=dict(FAKE_TOKENS)), \
             patch("app.api.cognito_auth._verify_id_token",
                   return_value={"sub": "s1", "email": "e@example.com", "cognito:groups": ["QuotaWardenAdmins"]}):
            assert client.get("/auth/callback?code=c&state=st").status_code == 302
        me = client.get("/api/v1/quotawarden-internal/me")
        assert me.status_code == 200 and me.get_json()["is_admin"] is True
        with patch("app.api.cognito_auth.http_requests.post"):
            client.get("/auth/logout")
        [item] = _items(res, "Sessions")
        assert item["revoked"] is True
        assert _items(res, "QuotaWardenAccountConfig") == []
