"""QuotaWarden dashboard API blueprint.

Provides REST API endpoints for the QuotaWarden portfolio dashboard:
- Portfolio summary (all accounts)
- Per-account quota records
- CSV export
- Dashboard UI template

Also contains pure helper functions for filtering, sorting, searching,
computing summaries, and exporting CSV data.

Requirements: 7.1, 7.2, 7.7, 7.8, 9.1–9.6, 10.1–10.3
"""

from __future__ import annotations

import csv
import io
import logging
import re

from flask import Blueprint, Response, g, jsonify, render_template, request

from app.api.auth import require_api_key
from app.services import cache_generation, read_cache
from app.models.db_client import DynamoDBClient

logger = logging.getLogger(__name__)

quotawarden_bp = Blueprint("quotawarden", __name__)

# ---------------------------------------------------------------------------
# Validation, session and scope (implemented in app.api.guards)
# ---------------------------------------------------------------------------

from app.api import guards  # noqa: E402
from app.api.guards import require_admin, require_session  # noqa: E402,F401  (re-exported for existing imports)
from app.read_model import CursorError, ReadFailed  # noqa: E402

_ACCOUNT_ID_RE = guards.ACCOUNT_ID_RE
_REGION_RE = guards.REGION_RE


def _valid_account_id(account_id: str) -> bool:
    """Return True if account_id is a 12-digit numeric string."""
    return guards.valid_account_id(account_id)


def _valid_region(region: str) -> bool:
    """Return True if region matches the standard AWS region format."""
    return guards.valid_region(region)


def _get_db_client() -> DynamoDBClient:
    """Get or create a DynamoDBClient instance (used by the write routes)."""
    from flask import current_app

    if not hasattr(current_app, "_db_client"):
        current_app._db_client = DynamoDBClient()
    return current_app._db_client


def _direct_account_ids() -> frozenset[str]:
    """Registered account IDs (see guards.registered_account_ids)."""
    return guards.registered_account_ids()


def _account_explicitly_in_scope(account_id: str) -> bool:
    """True only for a registered account."""
    return account_id in _direct_account_ids()


def _account_in_scope(account_id: str) -> bool:
    """True when *account_id* is one QuotaWarden currently manages."""
    return account_id in _direct_account_ids()


def _filter_internal_items(items: list[dict]) -> list[dict]:
    """Drop internal sentinel rows (``_`` prefix) and out-of-scope accounts."""
    return [
        i for i in items
        if not i.get("account_id", "").startswith("_")
        and _account_in_scope(i.get("account_id", ""))
    ]


def _compute_freshness(last_collection: str | None) -> dict:
    """Evaluate collection data freshness for the dashboard.

    The dashboard previously showed only a raw ``last_collection`` timestamp
    with no way to tell whether the data was current. This derives a staleness
    signal so the UI can warn when collection has silently stopped.

    Staleness threshold is ``2 x QUOTAWARDEN_COLLECTION_INTERVAL`` (default
    interval is 24h, so stale after ~48h): one late/slow cycle is tolerated,
    two consecutive misses surface as stale.

    Args:
        last_collection: ISO-8601 timestamp of the most recent account-config
            write, or ``None`` if nothing has been collected yet.

    Returns:
        dict with ``last_collection`` (echoed), ``age_seconds`` (int or None),
        ``stale`` (bool), ``threshold_seconds`` (int), and ``status`` (one of
        ``"never"``, ``"fresh"``, ``"stale"``, ``"unknown"``).
    """
    from datetime import datetime, timezone
    from app.config import Config

    interval = int(getattr(Config, "QUOTAWARDEN_COLLECTION_INTERVAL", 86400) or 86400)
    threshold = max(interval * 2, 3600)

    result: dict = {
        "last_collection": last_collection,
        "age_seconds": None,
        "stale": False,
        "threshold_seconds": threshold,
        "status": "never",
    }

    if not last_collection:
        # No collection has ever completed — treat as stale so it is visible.
        result["stale"] = True
        return result

    try:
        ts = datetime.fromisoformat(last_collection)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age = int((datetime.now(timezone.utc) - ts).total_seconds())
        # Clamp negative ages (clock skew) to 0.
        age = max(age, 0)
        result["age_seconds"] = age
        result["stale"] = age > threshold
        result["status"] = "stale" if result["stale"] else "fresh"
    except (ValueError, TypeError):
        # Unparseable timestamp — surface as unknown rather than silently fresh.
        result["status"] = "unknown"
        result["stale"] = True

    return result


# ------------------------------------------------------------------
# Pure helper functions
# ------------------------------------------------------------------

VALID_PATH_STATUSES = {
    "healthy",
    "happy_path_in_progress",
    "happy_path_resolved",
    "unhappy_path_alert",
    "unhappy_path_resolved",
}


def get_display_label(path_status: str) -> tuple[str, str]:
    """Return a ``(label, color)`` tuple for a given path_status.

    Mapping:
    - ``"happy_path_in_progress"`` → ``("Auto-Adjusting", "green")``
    - ``"happy_path_resolved"``    → ``("Auto-Adjusted", "green")``
    - ``"unhappy_path_alert"``     → ``("Action Required", "amber")``
    - ``"unhappy_path_resolved"``  → ``("Resolved", "green")``
    - ``"healthy"``                → ``("Healthy", "green")``
    """
    mapping: dict[str, tuple[str, str]] = {
        "happy_path_in_progress": ("Auto-Adjusting", "green"),
        "happy_path_resolved": ("Auto-Adjusted", "green"),
        "unhappy_path_alert": ("Action Required", "amber"),
        "unhappy_path_resolved": ("Resolved", "green"),
        "healthy": ("Healthy", "green"),
    }
    return mapping.get(path_status, ("Unknown", "grey"))


def compute_portfolio_summary(records: list[dict], account_configs: list[dict] | None = None) -> dict:
    """Compute portfolio-level summary counts from quota records and account state.

    ``healthy_count`` is derived per account. Observe mode: no active
    unhappy-path event. Enforcing modes: AM enabled AND compliant AND no active
    unhappy-path event. ``health_reasons`` maps each configured account to the
    reasons it is not healthy (empty list = healthy).

    Returns a dict with ``total_quotas``, ``healthy_count``,
    ``happy_path_count``, and ``unhappy_path_count``.
    """
    happy_path_count = 0
    unhappy_path_count = 0
    unhappy_accounts: set[str] = set()

    for r in records:
        status = r.get("path_status", "")
        if status in ("happy_path_in_progress", "happy_path_resolved"):
            happy_path_count += 1
        elif status in ("unhappy_path_alert",):
            unhappy_path_count += 1
            unhappy_accounts.add(r.get("account_id", ""))
        elif status == "unhappy_path_resolved":
            unhappy_path_count += 1

    # Derive healthy_count from account state.
    # In observe mode QuotaWarden never enables AM and compliance is not
    # evaluated, so "AM enabled + compliant" can never hold. There, an account
    # is healthy when no quota event needs action. Enforcing modes keep the
    # full rule. The mode is the account's effective mode (per-customer
    # override, else the deployment mode).
    healthy_count = 0
    health_reasons: dict[str, list[str]] = {}
    for cfg in account_configs or []:
        acct_id = cfg.get("account_id", "")
        reasons = account_health_reasons(cfg, acct_id in unhappy_accounts)
        health_reasons[acct_id] = reasons
        if not reasons:
            healthy_count += 1

    return {
        "total_quotas": len(records),
        "healthy_count": healthy_count,
        "happy_path_count": happy_path_count,
        "unhappy_path_count": unhappy_path_count,
        "health_reasons": health_reasons,
    }


