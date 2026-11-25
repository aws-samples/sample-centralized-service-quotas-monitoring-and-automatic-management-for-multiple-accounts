"""Bulk and per-account actions (``/api/v1/quotawarden-internal/``).

The web tier never acts in a customer account. Every action here is written
as ``AmRequests`` items (puts only); the scheduler picks them up, runs them
and sets each item's ``status`` (pending, running, done, failed, skipped)
and ``result``. One POST is one ``request_id`` (also stored as ``batch_id``);
each item's sort key ``target`` is ``{account_id}#{region}``, or
``{account_id}#*`` for account-level actions.

All POST routes need an Admin session and the CSRF header (guards.require_admin).
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

from app.api import guards
from app.api.guards import require_admin, require_session
from app.read_model import LEVELS

logger = logging.getLogger(__name__)

actions_bp = Blueprint("actions_api", __name__)

BASE = "/api/v1/quotawarden-internal"
MAX_TARGETS = 5000
SAMPLE_IDS = 20
FAILED_SAMPLE = 20
REQUEST_TTL_SECONDS = 30 * 24 * 3600

# action -> (allowed modes, mode required). An empty tuple means "no mode".
ACTIONS: dict[str, tuple[tuple[str, ...], bool]] = {
    "enable": (("notify_only", "notify_and_adjust"), False),
    "disable": ((), False),
    "set_mode": (("observe", "notify_only", "notify_and_adjust"), True),
    "enforce": (("on", "off"), True),
    "pause": ((), False),
    "resume": ((), False),
    "collect_now": ((), False),
}
REGION_ACTIONS = frozenset({"enable", "disable", "enforce"})
# The kill switch (QUOTAWARDEN_PAUSED / mode) blocks these, as it blocks manual AM changes.
KILL_SWITCH_ACTIONS = frozenset({"enable", "disable", "set_mode", "enforce"})
FILTER_KEYS = frozenset({"account_ids", "status", "level", "am_mode"})
ACCOUNT_STATUSES = ("active", "paused")
ACCOUNT_LEVELS = LEVELS + ("no_data",)
AM_MODES = ("observe", "notify_only", "notify_and_adjust")
REQUEST_STATUSES = ("pending", "running", "done", "failed", "skipped")


def _error(code: int, message: str, **extra):
    body = {"error": {"code": code, "message": message, **extra}}
    return jsonify(body), code


def request_items(request_id: str, targets: list[str], action: str, mode: str | None) -> list[dict]:
    """AmRequests items for one POST, exactly as the table schema expects."""
    now = datetime.now(timezone.utc)
    user = guards.current_user()
    base = {
        "request_id": request_id,
        "batch_id": request_id,
        "action": action,
        "status": "pending",
        "requested_by": user,
        "requested_at": now.isoformat(),
        "expires_ttl": int(time.time()) + REQUEST_TTL_SECONDS,
    }
    if mode:
        base["mode"] = mode
    return [{**base, "target": t} for t in targets]


def write_requests(targets: list[str], action: str, mode: str | None) -> str:
    """Write one request (one item per target) and return its request_id."""
    request_id = str(uuid.uuid4())
    guards.rm().put_requests(request_items(request_id, targets, action, mode))
    logger.info("audit: %s requested %s%s for %d target(s), request %s", guards.log_actor(), action,
                f" ({mode})" if mode else "", len(targets), request_id)
    return request_id


def kill_switch_message() -> str | None:
    from app.services import am_policy
    return am_policy.manual_changes_blocked()


def allowlist_regions() -> tuple[str, ...]:
    regions = tuple(getattr(guards.rm(), "region_allowlist", ()) or ())
    if not regions:
        from app.config import Config
        regions = tuple(sorted(getattr(Config, "REGION_ALLOWLIST", ()) or ()))
    return regions


# ---------------------------------------------------------------------------
# POST bulk
# ---------------------------------------------------------------------------

def _parse_bulk(body):
    """Validate a bulk body. Returns (spec, None) or (None, error response)."""
    if not isinstance(body, dict):
        return None, _error(400, "Body must be a JSON object")
    action = body.get("action")
    if action not in ACTIONS:
        return None, _error(400, "action must be one of: " + ", ".join(ACTIONS))
    modes, required = ACTIONS[action]
    mode = body.get("mode")
    if mode in (None, ""):
        mode = None
        if required:
            return None, _error(400, f"mode is required for {action}: " + ", ".join(modes))
    elif not isinstance(mode, str) or mode not in modes:
        if not modes:
            return None, _error(400, f"{action} takes no mode")
        return None, _error(400, f"mode for {action} must be one of: " + ", ".join(modes))
    dry_run = body.get("dry_run", False)
    if not isinstance(dry_run, bool):
        return None, _error(400, "dry_run must be true or false")

    flt = body.get("filter") or {}
    if not isinstance(flt, dict):
        return None, _error(400, "filter must be an object")
    unknown = set(flt) - FILTER_KEYS
    if unknown:
        return None, _error(400, "Unknown filter keys: " + ", ".join(sorted(unknown)))
    account_ids = flt.get("account_ids")
    if account_ids is not None:
        if not isinstance(account_ids, list) or not account_ids:
            return None, _error(400, "filter.account_ids must be a non-empty list")
        if len(account_ids) > MAX_TARGETS:
            return None, _error(400, f"filter.account_ids lists {len(account_ids)} accounts; "
                                     f"the limit is {MAX_TARGETS} per request")
        if not all(isinstance(a, str) and guards.valid_account_id(a) for a in account_ids):
            return None, _error(400, "Every filter.account_ids entry must be a 12-digit account ID")
        account_ids = sorted(set(account_ids))
    for key, allowed in (("status", ACCOUNT_STATUSES), ("level", ACCOUNT_LEVELS), ("am_mode", AM_MODES)):
        value = flt.get(key)
        if value is not None and value not in allowed:
            return None, _error(400, f"filter.{key} must be one of: " + ", ".join(allowed))

    regions = body.get("regions")
    allow = allowlist_regions()
    if action in REGION_ACTIONS:
        if regions is None:
            regions = list(allow)
        elif (not isinstance(regions, list) or not regions
              or not all(isinstance(r, str) and r in allow for r in regions)):
            return None, _error(400, "regions must be a non-empty list of: " + ", ".join(allow))
        regions = sorted(set(regions))
        if not regions:
            return None, _error(400, "No regions are configured for QuotaWarden")
    elif regions is not None:
        return None, _error(400, f"{action} applies to whole accounts; do not send regions")
    else:
        regions = []

    return {
        "action": action, "mode": mode, "dry_run": dry_run, "account_ids": account_ids,
        "status": flt.get("status"), "level": flt.get("level"), "am_mode": flt.get("am_mode"),
        "regions": regions,
    }, None


def _select_accounts(spec) -> tuple[list[str] | None, object]:
    """The account IDs the filter selects (AND of every given key), or an error response."""
    scope = guards.registered_account_ids()
    if spec["account_ids"] is not None:
        missing = [a for a in spec["account_ids"] if a not in scope]
        if missing:
            return None, _error(404, f"{len(missing)} account_ids are not registered",
                                not_registered=missing[:SAMPLE_IDS])
    index = guards.account_index()
    wanted = set(spec["account_ids"]) if spec["account_ids"] is not None else None
    selected = [
        e["account_id"] for e in index
        if (wanted is None or e["account_id"] in wanted)
        and (spec["status"] is None or e["status"] == spec["status"])
        and (spec["level"] is None or e["worst_level"] == spec["level"])
        and (spec["am_mode"] is None or e["am_mode"] == spec["am_mode"])
    ]
    return sorted(selected), None


@actions_bp.route(f"{BASE}/bulk", methods=["POST"])
@require_admin
def bulk():
    """One action across many accounts (and regions): dry run counts, or write the requests."""
    spec, err = _parse_bulk(request.get_json(silent=True))
    if err:
        return err
    if spec["action"] in KILL_SWITCH_ACTIONS:
        blocked = kill_switch_message()
        if blocked:
            return _error(409, blocked)
    accounts, err = _select_accounts(spec)
    if err:
        return err
    regions = spec["regions"]
    per_account = len(regions) if regions else 1
    total = len(accounts) * per_account
    if total > MAX_TARGETS:
        return _error(400, f"This request covers {total} targets; the limit is {MAX_TARGETS} per "
                           "request. Narrow the filter or split it.", targets=total)
    if spec["dry_run"]:
        return jsonify({
            "dry_run": True,
            "action": spec["action"],
            "mode": spec["mode"],
            "accounts": len(accounts),
            "regions": len(regions),
            "targets": total,
            "sample_account_ids": accounts[:SAMPLE_IDS],
        }), 200
    if not total:
        return _error(400, "No accounts match this filter")
    if regions:
        targets = [f"{a}#{r}" for a in accounts for r in regions]
    else:
        targets = [f"{a}#*" for a in accounts]
    batch_id = write_requests(targets, spec["action"], spec["mode"])
    return jsonify({"batch_id": batch_id, "request_id": batch_id, "status": "pending",
                    "accounts": len(accounts), "regions": len(regions), "targets": total}), 202


# ---------------------------------------------------------------------------
# GET bulk/<batch_id>
# ---------------------------------------------------------------------------

@actions_bp.route(f"{BASE}/bulk/<batch_id>", methods=["GET"])
@require_session
def bulk_progress(batch_id: str):
    """Status counts for one request (a bulk batch or a single action)."""
    if not guards.valid_uuid(batch_id):
        return _error(400, "Invalid batch_id format")
    items = guards.rm().request_progress(batch_id)
    if not items:
        return _error(404, "Request not found")
    counts = {s: 0 for s in REQUEST_STATUSES}
    failed = []
    for item in items:
        status = str(item.get("status") or "pending")
        counts[status] = counts.get(status, 0) + 1
        if status == "failed" and len(failed) < FAILED_SAMPLE:
            failed.append({"target": item.get("target", ""), "result": item.get("result", "")})
    finished = counts["done"] + counts["failed"] + counts["skipped"]
    return jsonify({
        "batch_id": batch_id,
        "total": len(items),
        "counts": counts,
        "complete": finished == len(items),
        "failed": failed,
    }), 200


# ---------------------------------------------------------------------------
# POST accounts/<account_id>/collect-now
# ---------------------------------------------------------------------------

@actions_bp.route(f"{BASE}/accounts/<account_id>/collect-now", methods=["POST"])
@require_admin
def collect_now(account_id: str):
    """Ask the scheduler to collect one account now (all its regions)."""
    err = guards.require_valid_account(account_id)
    if err:
        return err
    entry = next((e for e in guards.account_index() if e["account_id"] == account_id), None)
    if entry and entry.get("status") == "paused":
        return _error(409, "This account is paused; resume it before collecting")
    request_id = write_requests([f"{account_id}#*"], "collect_now", None)
    return jsonify({"request_id": request_id, "status": "pending", "account_id": account_id}), 202
