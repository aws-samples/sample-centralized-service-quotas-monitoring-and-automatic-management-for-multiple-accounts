"""Cognito OIDC authentication for QuotaWarden.

Authorization code flow with PKCE and server-side sessions:

- ``/auth/callback`` checks ``state`` against a short-lived signed login
  cookie, exchanges the code with the PKCE verifier, requires a valid ID
  token and creates a server-side session. The browser cookie holds only a
  signed session ID.
- ``cognito_before_request`` requires a live session on every route except
  the exempt paths and the three read-only external API routes, which use
  the API key instead. The signed-in user's email and ``sub`` are put
  on ``flask.g`` for logging and audit.
- ``/auth/logout`` revokes the session server-side and the refresh token at
  Cognito.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import time
import urllib.parse

import jwt
import requests as http_requests
from flask import Blueprint, current_app, g, jsonify, make_response, redirect, request
from jwt import PyJWKClient

from app.services import session_store

logger = logging.getLogger(__name__)

cognito_auth_bp = Blueprint("cognito_auth", __name__)

COOKIE_NAME = "cognito_session"
CSRF_COOKIE_NAME = "qw_csrf"
CSRF_HEADER_NAME = "X-QW-CSRF"
ADMIN_GROUP = "QuotaWardenAdmins"
VIEWER_GROUP = "QuotaWardenViewers"
LOGIN_COOKIE_NAME = "qw_login"
LOGIN_MAX_AGE_SECONDS = 600

# Paths exempt from Cognito authentication
EXEMPT_PATHS = {
    "/api/v1/health",
    "/auth/login",
    "/auth/callback",
    "/auth/logout",
}

# The only routes the API key works on. All are read-only.
API_KEY_PATHS = (
    re.compile(r"^/api/v1/quotawarden/summary$"),
    re.compile(r"^/api/v1/accounts/[0-9]{12}/quotawarden$"),
    re.compile(r"^/api/v1/quotawarden/export$"),
)

# JWKS client cache (one per user pool, cached for 1 hour)
_jwks_clients: dict[str, PyJWKClient] = {}


def _is_exempt_path(path: str) -> bool:
    return path in EXEMPT_PATHS


def is_api_key_path(path: str) -> bool:
    return any(p.match(path) for p in API_KEY_PATHS)


def _has_valid_api_key() -> bool:
    """Check the X-API-Key header (constant-time comparison)."""
    api_key = request.headers.get("X-API-Key", "")
    configured_key = current_app.config.get("API_KEY", "")
    if not api_key or not configured_key:
        return False
    return hmac.compare_digest(api_key, configured_key)


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------

def _signing_key() -> str:
    """Return the cookie signing key. There is no fallback."""
    secret = current_app.config.get("FLASK_SECRET_KEY") or current_app.config.get("SECRET_KEY")
    if not secret:
        raise RuntimeError("FLASK_SECRET_KEY is not set; refusing to sign or verify session cookies")
    return secret


def _serializer(salt: str):
    from itsdangerous import URLSafeTimedSerializer

    # HMAC-SHA256 (itsdangerous defaults to SHA-1). The API Gateway
    # authorizer (deploy/lambda/web_authorizer) verifies the same format.
    return URLSafeTimedSerializer(_signing_key(), salt=salt, signer_kwargs={"digest_method": hashlib.sha256})


def _encode_cookie(data: dict, salt: str = "qw-session") -> str:
    return _serializer(salt).dumps(data)


def _decode_cookie(value: str, max_age: int = session_store.SESSION_MAX_AGE_SECONDS,
                   salt: str = "qw-session") -> dict | None:
    from itsdangerous import BadSignature, SignatureExpired

    try:
        data = _serializer(salt).loads(value, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None
    except Exception:
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# Session storage
# ---------------------------------------------------------------------------

def _session_db():
    """The Sessions table (``SESSION_DB`` config overrides it, e.g. in tests)."""
    db = current_app.config.get("SESSION_DB")
    if db is not None:
        return db
    if not hasattr(current_app, "_session_db"):
        from app.api.guards import rm

        current_app._session_db = session_store.SessionDB.from_read_model(rm())
    return current_app._session_db


def csrf_token_for(session_id: str) -> str:
    """Session-bound CSRF token: base64url(HMAC-SHA256(signing key, "qw-csrf:" + session id))."""
    mac = hmac.new(_signing_key().encode(), ("qw-csrf:" + session_id).encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


def _claim_groups(claims: dict) -> list[str]:
    groups = claims.get("cognito:groups") or []
    if isinstance(groups, str):
        groups = [groups]
    return sorted({str(x) for x in groups if str(x).strip()})


def _session_id_from_cookie() -> str | None:
    value = request.cookies.get(COOKIE_NAME)
    if not value:
        return None
    data = _decode_cookie(value)
    sid = (data or {}).get("s")
    return sid if isinstance(sid, str) and sid else None


def load_session() -> dict | None:
    """Return the live server-side session for this request, or None. Sets ``g`` identity."""
    sid = _session_id_from_cookie()
    if not sid:
        return None
    try:
        record = session_store.get(_session_db(), sid)
    except Exception:
        logger.exception("Session lookup failed")
        return None
    if record is None:
        return None
    g.qw_session_id = sid
    g.qw_user_email = record.get("email", "")
    g.qw_user_name = record.get("username", "")
    g.qw_user_sub = record.get("sub", "")
    g.qw_groups = tuple(str(x) for x in (record.get("groups") or []))
    return record


# ---------------------------------------------------------------------------
# JWT verification
# ---------------------------------------------------------------------------

def _get_jwks_client() -> PyJWKClient | None:
    pool_id = current_app.config.get("COGNITO_USER_POOL_ID", "")
    if not pool_id:
        return None
    if pool_id in _jwks_clients:
        return _jwks_clients[pool_id]
    region = pool_id.split("_")[0] if "_" in pool_id else "us-east-1"
    jwks_url = f"https://cognito-idp.{region}.amazonaws.com/{pool_id}/.well-known/jwks.json"
    client = PyJWKClient(jwks_url, cache_keys=True, lifespan=3600)
    _jwks_clients[pool_id] = client
    return client


def _verify_id_token(id_token: str) -> dict | None:
    """Verify a Cognito ID token (RS256, exp, iss, aud, token_use=id). None on failure."""
    pool_id = current_app.config.get("COGNITO_USER_POOL_ID", "")
    client_id = current_app.config.get("COGNITO_APP_CLIENT_ID", "")
    if not pool_id or not client_id or not id_token:
        logger.warning("Cognito not configured or ID token missing — rejecting")
        return None
    region = pool_id.split("_")[0] if "_" in pool_id else "us-east-1"
    issuer = f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"
    jwks_client = _get_jwks_client()
    if not jwks_client:
        return None
    try:
        signing_key = jwks_client.get_signing_key_from_jwt(id_token)
        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=client_id,
            issuer=issuer,
            options={"require": ["exp", "iss", "aud", "token_use"]},
        )
        if claims.get("token_use") != "id":
            logger.warning("Token is not an ID token (token_use=%s)", claims.get("token_use"))
            return None
        return claims
    except jwt.ExpiredSignatureError:
        logger.debug("ID token expired")
        return None
    except jwt.InvalidTokenError as exc:
        logger.warning("ID token verification failed: %s", exc)
        return None
    except Exception as exc:
        logger.error("Unexpected error verifying ID token: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Login flow
# ---------------------------------------------------------------------------

def safe_return_path(path: str | None) -> str:
    """Only same-origin relative paths: one leading '/', no '//' or backslash."""
    if not path or not isinstance(path, str):
        return "/"
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        return "/"
    if any(ord(c) < 0x20 for c in path):
        return "/"
    parsed = urllib.parse.urlsplit(path)
    if parsed.scheme or parsed.netloc:
        return "/"
    return path


def _base_path() -> str:
    """URL prefix from config (the API Gateway stage, /prod), validated by app.base_path."""
    return str(current_app.config.get("QW_BASE_PATH") or "").rstrip("/")


def _public_base() -> str:
    """Public dashboard URL without a trailing '/', from config (never the Host header)."""
    domain = current_app.config.get("DASHBOARD_DOMAIN") or current_app.config.get("CLOUDFRONT_DOMAIN", "")
    return f"https://{domain}{_base_path()}"


def _cookie_path() -> str:
    """Cookie Path: the URL prefix (the API Gateway stage, /prod) or '/'."""
    return _base_path() or "/"


def _login_cookie_path() -> str:
    return _base_path() + "/auth/callback"


def _redirect_uri() -> str:
    return _public_base() + "/auth/callback"


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _login_redirect(original_path: str | None = None):
    """Redirect to the Hosted UI with a random state and PKCE, remembered in a signed cookie."""
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    params = urllib.parse.urlencode({
        "client_id": current_app.config.get("COGNITO_APP_CLIENT_ID", ""),
        "redirect_uri": _redirect_uri(),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "code_challenge": _pkce_challenge(verifier),
        "code_challenge_method": "S256",
    })
    resp = make_response(redirect(f"{current_app.config.get('COGNITO_DOMAIN', '')}/login?{params}"))
    resp.set_cookie(
        LOGIN_COOKIE_NAME,
        _encode_cookie({"st": state, "cv": verifier, "rt": safe_return_path(original_path)}, salt="qw-login"),
        httponly=True, secure=True, samesite="Lax", path=_login_cookie_path(), max_age=LOGIN_MAX_AGE_SECONDS,
    )
    return resp


def _token_request(data: dict) -> dict | None:
    cognito_domain = current_app.config.get("COGNITO_DOMAIN", "")
    payload = {
        "client_id": current_app.config.get("COGNITO_APP_CLIENT_ID", ""),
        "client_secret": current_app.config.get("COGNITO_APP_CLIENT_SECRET", ""),
        **data,
    }
    try:
        resp = http_requests.post(
            f"{cognito_domain}/oauth2/token",
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
        if resp.status_code != 200:
            logger.error("Cognito token request (%s) failed: %s", data.get("grant_type"), resp.status_code)
            return None
        return resp.json()
    except Exception:
        logger.exception("Cognito token request failed")
        return None


def _exchange_code_for_tokens(code: str, code_verifier: str) -> dict | None:
    return _token_request({
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": code_verifier,
        "redirect_uri": _redirect_uri(),
    })


def _refresh_tokens(refresh_token: str) -> dict | None:
    return _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})


def _revoke_refresh_token(refresh_token: str) -> None:
    if not refresh_token:
        return
    try:
        http_requests.post(
            f"{current_app.config.get('COGNITO_DOMAIN', '')}/oauth2/revoke",
            data={"token": refresh_token, "client_id": current_app.config.get("COGNITO_APP_CLIENT_ID", "")},
            auth=(current_app.config.get("COGNITO_APP_CLIENT_ID", ""),
                  current_app.config.get("COGNITO_APP_CLIENT_SECRET", "")),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
    except Exception:
        logger.warning("Cognito token revocation failed", exc_info=True)


def _set_session_cookie(response, session_id: str):
    response.set_cookie(
        COOKIE_NAME,
        value=_encode_cookie({"s": session_id}),
        httponly=True, secure=True, samesite="Lax", path=_cookie_path(),
        max_age=session_store.SESSION_MAX_AGE_SECONDS,
    )
    return response


def _unauthenticated(message: str, clear: bool = True):
    if request.path.startswith("/api/"):
        resp = make_response((jsonify({"error": {"code": 401, "message": message}}), 401))
    else:
        resp = _login_redirect(request.full_path if request.query_string else request.path)
    if clear:
        resp.delete_cookie(COOKIE_NAME, path=_cookie_path())
    return resp


# ---------------------------------------------------------------------------
# Request hooks
# ---------------------------------------------------------------------------

def cognito_before_request():
    """Require a live session everywhere except exempt paths and the API-key routes."""
    if _is_exempt_path(request.path):
        return None
    # The API key is accepted only on the read-only external routes,
    # where @require_api_key enforces it. It never bypasses the session elsewhere.
    if is_api_key_path(request.path):
        return None

    if not request.cookies.get(COOKIE_NAME):
        return _unauthenticated("Authentication required", clear=False)
    record = load_session()
    if record is None:
        return _unauthenticated("Invalid or expired session")

    if time.time() < int(record.get("access_expires_at", 0)):
        return None

    # Hourly re-check with Cognito: refresh and verify the new ID token.
    token_data = _refresh_tokens(record.get("refresh_token", ""))
    claims = _verify_id_token((token_data or {}).get("id_token", "")) if token_data else None
    if not claims or claims.get("sub") != record.get("sub"):
        try:
            session_store.revoke(_session_db(), g.qw_session_id)
        except Exception:
            logger.warning("Could not revoke session after failed refresh", exc_info=True)
        return _unauthenticated("Session expired")
    # Sessions created before the username field existed are audited as
    # "anonymous"; fill identity from the freshly verified ID token.
    if not record.get("username") and claims.get("cognito:username"):
        record = {**record, "username": claims["cognito:username"]}
        g.qw_user_name = record["username"]
    if not record.get("email") and claims.get("email"):
        record = {**record, "email": claims["email"]}
        g.qw_user_email = record["email"]
    # Group membership is re-read from Cognito every hour, so removing a user
    # from QuotaWardenAdmins takes effect within an hour.
    record = {**record, "groups": _claim_groups(claims)}
    g.qw_groups = tuple(record["groups"])
    try:
        session_store.update_access(
            _session_db(), g.qw_session_id, record,
            int(time.time()) + int(token_data.get("expires_in", 3600)),
        )
    except Exception:
        logger.warning("Could not update session after refresh", exc_info=True)
    return None


def _set_csrf_cookie(response, session_id: str) -> None:
    # Readable by the dashboard's script (not HttpOnly) so it can echo it in
    # the X-QW-CSRF header; SameSite=Strict keeps it off cross-site requests.
    response.set_cookie(
        CSRF_COOKIE_NAME, csrf_token_for(session_id),
        httponly=False, secure=True, samesite="Strict", path=_cookie_path(),
        max_age=session_store.SESSION_MAX_AGE_SECONDS,
    )


def cognito_after_request(response):
    """Set the CSRF cookie for a live session; audit every state-changing call."""
    sid = getattr(g, "qw_session_id", None)
    if sid:
        try:
            if request.cookies.get(CSRF_COOKIE_NAME) != csrf_token_for(sid):
                _set_csrf_cookie(response, sid)
        except RuntimeError:
            logger.warning("CSRF cookie not set: signing key missing")
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        # Only the Cognito sub is logged, never the email or username.
        sub = getattr(g, "qw_user_sub", "")
        logger.info(
            "audit: %s %s by %s -> %s",
            request.method, request.path,
            f"sub={sub}" if sub else "anonymous", response.status_code,
        )
    return response


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@cognito_auth_bp.route("/auth/callback")
def auth_callback():
    """Finish login: check state, exchange the code with PKCE, require a valid ID token."""
    login = _decode_cookie(request.cookies.get(LOGIN_COOKIE_NAME, ""), max_age=LOGIN_MAX_AGE_SECONDS,
                           salt="qw-login")
    error = request.args.get("error")
    if error:
        logger.warning("Cognito callback error: %s", error)
        return _login_redirect()
    state = request.args.get("state", "")
    if not login or not state or not hmac.compare_digest(str(login.get("st", "")), state):
        logger.warning("Login callback rejected: state missing or does not match the login cookie")
        return make_response(("Login expired or invalid. Please sign in again.", 400))
    code = request.args.get("code")
    if not code:
        return _login_redirect(login.get("rt"))

    token_data = _exchange_code_for_tokens(code, str(login.get("cv", "")))
    if not token_data:
        return _login_redirect(login.get("rt"))
    claims = _verify_id_token(token_data.get("id_token", ""))
    if claims is None:
        logger.warning("Login rejected: ID token missing or invalid")
        return make_response(("Sign-in could not be verified. Please try again.", 401))

    session_id = session_store.create(
        _session_db(),
        refresh_token=token_data.get("refresh_token", ""),
        sub=claims.get("sub", ""),
        email=claims.get("email", ""),
        username=claims.get("cognito:username", ""),
        groups=_claim_groups(claims),
        access_expires_at=int(time.time()) + int(token_data.get("expires_in", 3600)),
    )
    logger.info("Authenticated user: sub=%s", claims.get("sub", "") or "unknown")
    resp = make_response(redirect(_base_path() + safe_return_path(login.get("rt"))))
    _set_session_cookie(resp, session_id)
    _set_csrf_cookie(resp, session_id)
    resp.delete_cookie(LOGIN_COOKIE_NAME, path=_login_cookie_path())
    return resp


@cognito_auth_bp.route("/auth/login")
def auth_login():
    """Start the Hosted UI sign-in (the API Gateway authorizer sends signed-out pages here).

    After sign-in the browser returns to the dashboard root."""
    return _login_redirect()


@cognito_auth_bp.route("/auth/logout")
def auth_logout():
    """Revoke the session server-side and at Cognito, clear the cookie, sign out of the Hosted UI."""
    sid = _session_id_from_cookie()
    if sid:
        try:
            old = session_store.revoke(_session_db(), sid)
            _revoke_refresh_token((old or {}).get("refresh_token", ""))
        except Exception:
            logger.warning("Session revocation at logout failed", exc_info=True)
    params = urllib.parse.urlencode({
        "client_id": current_app.config.get("COGNITO_APP_CLIENT_ID", ""),
        "logout_uri": _public_base() + "/",
    })
    resp = make_response(redirect(f"{current_app.config.get('COGNITO_DOMAIN', '')}/logout?{params}"))
    resp.delete_cookie(COOKIE_NAME, path=_cookie_path())
    resp.delete_cookie(CSRF_COOKIE_NAME, path=_cookie_path())
    return resp