def account_health_reasons(cfg: dict, has_active_alert: bool) -> list[str]:
    """Why an account is not healthy; an empty list means healthy."""
    from app.services import am_policy
    mode = am_policy.effective_mode(cfg.get("am_mode_effective"))
    reasons: list[str] = []
    if mode != am_policy.MODE_OBSERVE:
        am_status = (cfg.get("auto_management_status", "") or "").lower()
        compliance = (cfg.get("aggregate_compliance_status", "") or cfg.get("config_rule_compliance", "") or "").lower()
        if am_status not in ("enabled", "already_enabled"):
            reasons.append("Automatic Management not enabled (" + (am_status or "unknown").replace("_", " ") + ")")
        if compliance != "compliant":
            reasons.append("compliance " + (compliance or "unknown").replace("_", " "))
    if has_active_alert:
        reasons.append("a quota event needs action")
    return reasons


def filter_records(
    records: list[dict],
    path_status: str | None = None,
    service: str | None = None,
    account_id: str | None = None,
) -> list[dict]:
    """Filter records by path_status, service name, or account_id."""
    result = records
    if path_status:
        result = [r for r in result if r.get("path_status") == path_status]
    if service:
        svc_lower = service.lower()
        result = [
            r for r in result
            if svc_lower in (r.get("service_name", "") or "").lower()
            or svc_lower in (r.get("service_code", "") or "").lower()
        ]
    if account_id:
        result = [r for r in result if r.get("account_id") == account_id]
    return result


def sort_records(
    records: list[dict], sort_by: str, sort_order: str
) -> list[dict]:
    """Sort records by a given field in ascending or descending order."""
    valid_fields = {
        "utilization_pct",
        "last_updated",
        "customer_name",
        "service_name",
    }
    if sort_by not in valid_fields:
        return records

    reverse = sort_order.lower() == "desc"

    def sort_key(r: dict):
        val = r.get(sort_by)
        if val is None:
            return "" if sort_by != "utilization_pct" else 0.0
        if sort_by == "utilization_pct":
            try:
                return float(val)
            except (ValueError, TypeError):
                return 0.0
        return str(val).lower()

    return sorted(records, key=sort_key, reverse=reverse)


def search_records(records: list[dict], query: str) -> list[dict]:
    """Free-text search across customer_name, account_id, service_name, quota_name."""
    if not query:
        return records
    q = query.lower()
    return [
        r for r in records
        if q in (r.get("customer_name", "") or "").lower()
        or q in (r.get("account_id", "") or "").lower()
        or q in (r.get("service_name", "") or "").lower()
        or q in (r.get("quota_name", "") or "").lower()
    ]


_CSV_HEADERS = [
    "account_id",
    "customer_name",
    "service_name",
    "quota_name",
    "utilization_pct",
    "path_status",
    "jira_ticket_key",
    "last_updated",
]


def export_csv(records: list[dict]) -> str:
    """Produce a CSV string from a list of quota record dicts."""
    output = io.StringIO()
    writer = _FormulaSafeCsvWriter(output)
    writer.writerow(_CSV_HEADERS)
    for r in records:
        # None becomes an empty cell (_csv_cell)
        writer.writerow([r.get(h, "") for h in _CSV_HEADERS])
    return output.getvalue()


# ------------------------------------------------------------------
# API Endpoints
# ------------------------------------------------------------------


@quotawarden_bp.route("/api/v1/quotawarden/summary", methods=["GET"])
@require_api_key
def quotawarden_summary():
    """Portfolio summary JSON (API key): totals plus display fields per account."""
    model = guards.rm()
    index = guards.account_index()
    portfolio = model.portfolio_summary(index)
    by_status = portfolio.get("records_by_path_status") or {}
    happy = int(by_status.get("happy_path_in_progress", 0)) + int(by_status.get("happy_path_resolved", 0))
    unhappy = int(by_status.get("unhappy_path_alert", 0)) + int(by_status.get("unhappy_path_resolved", 0))
    summary = {
        "total_accounts": len(index),
        "total_quotas": sum(int(v) for v in by_status.values()),
        "healthy_count": sum(1 for e in index if e["health"] == "ok"),
        "happy_path_count": happy,
        "unhappy_path_count": unhappy,
        "accounts_by_level": portfolio["accounts_by_level"],
        "quotas_by_level": portfolio["quotas_by_level"],
    }
    from app.read_model import public_account
    return jsonify({"summary": summary, "accounts": [public_account(e) for e in index]}), 200


@quotawarden_bp.route(
    "/api/v1/accounts/<account_id>/quotawarden", methods=["GET"]
)
@require_api_key
def quotawarden_account(account_id: str):
    """Per-account quota records JSON with filtering, sorting, and search."""
    err = guards.require_valid_account(account_id)
    if err:
        return err
    return _account_records_response(account_id)


def _account_records_response(account_id: str):
    """One account's quota records with the path_status/service/q/sort filters."""
    records = guards.rm().account_records(account_id)
    names = {e["account_id"]: e for e in guards.account_index()}
    entry = names.get(account_id)
    customer_name = entry["customer_name"] if entry else account_id
    for r in records:
        r.setdefault("customer_name", customer_name)
    records = filter_records(records, path_status=request.args.get("path_status"),
                             service=request.args.get("service"))
    q = request.args.get("q")
    if q:
        records = search_records(records, q)
    records = sort_records(records, request.args.get("sort_by", "last_updated"),
                           request.args.get("sort_order", "desc"))
    for r in records:
        label, color = get_display_label(r.get("path_status", ""))
        r["display_label"] = label
        r["display_color"] = color
    return jsonify({"records": records, "total": len(records)}), 200


@quotawarden_bp.route("/api/v1/quotawarden/export", methods=["GET"])
@require_api_key
def quotawarden_export():
    """CSV export of quota records (streamed) with optional path_status and account_id."""
    from app.api import read_api
    path_status = guards.parse_enum("path_status", VALID_PATH_STATUSES)
    account_id = guards.parse_account_param()
    model = guards.rm()
    deadline = model.export_deadline()
    names = {e["account_id"]: e["name"] for e in guards.account_index()}
    rows = read_api.record_export_rows(model, guards.registered_account_ids(), deadline, names,
                                       path_status, account_id)
    return read_api.csv_stream(_CSV_HEADERS, rows, request.path, deadline, model.export_limiter())


# ------------------------------------------------------------------
# UI Endpoint
# ------------------------------------------------------------------


