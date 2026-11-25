"""API Gateway REQUEST authorizer for the QuotaWarden dashboard.

Runs on every request (no identity source, result TTL 0) in front of the web
Lambda function. It is defence in depth: the Flask app still authenticates
every route and keeps the admin/viewer separation.

Decision, in this order:

1. The request path must sit under the stage (``/prod``). The path after the
   stage is compared exactly (no normalization) with a short public allowlist:
   the health check, the sign-in start, the Cognito callback, logout and the
   static assets. Anything unusual (``..``, ``%``, ``//``, a backslash, other
   case) is simply not public and needs a session.
2. The three read-only external API routes need a valid ``X-API-Key``
   (constant-time comparison), as in the app.
3. Every other path needs a live session: the ``cognito_session`` cookie must
   carry a valid itsdangerous signature (same key derivation, salt and 12 h
   maximum age as the app), and the ``Sessions`` row for its ID must exist,
   not be revoked and not be past ``expires_at``.

A denied ``/api/...`` request gets 401 (``Unauthorized``; the dashboard
script sends the browser to sign in). A denied page gets the ACCESS_DENIED
gateway response, a 302 to ``/prod/auth/login``.

Only the standard library and boto3 (from the Lambda runtime) are used.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
import zlib

logger = logging.getLogger()
logger.setLevel(logging.INFO)

COOKIE_NAME = "cognito_session"
SESSION_SALT = b"qw-session"
SESSION_MAX_AGE_SECONDS = 12 * 3600
SECRET_CACHE_SECONDS = 300
# After a failed cookie check, re-read the key at most this often (rotation).
SECRET_RECHECK_SECONDS = 30

PUBLIC_PATHS = frozenset({
    "/api/v1/health",
    "/auth/login",
    "/auth/callback",
    "/auth/logout",
})
STATIC_RE = re.compile(r"^/static/[A-Za-z0-9_-]+\.(?:js|css|svg)$")
API_KEY_PATHS = (
    re.compile(r"^/api/v1/quotawarden/summary$"),
    re.compile(r"^/api/v1/accounts/[0-9]{12}/quotawarden$"),
    re.compile(r"^/api/v1/quotawarden/export$"),
)

_secrets: dict[str, tuple[float, str]] = {}
_clients: dict[str, object] = {}


class Unauthorized(Exception):
    """API Gateway maps an authorizer error with this exact message to 401."""

    def __init__(self):
        super().__init__("Unauthorized")


# ---------------------------------------------------------------------------
# AWS access (lazy, so tests can inject fakes)
# ---------------------------------------------------------------------------

def _client(name: str):
    if name not in _clients:
        import boto3

        _clients[name] = boto3.client(name)
    return _clients[name]


def _secret(env_name: str, max_age: float = SECRET_CACHE_SECONDS) -> str:
    arn = os.environ.get(env_name, "")
    if not arn:
        return ""
    cached = _secrets.get(arn)
    now = time.monotonic()
    if cached and now - cached[0] < max_age:
        return cached[1]
    value = _client("secretsmanager").get_secret_value(SecretId=arn)["SecretString"]
    _secrets[arn] = (now, value)
    return value


def _session_row(session_id: str) -> dict | None:
    key = hashlib.sha256(session_id.encode()).hexdigest()
    resp = _client("dynamodb").get_item(
        TableName=os.environ["SESSIONS_TABLE"],
        Key={"session_id": {"S": key}},
        ConsistentRead=True,
        ProjectionExpression="revoked, expires_at",
    )
    return resp.get("Item")


# ---------------------------------------------------------------------------
# Path handling
# ---------------------------------------------------------------------------

def app_path(event: dict) -> str | None:
    """The path after the stage, or None when the request is not under the stage."""
    ctx = event.get("requestContext") or {}
    stage = str(ctx.get("stage") or os.environ.get("STAGE_NAME", "prod"))
    full = ctx.get("path")
    if not isinstance(full, str) or not stage:
        return None
    base = "/" + stage
    if full == base:
        rest = "/"
    elif full.startswith(base + "/"):
        rest = full[len(base):]
    else:
        return None
    # The proxy path API Gateway passes on must be the same request.
    if event.get("path") not in (None, rest):
        return None
    return rest


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or bool(STATIC_RE.match(path))


def is_api_key_path(path: str) -> bool:
    return any(p.match(path) for p in API_KEY_PATHS)


# ---------------------------------------------------------------------------
# Headers and cookies
# ---------------------------------------------------------------------------

def _header_values(event: dict, name: str) -> list[str]:
    name = name.lower()
    values: list[str] = []
    for k, v in (event.get("multiValueHeaders") or {}).items():
        if k.lower() == name and isinstance(v, list):
            values.extend(str(x) for x in v)
    if not values:
        for k, v in (event.get("headers") or {}).items():
            if k.lower() == name and v is not None:
                values.append(str(v))
    return values


def cookie_value(event: dict, name: str) -> str | None:
    """First cookie called ``name`` (the one the app's Werkzeug parser uses)."""
    for header in _header_values(event, "cookie"):
        for part in header.split(";"):
            k, sep, v = part.strip().partition("=")
            if sep and k == name:
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] == '"':
                    v = v[1:-1]
                return v
    return None


