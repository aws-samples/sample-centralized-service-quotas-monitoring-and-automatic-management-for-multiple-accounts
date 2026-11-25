"""The API Gateway REQUEST authorizer (deploy/lambda/web_authorizer/handler.py)."""
from __future__ import annotations

import hashlib
import importlib.util
import time

import pytest
from itsdangerous import URLSafeTimedSerializer

from tests.unit.test_internal_api_auth import TestConfig
from tests.unit.test_web_tier_isolation import REPO

SIGNING_KEY = TestConfig.SECRET_KEY
API_KEY = "test-api-key-0123456789"  # nosec B105 - test fixture, not a credential
METHOD_ARN = "arn:aws:execute-api:us-east-1:111122223333:abc123/prod/GET/x"


def _load():
    spec = importlib.util.spec_from_file_location(
        "qw_web_authorizer", REPO / "deploy" / "lambda" / "web_authorizer" / "handler.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeSecrets:
    def __init__(self):
        self.calls = 0

    def get_secret_value(self, SecretId):
        self.calls += 1
        return {"SecretString": {"arn:flask": SIGNING_KEY, "arn:api": API_KEY}[SecretId]}


class FakeDynamo:
    def __init__(self):
        self.items = {}

    def add(self, sid, expires_at, revoked=False):
        key = hashlib.sha256(sid.encode()).hexdigest()
        self.items[key] = {"session_id": {"S": key}, "expires_at": {"N": str(expires_at)},
                           "revoked": {"BOOL": revoked}}

    def get_item(self, TableName, Key, ConsistentRead, ProjectionExpression):
        assert TableName == "qg-Sessions" and ConsistentRead is True
        return {"Item": self.items[Key["session_id"]["S"]]} if Key["session_id"]["S"] in self.items else {}


@pytest.fixture
def authz(monkeypatch):
    monkeypatch.setenv("SESSIONS_TABLE", "qg-Sessions")
    monkeypatch.setenv("STAGE_NAME", "prod")
    monkeypatch.setenv("FLASK_SECRET_KEY_SECRET_ARN", "arn:flask")
    monkeypatch.setenv("API_KEY_SECRET_ARN", "arn:api")
    mod = _load()
    mod._clients["secretsmanager"] = FakeSecrets()
    mod._clients["dynamodb"] = FakeDynamo()
    return mod


def _cookie(sid="sid-1", key=SIGNING_KEY, salt="qw-session"):
    # The app's serializer (cognito_auth._serializer).
    return URLSafeTimedSerializer(key, salt=salt, signer_kwargs={"digest_method": hashlib.sha256}).dumps({"s": sid})


def _event(full_path, cookie=None, headers=None, path=None):
    hdrs = dict(headers or {})
    if cookie is not None:
        hdrs["Cookie"] = cookie
    rest = path
    if rest is None:
        rest = full_path[len("/prod"):] if full_path.startswith("/prod/") else full_path
    return {"type": "REQUEST", "methodArn": METHOD_ARN, "path": rest, "headers": hdrs,
            "requestContext": {"stage": "prod", "path": full_path, "requestId": "r1"}}


def _effect(result):
    return result["policyDocument"]["Statement"][0]["Effect"]


# --- public paths -----------------------------------------------------------

@pytest.mark.parametrize("path", ["/prod/api/v1/health", "/prod/auth/login", "/prod/auth/callback",
                                  "/prod/auth/logout", "/prod/static/quotawarden.js",
                                  "/prod/static/qw_components.js", "/prod/static/quotawarden.css",
                                  "/prod/static/favicon.svg"])
def test_public_paths_are_allowed_without_a_session(authz, path):
    result = authz.handler(_event(path), None)
    assert _effect(result) == "Allow"
    assert result["policyDocument"]["Statement"][0]["Resource"] == METHOD_ARN


@pytest.mark.parametrize("path", [
    "/prod/static/../api/v1/quotawarden-internal/summary",
    "/prod/static/%2e%2e/api/v1/quotawarden-internal/summary",
    "/prod/static/x%2Fy.js",
    "/prod//api/v1/health",
    "/prod/api/v1/health/",
    "/prod/api/v1//health",
    "/prod/API/v1/health",
    "/prod/Auth/callback",
    "/prod/auth/callback/../../",
    "/prod/static/sub/quotawarden.js",
    "/prod/static/.hidden.js",
    "/prod/static\\quotawarden.js",
    "/prod/api/v1/health;x",
    "/prod/api/v1/health%00",
])
def test_bypass_attempts_are_not_public(authz, path):
    assert authz.decide(_event(path)) in ("deny", "unauthorized")


@pytest.mark.parametrize("path", ["/api/v1/health", "/auth/callback", "/static/quotawarden.js",
                                  "/staging/api/v1/health", "/prodx/api/v1/health"])
def test_missing_or_wrong_stage_prefix_is_denied(authz, path):
    assert authz.decide(_event(path, path=path)) == "deny"


def test_proxy_path_must_match_the_stage_path(authz):
    assert authz.decide(_event("/prod/api/v1/health", path="/api/v1/quotawarden-internal/summary")) == "deny"


# --- sessions ---------------------------------------------------------------

def test_live_session_is_allowed(authz):
    authz._clients["dynamodb"].add("sid-1", int(time.time()) + 3600)
    assert _effect(authz.handler(_event("/prod/", cookie="cognito_session=" + _cookie()), None)) == "Allow"
    assert authz.decide(_event("/prod/api/v1/quotawarden-internal/summary",
                               cookie="a=b; cognito_session=" + _cookie())) == "allow"


def test_no_cookie_page_is_denied_and_api_is_unauthorized(authz):
    assert _effect(authz.handler(_event("/prod/"), None)) == "Deny"
    with pytest.raises(Exception) as err:
        authz.handler(_event("/prod/api/v1/quotawarden-internal/summary"), None)
    assert str(err.value) == "Unauthorized"


def test_tampered_or_foreign_cookie_is_denied(authz):
    authz._clients["dynamodb"].add("sid-1", int(time.time()) + 3600)
    good = _cookie()
    payload, ts, sig = good.split(".")
    tampered = ".".join([_cookie("sid-2").split(".")[0], ts, sig])
    for value in (tampered, good[:-2] + ("AA" if not good.endswith("AA") else "BB"),
                  _cookie(key="another-signing-key"), _cookie(salt="qw-login"),
                  URLSafeTimedSerializer(SIGNING_KEY, salt="qw-session").dumps({"s": "sid-1"}),  # SHA-1 signer
                  "garbage", ""):
        assert authz.decide(_event("/prod/", cookie="cognito_session=" + value)) == "deny", value


def test_expired_cookie_signature_is_denied(authz):
    authz._clients["dynamodb"].add("sid-1", int(time.time()) + 10 * 24 * 3600)
    cookie = _cookie()
    later = time.time() + 12 * 3600 + 5
    assert authz.decide(_event("/prod/", cookie="cognito_session=" + cookie), now=later) == "deny"
    earlier = time.time() - 60
    assert authz.decide(_event("/prod/", cookie="cognito_session=" + cookie), now=earlier) == "deny"


def test_unknown_revoked_or_expired_session_row_is_denied(authz):
    db = authz._clients["dynamodb"]
    cookie = "cognito_session=" + _cookie()
    assert authz.decide(_event("/prod/", cookie=cookie)) == "deny"
    db.add("sid-1", int(time.time()) + 3600, revoked=True)
    assert authz.decide(_event("/prod/", cookie=cookie)) == "deny"
    db.add("sid-1", int(time.time()) - 1)
    assert authz.decide(_event("/prod/", cookie=cookie)) == "deny"


def test_first_cookie_wins_like_the_app(authz):
    authz._clients["dynamodb"].add("sid-1", int(time.time()) + 3600)
    both = f"cognito_session=bad; cognito_session={_cookie()}"
    assert authz.decide(_event("/prod/", cookie=both)) == "deny"


def test_lookup_errors_fail_closed(authz):
    class Broken:
        def get_item(self, **_kw):
            raise RuntimeError("unreachable")
    authz._clients["dynamodb"] = Broken()
    assert _effect(authz.handler(_event("/prod/", cookie="cognito_session=" + _cookie()), None)) == "Deny"


def test_secret_is_cached(authz):
    authz._clients["dynamodb"].add("sid-1", int(time.time()) + 3600)
    for _ in range(3):
        authz.decide(_event("/prod/", cookie="cognito_session=" + _cookie()))
    assert authz._clients["secretsmanager"].calls == 1


def test_cookie_made_by_the_app_verifies(authz):
    from app import create_app
    from app.api import cognito_auth
    from tests.unit.test_internal_api_auth import TestConfig
    with create_app(TestConfig).test_request_context("/"):
        value = cognito_auth._encode_cookie({"s": "sid-app"})
    assert authz.verify_signed_cookie(value, SIGNING_KEY) == {"s": "sid-app"}


# --- API key routes -----------------------------------------------------------

@pytest.mark.parametrize("path", ["/prod/api/v1/quotawarden/summary", "/prod/api/v1/accounts/123456789012/quotawarden",
                                  "/prod/api/v1/quotawarden/export"])
def test_api_key_routes_need_the_key(authz, path):
    assert authz.decide(_event(path, headers={"X-API-Key": API_KEY})) == "allow"
    assert authz.decide(_event(path, headers={"x-api-key": API_KEY})) == "allow"
    assert authz.decide(_event(path, headers={"X-API-Key": "wrong"})) == "unauthorized"
    assert authz.decide(_event(path)) == "unauthorized"


def test_api_key_does_not_open_other_routes(authz):
    event = _event("/prod/api/v1/quotawarden-internal/summary", headers={"X-API-Key": API_KEY})
    assert authz.decide(event) == "unauthorized"


def test_rotated_key_is_picked_up_after_a_failed_check(authz):
    authz._clients["dynamodb"].add("sid-1", int(time.time()) + 3600)
    secrets = authz._clients["secretsmanager"]
    authz.decide(_event("/prod/", cookie="cognito_session=" + _cookie()))
    assert secrets.calls == 1
    # The key was rotated more than 30 s ago: a cookie signed with the new key
    # makes the authorizer re-read the secret once, then it verifies.
    for arn, (loaded_at, value) in list(authz._secrets.items()):
        authz._secrets[arn] = (loaded_at - 60, "old-signing-key" if arn == "arn:flask" else value)
    assert authz.decide(_event("/prod/", cookie="cognito_session=" + _cookie())) == "allow"
    assert secrets.calls == 2