@quotawarden_bp.route("/")
@quotawarden_bp.route("/quotawarden")
def quotawarden_dashboard():
    """Serve the QuotaWarden dashboard."""
    return render_template("quotawarden_dashboard.html")


@quotawarden_bp.route("/api/v1/health", methods=["GET"])
def health_check():
    """Simple health check endpoint."""
    return jsonify({"status": "ok"}), 200


def _insight_row(acct_id: str, q: dict, thresholds) -> dict:
    """One quota for the API/report: utilization, level, trend and advice."""
    from app import quota_insights as _qi
    value = float(q.get("value", 0) or 0)
    limit_val = float(q.get("limit", 0) or 0)
    pct = round((value / limit_val) * 100, 1) if limit_val > 0 else 0.0
    is_adjustable = q.get("is_adjustable", True)
    region = q.get("region", "")
    level = _qi.level_for(pct, thresholds)
    throttles = int(q.get("throttles") or 0)
    if throttles > 0:
        level = "critical"  # Bedrock: throttled requests count as Critical
    elif q.get("usage_note") == "rate_quota":
        # Per-second/per-minute quota; usage isn't comparable with
        # the limit, so no level and no recommendation.
        level, pct = "unknown", 0.0
    dtb = q.get("days_to_breach")
    dtb = float(dtb) if dtb is not None else None
    if q.get("usage_note") == "rate_quota":
        dtb = None
    quota_code = str(q.get("quota_code") or "")
    if not quota_code:
        source = q.get("sk") or q.get("quota_key") or ""
        quota_code = (str(source).split("#") + ["", ""])[1]
    rec = _qi.recommendation(
        level=level, service_code=q.get("service_code", ""), quota_code=quota_code,
        region=region, limit=limit_val, peak=value, adjustable=bool(is_adjustable),
        days_to_breach=dtb,
    )
    if rec:
        # The link is built from stored fields; the dashboard and the
        # customer report render it only when it is an AWS console URL.
        rec["console_url"] = _safe_console_url(rec.get("console_url"))
    return {
        "account_id": acct_id,
        "service_code": q.get("service_code", ""),
        "service_name": q.get("service_name", ""),
        "quota_name": q.get("quota_name", ""),
        "quota_code": quota_code,
        "region": region,
        "value": value,
        "limit": limit_val,
        "utilization_pct": pct,
        "level": level,
        "trend": q.get("trend", "insufficient_data"),
        "daily_growth": float(q["daily_growth"]) if q.get("daily_growth") is not None else None,
        "days_to_breach": dtb,
        "recommendation": rec,
        "unit": q.get("unit", ""),
        "is_adjustable": is_adjustable,
        "last_updated": q.get("last_updated", ""),
        "usage_source": q.get("usage_source", ""),
        "model_id": q.get("model_id", ""),
        "usage_note": q.get("usage_note", ""),
        "usage_period_seconds": float(q["usage_period_seconds"]) if q.get("usage_period_seconds") is not None else None,
        "throttles": throttles,
        "minutes_at_limit": int(q.get("minutes_at_limit") or 0),
    }


@quotawarden_bp.route("/api/v1/quotawarden-internal/quotas-overview", methods=["GET"])
@require_session
def quotawarden_quotas_overview():
    """Quota utilization rows with the older response keys (paged from the read model).

    Same filters and paging as ``GET quotas`` (``limit`` at most 200, ``next``
    cursor). Counts come from the summaries, not from the loaded page.
    """
    from app.api import read_api
    f = read_api._quota_filters()
    limit = guards.parse_limit(100)
    try:
        page, rows = read_api.quotas_page(limit, guards.cursor_param(), f)
    except CursorError as exc:
        return read_api._cursor_error(exc)
    thresholds = read_api._thresholds()
    index = guards.account_index()
    model = guards.rm()
    if f["account_id"]:
        entry = next((e for e in index if e["account_id"] == f["account_id"]), None)
        counts = dict(entry["counts"]) if entry and entry["has_summary"] else {}
    else:
        counts = model.portfolio_summary(index)["quotas_by_level"]
    level_counts = {name: 0 for name in ("unknown", "ok", "watch", "warning", "critical")}
    for name in ("ok", "watch", "warning", "critical"):
        level_counts[name] = int(counts.get(name, 0) or 0)
    if not counts:
        for r in rows:
            level_counts[r["level"]] = level_counts.get(r["level"], 0) + 1
    with_usage = sum(level_counts.values())
    return jsonify({
        "overview": {
            "total_quotas": with_usage,
            "quotas_with_usage": with_usage,
            "accounts_count": len(index),
            "regions_count": len(model.region_allowlist),
            "level_counts": level_counts,
            "breach_within_30_days": sum(
                1 for r in rows if r["days_to_breach"] is not None and r["days_to_breach"] <= 30),
            "thresholds": {"watch": thresholds.watch, "warning": thresholds.warning,
                           "critical": thresholds.critical},
        },
        "quotas": rows,
        "pagination": {"limit": limit, "total": page.total, "next": page.next, "partial": page.partial},
        "filters": {"regions": list(model.region_allowlist), "accounts": sorted(e["account_id"] for e in index)},
    }), 200


@quotawarden_bp.route("/api/v1/quotawarden-internal/collect", methods=["POST"])
@require_admin
def quotawarden_trigger_collect():
    """Queue a QuotaWarden collection cycle (Collect Now).

    The scheduler service picks the request up within its poll interval and
    runs the orchestrator plus SQS dispatch. Nothing heavy runs in the web
    worker.

    Returns:
        202: Collection queued
        429: Cooldown active — too soon since last dispatch
        409: A collection is already queued or in progress
    """
    from app.config import Config as AppConfig
    from app.services.quota_dispatcher import QuotaDispatcher

    db = _get_db_client()

    # Cooldown guard — use dispatcher's check_cooldown for single source of truth
    try:
        dispatcher = QuotaDispatcher(
            sqs_queue_url=AppConfig.SQS_QUEUE_URL,
            db_client=db,
            config=AppConfig,
        )
        allowed, remaining = dispatcher.check_cooldown()
        if not allowed:
            return jsonify({
                "error": "cooldown_active",
                "remaining_seconds": remaining,
            }), 429
    except Exception:
        # Fail closed: without a cooldown answer nothing is queued.
        logger.warning("Collect Now cooldown check failed; request not queued", exc_info=True)
        return jsonify({
            "error": {"code": 503, "message": "Could not check the collection cooldown. Try again shortly."}
        }), 503

    # The orchestrator never runs inside the web worker.
    # Queue the request; the scheduler service claims it atomically and runs
    # the cycle (orchestrator + SQS dispatch). One pending request at a time.
    from app.services import collection_state

    try:
        queued = collection_state.request_collection(db, requested_by="dashboard")
    except Exception:
        logger.exception("Failed to queue Collect Now request")
        return jsonify({
            "error": {"code": 500, "message": "Could not queue collection"}
        }), 500
    if not queued:
        return jsonify({
            "status": "already_running",
            "message": "A collection is already queued or in progress",
        }), 409

    return jsonify({
        "status": "queued",
        "message": "Collection queued; the scheduler will start it shortly",
    }), 202