# ---------------------------------------------------------------------------
# itsdangerous URLSafeTimedSerializer verification (stdlib only)
# ---------------------------------------------------------------------------

def _b64decode(data: str) -> bytes:
    raw = data.encode("ascii")
    return base64.urlsafe_b64decode(raw + b"=" * (-len(raw) % 4))


def verify_signed_cookie(value: str, secret_key: str, salt: bytes = SESSION_SALT,
                         max_age: int = SESSION_MAX_AGE_SECONDS, now: float | None = None) -> dict | None:
    """Payload of a URLSafeTimedSerializer(secret_key, salt).dumps(...) value, or None.

    Same checks as itsdangerous 2.x with the app's signer settings
    (cognito_auth._serializer): HMAC-SHA256 with the django-concat key
    derivation, then 0 <= age <= max_age.
    """
    if not value or not secret_key or len(value) > 4096:
        return None
    try:
        signed, sig = value.rsplit(".", 1)
        payload, ts = signed.rsplit(".", 1)
        key = hashlib.sha256(salt + b"signer" + secret_key.encode()).digest()
        expected = hmac.new(key, signed.encode("ascii"), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _b64decode(sig)):
            return None
        issued = int.from_bytes(_b64decode(ts), "big")
        age = int(time.time() if now is None else now) - issued
        if age < 0 or age > max_age:
            return None
        compressed = payload.startswith(".")
        body = _b64decode(payload[1:] if compressed else payload)
        if compressed:
            body = zlib.decompress(body)
        data = json.loads(body.decode("utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def session_is_live(event: dict, now: float | None = None) -> bool:
    cookie = cookie_value(event, COOKIE_NAME)
    if not cookie:
        return False
    data = verify_signed_cookie(cookie, _secret("FLASK_SECRET_KEY_SECRET_ARN"), now=now)
    if data is None:
        # The key may have been rotated: re-read it (at most every 30 s).
        data = verify_signed_cookie(
            cookie, _secret("FLASK_SECRET_KEY_SECRET_ARN", max_age=SECRET_RECHECK_SECONDS), now=now)
    sid = (data or {}).get("s")
    if not isinstance(sid, str) or not sid:
        return False
    row = _session_row(sid)
    if not row:
        return False
    if (row.get("revoked") or {}).get("BOOL") is True:
        return False
    try:
        expires_at = int((row.get("expires_at") or {}).get("N", "0"))
    except ValueError:
        return False
    return expires_at > int(time.time() if now is None else now)


def api_key_is_valid(event: dict) -> bool:
    values = _header_values(event, "x-api-key")
    configured = _secret("API_KEY_SECRET_ARN")
    if len(values) != 1 or not values[0] or not configured:
        return False
    return hmac.compare_digest(values[0].encode(), configured.encode())


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------

def _policy(effect: str, event: dict, principal: str) -> dict:
    return {
        "principalId": principal,
        "policyDocument": {
            "Version": "2012-10-17",
            "Statement": [{
                "Action": "execute-api:Invoke",
                "Effect": effect,
                "Resource": event.get("methodArn", ""),
            }],
        },
    }


def decide(event: dict, now: float | None = None) -> str:
    """'allow', 'deny' (a page: redirect to sign in) or 'unauthorized' (an API call: 401)."""
    path = app_path(event)
    if path is None:
        return "deny"
    if is_public(path):
        return "allow"
    denied = "unauthorized" if path.startswith("/api/") else "deny"
    if is_api_key_path(path):
        return "allow" if api_key_is_valid(event) else denied
    return "allow" if session_is_live(event, now=now) else denied


def handler(event, _context):
    try:
        result = decide(event)
    except Exception:
        # Fail closed (secrets or the sessions table unreachable).
        logger.exception("Authorizer error; denying")
        result = "deny"
    if result == "allow":
        return _policy("Allow", event, "quotawarden")
    logger.info("QW_AUTHZ_DENY %s %s", result, (event.get("requestContext") or {}).get("requestId", ""))
    if result == "unauthorized":
        raise Unauthorized()
    return _policy("Deny", event, "anonymous")
