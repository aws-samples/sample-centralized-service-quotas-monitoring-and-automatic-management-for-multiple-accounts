"""Request guards shared by the dashboard API blueprints.

* Input validation (account ID, region, limits, enums, ``since``).
* Account scope: which accounts this deployment manages. Out-of-scope or
  removed accounts are answered with 404 on every route.
* ``rm()``: the request's read model (``app.config["READ_MODEL"]`` when set,
  else one ``ReadModel.from_env()`` per app).
* ``require_session``: a live server-side Cognito session.
"""

from __future__ import annotations

import functools
import hmac
import logging
import re
import threading
from datetime import datetime, timezone

from flask import abort, current_app, g, has_request_context, jsonify, request

from app.read_model import MAX_LIMIT, ReadFailed, ReadModel

logger = logging.getLogger(__name__)

ACCOUNT_ID_RE = re.compile(r"^\d{12}$")
REGION_RE = re.compile(r"^[a-z]{2}-(?:[a-z]+-)+\d+$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SERVICE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
# Length is checked before any regex runs, so the regex only ever sees
# short input.
ACCOUNT_ID_LEN = 12
REGION_MAX_LEN = 25
UUID_LEN = 36
SERVICE_MAX_LEN = 64
MAX_QUERY_CHARS = 200

_model_lock = threading.Lock()


def valid_account_id(account_id: str | None) -> bool:
    return (isinstance(account_id, str) and len(account_id) == ACCOUNT_ID_LEN
            and ACCOUNT_ID_RE.fullmatch(account_id) is not None)


def valid_region(region: str | None) -> bool:
    return (isinstance(region, str) and 0 < len(region) <= REGION_MAX_LEN
            and REGION_RE.fullmatch(region) is not None)


def valid_uuid(value: str | None) -> bool:
    return (isinstance(value, str) and len(value) == UUID_LEN
            and UUID_RE.fullmatch(value) is not None)


def valid_service(service: str | None) -> bool:
    return (isinstance(service, str) and 0 < len(service) <= SERVICE_MAX_LEN
            and SERVICE_RE.fullmatch(service) is not None)


# ---------------------------------------------------------------------------
# Read model
# ---------------------------------------------------------------------------

def rm():
    """The read model for this app (injected in tests via ``READ_MODEL``)."""
    model = current_app.config.get("READ_MODEL")
    if model is not None:
        return model
    model = getattr(current_app, "_qw_read_model", None)
    if model is None:
        with _model_lock:
            model = getattr(current_app, "_qw_read_model", None)
            if model is None:
                secret = current_app.config.get("FLASK_SECRET_KEY") or current_app.config.get("SECRET_KEY") or ""
                model = ReadModel.from_env(secret=secret)
                current_app._qw_read_model = model
    return model


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------

def registered_account_ids() -> frozenset[str]:
    """Accounts this deployment manages.
    Precedence: the Accounts table (active and paused) when it lists at least
    one account; else the ``_direct_scope`` fallback row. When a table read
    fails and no source gives an id, raises ``ReadFailed`` (the request gets
    a 503).
    """
    if has_request_context() and "qw_scope_ids" in g:
        return g.qw_scope_ids
    # Outside an app context (helpers called directly) there is no read
    # model, so the scope is empty.
    model = rm() if current_app else None
    table_failures = 0
    result: frozenset[str] | None = None
    if model is not None:
        try:
            ids = model.registered_ids()
            if ids:
                result = frozenset(ids)
        except ReadFailed as exc:
            table_failures += 1
            logger.warning("Accounts table unreadable (%s); using the fallback scope", exc.reason)
    if result is None:
        ids: set[str] = set()
        if model is not None:
            try:
                ids = set(model.direct_scope_ids() or ())
            except ReadFailed as exc:
                table_failures += 1
                logger.warning("Direct scope row unreadable (%s)", exc.reason)
        # A failed table read with no fallback ids is a read failure (503),
        # never an empty scope.
        if not ids and table_failures:
            raise ReadFailed("Accounts", "AllScopeSourcesFailed")
        result = frozenset(ids)
    if has_request_context():
        g.qw_scope_ids = result
    return result


def account_in_scope(account_id: str) -> bool:
    return account_id in registered_account_ids()


def require_valid_account(account_id: str | None):
    """400 for a malformed ID, 404 for an unregistered one, else None."""
    if not valid_account_id(account_id):
        return jsonify({"error": {"code": 400, "message": "Invalid account_id format"}}), 400
    if not account_in_scope(account_id):
        return jsonify({"error": {"code": 404, "message": "Account not found"}}), 404
    return None


def account_index() -> list[dict]:
    """The cached account index for the accounts in scope."""
    return rm().account_index(registered_account_ids())


# ---------------------------------------------------------------------------
# Query parameters (abort with a JSON 400 on bad input)
# ---------------------------------------------------------------------------

def parse_limit(default: int, maximum: int = MAX_LIMIT) -> int:
    raw = request.args.get("limit")
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        abort(400, description=f"limit must be an integer from 1 to {maximum}")
    if not 1 <= value <= maximum:
        abort(400, description=f"limit must be an integer from 1 to {maximum}")
    return value


def parse_enum(name: str, allowed, default: str | None = None) -> str | None:
    raw = (request.args.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw not in allowed:
        abort(400, description=f"{name} must be one of: " + ", ".join(sorted(allowed)))
    return raw


def parse_enum_list(name: str, allowed) -> list[str] | None:
    raw = (request.args.get(name) or "").strip().lower()
    if not raw:
        return None
    values = [v.strip() for v in raw.split(",") if v.strip()]
    if not values or any(v not in allowed for v in values):
        abort(400, description=f"{name} must be a comma list of: " + ", ".join(sorted(allowed)))
    return values


def parse_query() -> str | None:
    raw = (request.args.get("q") or "").strip()
    if len(raw) > MAX_QUERY_CHARS:
        abort(400, description=f"q must be {MAX_QUERY_CHARS} characters or less")
    return raw or None


def parse_account_param() -> str | None:
    """Optional ``account_id`` query parameter: 400 if malformed, 404 if not in scope."""
    raw = (request.args.get("account_id") or "").strip()
    if not raw:
        return None
    if not valid_account_id(raw):
        abort(400, description="Invalid account_id format")
    if not account_in_scope(raw):
        abort(404, description="Account not found")
    return raw


def parse_region_param() -> str | None:
    raw = (request.args.get("region") or "").strip()
    if not raw:
        return None
    if not valid_region(raw):
        abort(400, description="Invalid region format")
    return raw


def parse_service_param() -> str | None:
    raw = (request.args.get("service") or "").strip().lower()
    if not raw:
        return None
    if not valid_service(raw):
        abort(400, description="Invalid service format")
    return raw


def parse_since() -> str | None:
    raw = (request.args.get("since") or "").strip()
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        abort(400, description="since must be an ISO 8601 timestamp")
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).isoformat()


def cursor_param() -> str | None:
    raw = request.args.get("next")
    return raw or None


# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------

def require_session(f):
    """Require a live server-side Cognito session.

    The API key does not bypass this: it is accepted only on the three
    read-only external routes (see cognito_auth.API_KEY_PATHS). The user's
    identity is on ``flask.g`` for logging and audit.
    """
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        from app.api.cognito_auth import load_session
        if getattr(g, "qw_session_id", None) is None and load_session() is None:
            return jsonify({"error": {"code": 401, "message": "Authentication required"}}), 401
        if request.method not in SAFE_METHODS and not csrf_ok():
            return jsonify({"error": {"code": 403, "message": "CSRF token missing or invalid"}}), 403
        return f(*args, **kwargs)
    return decorated


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def csrf_ok() -> bool:
    """The X-QW-CSRF header matches this session's token (constant-time compare)."""
    from app.api.cognito_auth import CSRF_HEADER_NAME, csrf_token_for
    sid = getattr(g, "qw_session_id", None)
    sent = request.headers.get(CSRF_HEADER_NAME, "")
    if not sid or not sent:
        return False
    try:
        expected = csrf_token_for(sid)
    except RuntimeError:
        return False
    return hmac.compare_digest(sent.encode(), expected.encode())


def groups() -> tuple[str, ...]:
    return tuple(getattr(g, "qw_groups", ()) or ())


def is_admin() -> bool:
    from app.api.cognito_auth import ADMIN_GROUP
    return ADMIN_GROUP in groups()


def require_admin(f):
    """Session (and CSRF for unsafe methods) plus membership of QuotaWardenAdmins.

    Users in QuotaWardenViewers, or in no group, are read-only.
    """
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not is_admin():
            return jsonify({"error": {"code": 403, "message": "Admin role required"}}), 403
        return f(*args, **kwargs)
    return require_session(decorated)


def current_user() -> str:
    """The signed-in user's email or username, else a fixed label."""
    return getattr(g, "qw_user_email", "") or getattr(g, "qw_user_name", "") or "dashboard"


def log_actor() -> str:
    """Who to name in log lines: the Cognito sub, never an email or username."""
    sub = getattr(g, "qw_user_sub", "") if has_request_context() else ""
    return f"sub={sub}" if sub else "anonymous"