# ------------------------------------------------------------------
# Internal endpoints (no API key required — used by the dashboard UI)
# ------------------------------------------------------------------


def _derive_management_type(
    am_status: str,
    am_mode: str,
    assessment_auto_adjust: int = -1,
    assessment_notify_only: int = -1,
) -> str:
    """Derive a human-readable management type from AM status, mode, and assessment.

    If assessment data is available, reflects the EFFECTIVE behavior:
    - If AM is in NotifyAndAdjust but 0 quotas are auto-adjustable,
      shows "Managed (Notify Only)" since that's the real outcome.

    Returns one of:
    - ``"Managed (Notify and Auto-Adjust)"``
    - ``"Managed (Notify Only)"``
    - ``"Not Managed"``
    """
    if am_status in ("enabled", "already_enabled"):
        mode_lower = (am_mode or "").lower()
        is_auto_adjust_mode = "auto_adjust" in mode_lower or "notifyandadjust" in mode_lower

        if is_auto_adjust_mode:
            # Check effective behavior from assessment
            if assessment_auto_adjust == 0 and assessment_notify_only > 0:
                return "Managed (Notify Only)"
            return "Managed (Notify and Auto-Adjust)"
        if "notify_only" in mode_lower or "notifyonly" in mode_lower:
            return "Managed (Notify Only)"
    return "Not Managed"


@quotawarden_bp.route("/api/v1/quotawarden-internal/accounts/<account_id>", methods=["GET"])
@require_session
def quotawarden_internal_account(account_id: str):
    """Per-account quota records for the dashboard UI."""
    err = guards.require_valid_account(account_id)
    if err:
        return err
    return _account_records_response(account_id)


# Event detail drawer and quota recommendations. Only plain fields are
# passed through; links are kept only when they point at the AWS console
# over https.
_CONSOLE_URL_RE = re.compile(r"^https://([a-z0-9-]+\.)*console\.aws\.amazon\.com/[^\s\"'<>]*$")


def _safe_console_url(url) -> str:
    """``url`` when it is an https AWS console link, else "" (no link is shown)."""
    return url if isinstance(url, str) and _CONSOLE_URL_RE.fullmatch(url) else ""


def _event_str(v) -> str:
    """Stored flags such as ``jira_ticket_key=True`` are not values to show."""
    return v if isinstance(v, str) else ""


def _health_event_details(he: dict, type_code: str, desc: str) -> dict:
    entities = []
    for ent in (he.get("affected_entities") or [])[:50]:
        if not isinstance(ent, dict):
            continue
        url = _event_str(ent.get("entity_url"))
        util = ent.get("utilization_pct")
        entities.append({
            "service_code": _event_str(ent.get("service_code")),
            "quota_name": _event_str(ent.get("quota_name")),
            "utilization_pct": str(util) if util is not None else "",
            "console_url": _safe_console_url(url),
        })
    return {
        "kind": "health",
        "type_code": type_code,
        "service": _event_str(he.get("service")),
        "event_arn": _event_str(he.get("event_arn")),
        "status": _event_str(he.get("status_code")),
        "start_time": _event_str(he.get("start_time")),
        "end_time": _event_str(he.get("end_time")),
        "last_updated_time": _event_str(he.get("last_updated_time")),
        "description": (desc or "")[:4000],
        "affected": entities,
    }


def _quota_record_details(qr: dict) -> dict:
    util = qr.get("utilization_pct")
    return {
        "kind": "record",
        "quota_name": _event_str(qr.get("quota_name")),
        "service_code": _event_str(qr.get("service_code")) or _event_str(qr.get("service_name")),
        "utilization_pct": str(util) if util is not None else "",
        "path_status": _event_str(qr.get("path_status")),
        "health_event_type": _event_str(qr.get("event_type")),
        "event_arn": _event_str(qr.get("event_arn")),
        "last_event_time": _event_str(qr.get("last_event_time")),
        "notification_status": _event_str(qr.get("notification_status")),
        "sns_delivery_status": _event_str(qr.get("sns_delivery_status")),
        "notified_at": _event_str(qr.get("notified_at")),
    }



@quotawarden_bp.route("/api/v1/quotawarden-internal/recent-events", methods=["GET"])
@require_session
def quotawarden_internal_recent_events():
    """Recent quota events, newest first (older response keys; see ``GET events``).

    Query params: ``limit`` (default 20, max 100), ``next``, ``account_id``,
    ``region``.
    """
    from app.api import read_api
    limit = guards.parse_limit(20, maximum=100)
    account_id = guards.parse_account_param()
    region = guards.parse_region_param()
    try:
        page, rows = read_api.events_page(limit, guards.cursor_param(), account_id, None, region)
    except CursorError as exc:
        return read_api._cursor_error(exc)
    return jsonify({
        "events": rows,
        "pagination": {"limit": limit, "total": page.total, "next": page.next, "partial": page.partial},
    }), 200


@quotawarden_bp.route("/api/v1/quotawarden-internal/assessment/<account_id>", methods=["GET"])
@require_session
def quotawarden_internal_assessment(account_id: str):
    """Return the quota assessment for an account with pagination.

    Query params:
        page (int): Page number, 1-based (default: 1)
        limit (int): Items per page (default: 50, max: 500)
        scenario (str): Optional filter by scenario (e.g. 'unmanaged_in_use')
    """
    if not _valid_account_id(account_id):
        return jsonify({"error": {"code": 400, "message": "Invalid account_id format"}}), 400
    if not _account_in_scope(account_id):
        return jsonify({"error": {"code": 404, "message": "Account not found"}}), 404
    try:
        page = max(1, int(request.args.get("page", 1)))
        limit = min(10000, max(1, int(request.args.get("limit", 10000))))
        filter_scenario = request.args.get("scenario", "").strip()

        assessments = guards.rm().account_assessments(account_id)

        # Compute scenario counts (always from full dataset)
        managed_auto = sum(1 for a in assessments if a.get("scenario") == "managed_auto_adjust")
        managed_notify = sum(1 for a in assessments if a.get("scenario") == "managed_notify_only")
        unmanaged_in_use = sum(1 for a in assessments if a.get("scenario") == "unmanaged_in_use")
        unmanaged_unused = sum(1 for a in assessments if a.get("scenario") == "unmanaged_unused")
        # Legacy "unmanaged" scenario (from old assessments before sub-classification)
        legacy_unmanaged = sum(1 for a in assessments if a.get("scenario") == "unmanaged")
        unmanaged_total = unmanaged_in_use + unmanaged_unused + legacy_unmanaged
        # Rows with any other scenario are counted too.
        other = len(assessments) - managed_auto - managed_notify - unmanaged_total

        # Apply scenario filter if provided
        if filter_scenario:
            assessments = [a for a in assessments if a.get("scenario") == filter_scenario]

        # Paginate
        total = len(assessments)
        start = (page - 1) * limit
        end = start + limit
        page_assessments = assessments[start:end]

        return jsonify({
            "account_id": account_id,
            "total_assessed": managed_auto + managed_notify + unmanaged_total + other,
            "other": other,
            "managed_auto_adjust": managed_auto,
            "managed_notify_only": managed_notify,
            "unmanaged": unmanaged_total,
            "unmanaged_in_use": unmanaged_in_use,
            "unmanaged_unused": unmanaged_unused,
            "assessments": page_assessments,
            "pagination": {
                "page": page,
                "limit": limit,
                "total": total,
                "pages": (total + limit - 1) // limit,
            },
        }), 200
    except ReadFailed:
        raise
    except Exception:
        logger.exception("Failed to get assessment for account %s", account_id)
        return jsonify({"error": {"code": 500, "message": "Internal server error"}}), 500


def _csv_cell(value) -> str:
    """CSV cell that spreadsheet apps won't run as a formula."""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        text = "'" + text
    return text
class _FormulaSafeCsvWriter:
    """csv.writer whose every cell passes _csv_cell. The only CSV writer in the app."""
    def __init__(self, stream):
        self._writer = csv.writer(stream)
    def writerow(self, cells) -> None:
        # every cell passes _csv_cell (quote-prefixes = + - @ TAB CR)
        self._writer.writerow([_csv_cell(v) for v in cells])  # nosemgrep: python.flask.security.injection.csv-writer-injection


@quotawarden_bp.route("/api/v1/quotawarden-internal/assessment/<account_id>/export", methods=["GET"])
@require_session
def quotawarden_internal_assessment_export(account_id: str):
    """Every assessment row of an account as CSV.

    Optional ``scenario`` limits the export to one scenario, like the panel filter.
    """
    if not _valid_account_id(account_id):
        return jsonify({"error": {"code": 400, "message": "Invalid account_id format"}}), 400
    if not _account_in_scope(account_id):
        return jsonify({"error": {"code": 404, "message": "Account not found"}}), 404
    try:
        rows = guards.rm().account_assessments(account_id)
        scenario = request.args.get("scenario", "").strip()
        if scenario:
            rows = [r for r in rows if (r.get("scenario") or "unknown") == scenario]
        rows.sort(key=lambda r: (str(r.get("service_name") or r.get("service_code") or "").lower(),
                                 str(r.get("quota_name") or "").lower()))
        out = io.StringIO()
        writer = _FormulaSafeCsvWriter(out)
        writer.writerow(["Account", "Region", "Service", "Quota code", "Quota name", "Scenario",
                         "Adjustable", "Usage metric"])
        for r in rows:
            writer.writerow([
                account_id, r.get("region", ""), r.get("service_name") or r.get("service_code", ""),
                r.get("quota_code", ""), r.get("quota_name", ""), r.get("scenario") or "unknown",
                "Yes" if r.get("is_adjustable") else "No", "Yes" if r.get("has_usage_metric") else "No",
            ])
        suffix = "-" + re.sub(r"[^a-z_]", "", scenario) if scenario else ""
        resp = Response(out.getvalue(), mimetype="text/csv")
        resp.headers["Content-Disposition"] = f'attachment; filename="assessment-{account_id}{suffix}.csv"'
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except ReadFailed:
        raise
    except Exception:
        logger.exception("Failed to export assessment for account %s", account_id)
        return jsonify({"error": {"code": 500, "message": "Internal server error"}}), 500


_COVERAGE_INT_FIELDS = (
    "services_discovered", "services_succeeded", "services_unsupported",
    "services_access_denied", "services_throttled", "quotas_collected",
    "quotas_with_usage_metric", "quotas_with_data", "quotas_without_data",
    "errors", "window_hours", "bedrock_models", "failed_services_total",
)


def _coverage_row(item: dict) -> dict | None:
    """Coverage fields the collector wrote on a region row, or None if never scanned."""
    if not item.get("coverage_updated_at"):
        return None
    row = {
        "account_id": item.get("account_id", ""),
        "region": item.get("region", ""),
        "status": item.get("coverage_status", "incomplete"),
        "updated_at": item.get("coverage_updated_at", ""),
        "first_error": str(item.get("coverage_first_error", "") or "")[:300],
        "missing_key_quotas": sorted(str(x) for x in (item.get("coverage_missing_key_quotas") or [])),
        "needs_role_update": sorted(str(x) for x in (item.get("coverage_needs_role_update") or [])),
        "bedrock_unmatched_models": sorted(str(x) for x in (item.get("coverage_bedrock_unmatched_models") or [])),
        "bedrock_error": str(item.get("coverage_bedrock_error", "") or "")[:300],
        # Failed services with the reason, at most 20 per region.
        "failed_services": [str(x)[:120] for x in (item.get("coverage_failed_services") or [])][:20],
    }
    for name in _COVERAGE_INT_FIELDS:
        try:
            row[name] = int(item.get(f"coverage_{name}", 0) or 0)
        except (TypeError, ValueError):
            row[name] = 0
    return row


REPORT_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
_LEVEL_ORDER = {"critical": 0, "warning": 1, "watch": 2, "ok": 3, "unknown": 4}


@quotawarden_bp.route(
    "/api/v1/quotawarden-internal/accounts/<account_id>/report",
    methods=["GET"],
)
@require_session
def quotawarden_account_report(account_id: str):
    """A self-contained HTML report for one account, to send to the customer.

    Only this account's data. No scripts; the file carries its own CSP so it
    stays inert when opened from disk.
    """
    if not _valid_account_id(account_id):
        return jsonify({"error": {"code": 400, "message": "Invalid account_id format"}}), 400
    if not _account_in_scope(account_id):
        return jsonify({"error": {"code": 404, "message": "Account not found"}}), 404
    try:
        from datetime import datetime, timezone
        from app.config import Config as _Cfg
        from app import quota_insights as _qi

        model = guards.rm()
        thresholds = getattr(_Cfg, "QUOTA_THRESHOLDS", _qi.DEFAULT_THRESHOLDS)
        cfg = model.get_row("QuotaWardenAccountConfig", {"account_id": account_id}) or {}
        name = cfg.get("custom_name") or cfg.get("customer_name") or ""

        rows = []
        for q in model.account_usage_rows(account_id):
            if q.get("account_id", account_id) != account_id:
                continue
            if (q.get("service_code") == "servicequotas"
                    and "throttle rate" in q.get("quota_name", "").lower()):
                continue
            if float(q.get("limit", 0) or 0) <= 0:
                continue
            rows.append(_insight_row(account_id, q, thresholds))
        at_risk = [
            r for r in rows
            if r["level"] in ("warning", "critical")
            or (r["days_to_breach"] is not None and r["days_to_breach"] <= 30)
        ]
        at_risk.sort(key=lambda r: (_LEVEL_ORDER.get(r["level"], 9), -r["utilization_pct"]))
        counts = {lvl: sum(1 for r in rows if r["level"] == lvl) for lvl in _qi.LEVELS}

        region_items = model.region_config_rows(account_id)
        coverage = [c for c in (_coverage_row(i) for i in region_items) if c]
        coverage.sort(key=lambda r: (r["status"] == "complete", r["region"]))

        gap_regions = [
            {"region": str(g.get("region", "")), "cost_usd": str(g.get("cost_usd", ""))}
            for g in (cfg.get("region_gap_regions") or []) if isinstance(g, dict)
        ] if cfg.get("region_gap_status") == "gap" else []

        generated = datetime.now(timezone.utc)
        html = render_template(
            "customer_report.html",
            account_id=account_id,
            account_name=name,
            generated_at=generated.strftime("%Y-%m-%d %H:%M UTC"),
            thresholds=thresholds,
            counts=counts,
            total=len(rows),
            at_risk=at_risk[:200],
            at_risk_total=len(at_risk),
            coverage=coverage,
            gap_regions=gap_regions,
            csp=REPORT_CSP,
        )
        resp = Response(html, mimetype="text/html")
        resp.headers["Content-Security-Policy"] = REPORT_CSP
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Content-Disposition"] = (
            f'attachment; filename="quotawarden-report-{account_id}-{generated:%Y%m%d}.html"'
        )
        return resp
    except ReadFailed:
        raise
    except Exception:
        logger.exception("Failed to build report for account %s", account_id)
        return jsonify({"error": {"code": 500, "message": "Internal server error"}}), 500


def _current_user() -> str:
    """Who is making this request: the signed-in user's email or username, else a fixed label."""
    return guards.current_user()


def _queue_am_action(account_id: str, region: str, action: str, mode: str | None = None):
    """The web tier never calls Service Quotas in a customer account.

    It writes one AmRequests item (target ``{account_id}#{region}``); the
    scheduler (which holds customer access) runs it and sets the item's
    status and result. Poll ``GET bulk/<request_id>`` for the outcome.
    """
    if not _valid_account_id(account_id):
        return jsonify({"error": {"code": 400, "message": "Invalid account_id format"}}), 400
    if not _valid_region(region):
        return jsonify({"error": {"code": 400, "message": "Invalid region format"}}), 400
    # The kill switch blocks manual AM changes too.
    from app.services import am_policy
    blocked = am_policy.manual_changes_blocked()
    if blocked:
        return jsonify({"error": {"code": 409, "message": blocked}}), 409
    if not _account_explicitly_in_scope(account_id):
        return jsonify({"error": {"code": 404, "message": "Account is not in QuotaWarden's scope"}}), 404
    from app.api.actions_api import write_requests
    user = _current_user()
    request_id = write_requests([f"{account_id}#{region}"], action, mode)
    return jsonify({
        "status": "pending",
        "request_id": request_id,
        "action": action,
        "mode": mode,
        "account_id": account_id,
        "region": region,
        "requested_by": user,
    }), 202


@quotawarden_bp.route(
    "/api/v1/quotawarden-internal/accounts/<account_id>/regions/<region>/enable-am",
    methods=["POST"],
)
@require_admin
def quotawarden_internal_enable_am_region(account_id: str, region: str):
    """Queue Enable AM for one account and region (run by the scheduler).

    Optional JSON body {"mode": "notify_only" | "notify_and_adjust"};
    without it the customer's configured mode is used (NotifyOnly in observe).
    """
    body = request.get_json(silent=True) or {}
    mode = str(body.get("mode", "") or "").strip().lower().replace("-", "_")
    if mode and mode not in ("notify_only", "notify_and_adjust"):
        return jsonify({"error": {"code": 400, "message": "mode must be notify_only or notify_and_adjust"}}), 400
    return _queue_am_action(account_id, region, "enable", mode or None)


@quotawarden_bp.route(
    "/api/v1/quotawarden-internal/accounts/<account_id>/regions/<region>/disable-am",
    methods=["POST"],
)
@require_admin
def quotawarden_internal_disable_am_region(account_id: str, region: str):
    """Queue Disable AM for one account and region (run by the scheduler)."""
    return _queue_am_action(account_id, region, "disable")


# ------------------------------------------------------------------
# Per-Region Enforce Toggle
# ------------------------------------------------------------------


@quotawarden_bp.route(
    "/api/v1/quotawarden-internal/accounts/<account_id>/regions/<region>/enforce",
    methods=["POST"],
)
@require_admin
def quotawarden_internal_toggle_enforce(account_id: str, region: str):
    """Toggle the enforce flag for a specific account and region."""
    if not _valid_account_id(account_id):
        return jsonify({"error": {"code": 400, "message": "Invalid account_id format"}}), 400
    if not _valid_region(region):
        return jsonify({"error": {"code": 400, "message": "Invalid region format"}}), 400
    data = request.get_json(silent=True) or {}
    # Store a real boolean; only an explicit true lets QuotaWarden re-enable AM.
    if not isinstance(data.get("enforce"), bool):
        return jsonify({"error": {"code": 400, "message": "enforce must be true or false"}}), 400
    enforce = data["enforce"]

    err = guards.require_valid_account(account_id)
    if err:
        return err

    try:
        from datetime import datetime, timezone

        # Only these two fields are written (UpdateItem SET), so fields the
        # scheduler wrote in the meantime are kept.
        _get_db_client().merge_item(
            "QuotaWardenRegionConfig",
            {"account_id": account_id, "region": region},
            {"enforce": enforce, "last_updated": datetime.now(timezone.utc).isoformat()},
        )
        logger.info("audit: %s set enforce=%s for %s %s", guards.log_actor(), enforce, account_id, region)
        return jsonify({
            "status": "updated",
            "account_id": account_id,
            "region": region,
            "enforce": enforce,
        }), 200
    except Exception:
        logger.exception(
            "Failed to toggle enforce for account %s region %s",
            account_id,
            region,
        )
        return jsonify({
            "error": {"code": 500, "message": "Internal server error"}
        }), 500


# ------------------------------------------------------------------
# Mark a quota record resolved / reopen it
# ------------------------------------------------------------------
_RESOLVE_NOTE_MAX = 500


def _record_actor() -> str:
    return (getattr(g, "qw_user_email", "") or getattr(g, "qw_user_name", "")
            or getattr(g, "qw_user_sub", "") or "unknown")


def _load_record_for_action(account_id: str):
    """Validate the request and return (record_key, record, note) or an error response."""
    err = guards.require_valid_account(account_id)
    if err:
        return None, err
    data = request.get_json(silent=True) or {}
    quota_key = data.get("quota_key")
    if not isinstance(quota_key, str) or not quota_key.strip() or len(quota_key) > 512:
        return None, (jsonify({"error": {"code": 400, "message": "quota_key is required"}}), 400)
    note = data.get("note", "")
    if note is None:
        note = ""
    if not isinstance(note, str) or len(note) > _RESOLVE_NOTE_MAX:
        return None, (jsonify({"error": {"code": 400, "message": f"note must be text of {_RESOLVE_NOTE_MAX} characters or less"}}), 400)
    # Plain text only: drop control characters and tags.
    note = re.sub(r"<[^>]+>", "", re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", note)).strip()
    key = {"account_id": account_id, "quota_key": quota_key}
    record = _get_db_client().get_item("QuotaWardenRecords", key)
    if not record:
        return None, (jsonify({"error": {"code": 404, "message": "Record not found"}}), 404)
    return (key, record, note), None


@quotawarden_bp.route(
    "/api/v1/quotawarden-internal/accounts/<account_id>/records/resolve",
    methods=["POST"],
)
@require_admin
def quotawarden_internal_resolve_record(account_id: str):
    """Mark an Action required record as handled. Holds until AWS sends a new
    version of the event; QuotaWarden's own table only, nothing in the account."""
    try:
        loaded, err = _load_record_for_action(account_id)
        if err:
            return err
        key, record, note = loaded
        if record.get("path_status") != "unhappy_path_alert":
            return jsonify({"error": {"code": 409, "message": "Only an Action required record can be marked resolved"}}), 409
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        update = {
            "path_status": "unhappy_path_resolved",
            "resolved_by": _record_actor(),
            "resolved_at": now,
            "resolved_note": note,
            "resolved_version": record.get("notified_version") or record.get("event_arn") or now,
            "last_updated": now,
        }
        _get_db_client().merge_item("QuotaWardenRecords", key, update)
        read_cache.invalidate("QuotaWardenRecords")
        cache_generation.bump(_get_db_client())
        logger.info("Quota record %s / %s marked resolved by %s",
                    account_id, key["quota_key"], guards.log_actor())
        return jsonify({"status": "resolved", "account_id": account_id, "quota_key": key["quota_key"],
                        "resolved_by": update["resolved_by"], "resolved_at": now}), 200
    except ReadFailed:
        raise
    except Exception:
        logger.exception("Failed to resolve record for account %s", account_id)
        return jsonify({"error": {"code": 500, "message": "Internal server error"}}), 500


@quotawarden_bp.route(
    "/api/v1/quotawarden-internal/accounts/<account_id>/records/reopen",
    methods=["POST"],
)
@require_admin
def quotawarden_internal_reopen_record(account_id: str):
    """Undo a manual resolution: the record is Action required again."""
    try:
        loaded, err = _load_record_for_action(account_id)
        if err:
            return err
        key, record, _note = loaded
        if record.get("path_status") != "unhappy_path_resolved":
            return jsonify({"error": {"code": 409, "message": "Only a Resolved record can be reopened"}}), 409
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        _get_db_client().merge_item("QuotaWardenRecords", key, {
            "path_status": "unhappy_path_alert",
            "resolved_version": None,
            "reopened_by": _record_actor(),
            "reopened_at": now,
            "last_updated": now,
        })
        read_cache.invalidate("QuotaWardenRecords")
        cache_generation.bump(_get_db_client())
        logger.info("Quota record %s / %s reopened by %s", account_id, key["quota_key"], guards.log_actor())
        return jsonify({"status": "reopened", "account_id": account_id, "quota_key": key["quota_key"]}), 200
    except ReadFailed:
        raise
    except Exception:
        logger.exception("Failed to reopen record for account %s", account_id)
        return jsonify({"error": {"code": 500, "message": "Internal server error"}}), 500


# ------------------------------------------------------------------
# Rename Accounts and Tenants (Admins only)
# ------------------------------------------------------------------


@quotawarden_bp.route(
    "/api/v1/quotawarden-internal/accounts/<account_id>/rename",
    methods=["POST"],
)
@require_admin
def quotawarden_internal_rename_account(account_id: str):
    """Set a custom display name for an account."""
    err = guards.require_valid_account(account_id)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    custom_name = data.get("custom_name", "")
    if not isinstance(custom_name, str):
        return jsonify({"error": {"code": 400, "message": "custom_name must be text"}}), 400
    custom_name = custom_name.strip()

    if not custom_name:
        return jsonify({"error": {"code": 400, "message": "custom_name is required"}}), 400
    if len(custom_name) > 100:
        return jsonify({"error": {"code": 400, "message": "custom_name must be 100 characters or less"}}), 400
    # Sanitize: strip HTML tags
    import re
    custom_name = re.sub(r'<[^>]+>', '', custom_name)

    try:
        # Only custom_name is written (UpdateItem SET); the scheduler's fields are kept.
        _get_db_client().merge_item("QuotaWardenAccountConfig", {"account_id": account_id},
                                    {"custom_name": custom_name})
        read_cache.invalidate("QuotaWardenAccountConfig")
        try:
            guards.rm().invalidate("index")
        except Exception:
            logger.warning("Could not invalidate the account index", exc_info=True)
        cache_generation.bump(_get_db_client())

        return jsonify({"status": "updated", "account_id": account_id, "custom_name": custom_name}), 200
    except Exception:
        logger.exception("Failed to rename account %s", account_id)
        return jsonify({"error": {"code": 500, "message": "Internal server error"}}), 500


@quotawarden_bp.route(
    "/api/v1/quotawarden-internal/tenants/<tenant_id>/rename",
    methods=["POST"],
)
@require_admin
def quotawarden_internal_rename_tenant(tenant_id: str):
    """Set a custom display name for a tenant group.

    Stores the custom name on all accounts belonging to this tenant.
    """
    data = request.get_json(silent=True) or {}
    custom_name = data.get("custom_name", "").strip()

    if not custom_name:
        return jsonify({"error": {"code": 400, "message": "custom_name is required"}}), 400
    if len(custom_name) > 100:
        return jsonify({"error": {"code": 400, "message": "custom_name must be 100 characters or less"}}), 400
    # Sanitize: strip HTML tags
    import re
    custom_name = re.sub(r'<[^>]+>', '', custom_name)

    try:
        db = _get_db_client()
        # The account index lists each registered account's tenant; only the
        # tenant_custom_name field is written (UpdateItem SET), so fields the
        # scheduler wrote in the meantime are kept.
        updated = 0
        for entry in guards.account_index():
            if entry["tenant_id"] == tenant_id:
                db.merge_item("QuotaWardenAccountConfig", {"account_id": entry["account_id"]},
                              {"tenant_custom_name": custom_name})
                updated += 1
        if updated:
            read_cache.invalidate("QuotaWardenAccountConfig")
            guards.rm().invalidate("index")
            cache_generation.bump(db)

        return jsonify({"status": "updated", "tenant_id": tenant_id, "custom_name": custom_name, "accounts_updated": updated}), 200
    except ReadFailed:
        raise
    except Exception:
        logger.exception("Failed to rename tenant %s", tenant_id)
        return jsonify({"error": {"code": 500, "message": "Internal server error"}}), 500


# ------------------------------------------------------------------
# SNS Subscription Management (list: any user; changes: Admins only)
# ------------------------------------------------------------------

def _get_sns_client():
    """Get a boto3 SNS client."""
    import boto3
    from app.config import Config as _Config
    return boto3.client("sns", region_name=_Config.AWS_REGION)


@quotawarden_bp.route("/api/v1/quotawarden-internal/notifications/subscriptions", methods=["GET"])
@require_session
def quotawarden_list_subscriptions():
    """List all SNS subscriptions for both topics."""
    from app.config import Config as AppConfig

    health_arn = AppConfig.SNS_HEALTH_TOPIC_ARN
    alerts_arn = AppConfig.SNS_ALERTS_TOPIC_ARN

    if not health_arn and not alerts_arn:
        return jsonify({
            "configured": False,
            "health_topic": {"arn": "", "subscriptions": []},
            "alerts_topic": {"arn": "", "subscriptions": []},
        }), 200

    try:
        sns = _get_sns_client()
        result = {"configured": True}

        for topic_key, topic_arn in [("health_topic", health_arn), ("alerts_topic", alerts_arn)]:
            subs = []
            if topic_arn:
                try:
                    paginator = sns.get_paginator("list_subscriptions_by_topic")
                    for page in paginator.paginate(TopicArn=topic_arn):
                        for sub in page.get("Subscriptions", []):
                            sub_arn = sub.get("SubscriptionArn", "")
                            # Skip deleted subscriptions
                            if sub_arn in ("Deleted", ""):
                                continue
                            subs.append({
                                "subscription_arn": sub_arn,
                                "protocol": sub.get("Protocol", ""),
                                "endpoint": sub.get("Endpoint", ""),
                                "status": "confirmed" if sub_arn.startswith("arn:") else "pending",
                            })
                except Exception as exc:
                    logger.warning("Failed to list subscriptions for %s: %s", topic_key, exc)

            result[topic_key] = {"arn": topic_arn, "subscriptions": subs}

        return jsonify(result), 200
    except Exception:
        logger.exception("Failed to list SNS subscriptions")
        return jsonify({"error": {"code": 500, "message": "Internal server error"}}), 500


ALL_NOTIFICATION_PROTOCOLS = ("email", "https", "sms", "lambda", "sqs")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_HTTPS_RE = re.compile(r"^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[^\s]*)?$")
_SMS_RE = re.compile(r"^\+[1-9][0-9]{6,14}$")


def _allowed_protocols() -> frozenset[str]:
    """Email only by default; other protocols are a deploy-time choice."""
    from app.config import Config as AppConfig
    raw = getattr(AppConfig, "NOTIFICATION_PROTOCOLS", "email") or "email"
    return frozenset(p.strip().lower() for p in raw.split(",") if p.strip()) & set(ALL_NOTIFICATION_PROTOCOLS)


def _topic_arns() -> tuple[str, ...]:
    from app.config import Config as AppConfig
    return tuple(a for a in (AppConfig.SNS_HEALTH_TOPIC_ARN, AppConfig.SNS_ALERTS_TOPIC_ARN) if a)


def _endpoint_problem(protocol: str, endpoint: str, topic_arn: str) -> str | None:
    """Why *endpoint* is not acceptable for *protocol*, or None."""
    if protocol == "email":
        return None if _EMAIL_RE.match(endpoint) else "Enter a valid email address"
    if protocol == "https":
        return None if _HTTPS_RE.match(endpoint) else "Enter an https:// URL"
    if protocol == "sms":
        return None if _SMS_RE.match(endpoint) else "Enter a phone number in E.164 format (+15551234567)"
    # lambda / sqs: same partition, region and account as the topic.
    topic_parts = topic_arn.split(":")
    parts = endpoint.split(":")
    service = "lambda" if protocol == "lambda" else "sqs"
    if (len(parts) < 6 or parts[0] != "arn" or parts[2] != service
            or parts[1] != topic_parts[1] or parts[3] != topic_parts[3] or parts[4] != topic_parts[4]):
        return f"Enter a {service} ARN in this account and region"
    return None


@quotawarden_bp.route("/api/v1/quotawarden-internal/notifications/subscribe", methods=["POST"])
@require_admin
def quotawarden_add_subscription():
    """Add a new SNS subscription (restricted protocols and endpoints)."""
    from app.config import Config as AppConfig
    data = request.get_json(silent=True) or {}
    topic = data.get("topic", "")  # "health" or "alerts"
    protocol = str(data.get("protocol", "email") or "email").lower()
    endpoint = str(data.get("endpoint", "") or "").strip()
    if not endpoint:
        return jsonify({"error": {"code": 400, "message": "Endpoint is required"}}), 400
    if topic not in ("health", "alerts"):
        return jsonify({"error": {"code": 400, "message": "Topic must be 'health' or 'alerts'"}}), 400
    allowed = _allowed_protocols()
    if protocol not in allowed:
        return jsonify({"error": {"code": 400, "message": "Protocol not allowed. Allowed: " + ", ".join(sorted(allowed))}}), 400
    topic_arn = AppConfig.SNS_HEALTH_TOPIC_ARN if topic == "health" else AppConfig.SNS_ALERTS_TOPIC_ARN
    if not topic_arn:
        return jsonify({"error": {"code": 400, "message": f"SNS {topic} topic not configured"}}), 400
    problem = _endpoint_problem(protocol, endpoint, topic_arn)
    if problem:
        return jsonify({"error": {"code": 400, "message": problem}}), 400
    try:
        sns = _get_sns_client()
        response = sns.subscribe(
            TopicArn=topic_arn,
            Protocol=protocol,
            Endpoint=endpoint,
            ReturnSubscriptionArn=True,
        )
        sub_arn = response.get("SubscriptionArn", "pending confirmation")
        # The endpoint (an email address or phone number) is not logged.
        logger.info("audit: %s subscribed a %s endpoint to %s topic", guards.log_actor(), protocol, topic)
        return jsonify({
            "status": "subscribed",
            "subscription_arn": sub_arn,
            "message": f"Subscription created. {'Confirmation email sent — check inbox.' if protocol == 'email' else 'Subscription active.'}",
        }), 201
    except Exception:
        logger.exception("Failed to create SNS subscription")
        return jsonify({"error": {"code": 500, "message": "Failed to create subscription"}}), 500


@quotawarden_bp.route("/api/v1/quotawarden-internal/notifications/unsubscribe", methods=["POST"])
@require_admin
def quotawarden_remove_subscription():
    """Remove an SNS subscription — only from QuotaWarden's two notification topics."""
    data = request.get_json(silent=True) or {}
    subscription_arn = str(data.get("subscription_arn", "") or "")
    if not subscription_arn.startswith("arn:") or subscription_arn.count(":") < 6:
        return jsonify({"error": {"code": 400, "message": "Valid subscription ARN is required"}}), 400
    try:
        sns = _get_sns_client()
        try:
            attrs = sns.get_subscription_attributes(SubscriptionArn=subscription_arn).get("Attributes", {})
        except Exception:
            return jsonify({"error": {"code": 404, "message": "Subscription not found"}}), 404
        if attrs.get("TopicArn") not in _topic_arns():
            return jsonify({"error": {"code": 403, "message": "Not a QuotaWarden notification subscription"}}), 403
        sns.unsubscribe(SubscriptionArn=subscription_arn)
        logger.info("audit: %s unsubscribed %s", guards.log_actor(), subscription_arn)
        return jsonify({"status": "unsubscribed", "message": "Subscription removed"}), 200
    except Exception:
        logger.exception("Failed to remove SNS subscription")
        return jsonify({"error": {"code": 500, "message": "Failed to remove subscription"}}), 500
