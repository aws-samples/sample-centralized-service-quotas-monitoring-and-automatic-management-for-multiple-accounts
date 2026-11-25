"""Paged read API for the dashboard (``/api/v1/quotawarden-internal/``).

Every route needs a session, validates its inputs (400), checks that an
``account_id`` is registered (404), pages on the server (``limit`` at most
200, opaque signed ``next`` cursor) and answers a failed DynamoDB read with
503 (``ReadFailed``), never with an empty list. Nothing here calls ``Scan``.
"""

from __future__ import annotations

import io
import logging
import re
import time

from flask import Blueprint, Response, g, jsonify, request, stream_with_context

from app.api import guards
from app.api.guards import require_session
from app.read_model import (
    LEVELS, PATH_STATUSES, CursorError, ReadFailed, filter_accounts,
    public_account, sort_accounts,
)

logger = logging.getLogger(__name__)

read_api_bp = Blueprint("read_api", __name__)

BASE = "/api/v1/quotawarden-internal"
ACCOUNT_STATUSES = ("active", "paused")
ACCOUNT_LEVELS = LEVELS + ("no_data",)
ACCOUNT_SORTS = ("attention", "id", "name")
COVERAGE_STATUSES = ("all", "incomplete", "failed")
EXPORT_TYPES = ("quotas", "accounts", "records", "events")
EXPORT_CHUNK_ROWS = 500

_RECORD_LABELS = {
    "happy_path_in_progress": "Auto-Adjusting",
    "happy_path_resolved": "Auto-Adjusted",
    "unhappy_path_alert": "Action Required",
    "unhappy_path_resolved": "Resolved",
    "healthy": "Healthy",
}


def _thresholds():
    from app import quota_insights as qi
    from app.config import Config
    return getattr(Config, "QUOTA_THRESHOLDS", qi.DEFAULT_THRESHOLDS)


def _cursor_error(exc: CursorError):
    return jsonify({"error": {"code": 400, "message": f"Invalid next cursor: {exc}"}}), 400


def _names(index: list[dict]) -> dict[str, str]:
    return {e["account_id"]: e["name"] for e in index}


def page_json(page, items, **extra) -> dict:
    out = {"items": items, "next": page.next, "total": page.total, "partial": page.partial}
    out.update(extra)
    return out


# ---------------------------------------------------------------------------
# Row shaping (shared with the thin wrappers in quotawarden.py)
# ---------------------------------------------------------------------------

def quota_row(item: dict, names: dict[str, str]) -> dict:
    from app.api.quotawarden import _insight_row
    aid = str(item.get("account_id", ""))
    row = _insight_row(aid, item, _thresholds())
    row["account_name"] = names.get(aid, aid)
    return row


def record_row(item: dict, names: dict[str, str]) -> dict:
    from app.api.quotawarden import get_display_label
    out = {k: v for k, v in item.items() if not k.startswith("_")}
    aid = str(out.get("account_id", ""))
    out.setdefault("customer_name", names.get(aid, aid))
    label, color = get_display_label(out.get("path_status", ""))
    out["display_label"] = label
    out["display_color"] = color
    return out


def event_row(item: dict, names: dict[str, str]) -> dict:
    """Same shape as the dashboard's recent-events feed."""
    from app.api.quotawarden import _health_event_details, _quota_record_details
    aid = str(item.get("account_id", ""))
    if item.get("_kind") == "health":
        type_code = item.get("type_code", "") or item.get("eventTypeCode", "")
        desc = item.get("description", "") or type_code
        type_label = (type_code.replace("AWS_SERVICEQUOTAS_", "").replace("QUOTAWARDEN_REMEDIATION_", "")
                      .replace("_", " ").title())
        if type_code.startswith("QUOTAWARDEN_REMEDIATION_"):
            type_label = "🔧 " + type_label
        service = item.get("service", "")
        region = item.get("region", "")
        if type_code.startswith("QUOTAWARDEN_REMEDIATION_") and desc:
            match = re.search(r"disabled in ([\w-]+)", desc)
            if match:
                region = match.group(1)
        summary = f"{service} — {desc[:80]}" if desc else type_label
        if region:
            summary += f" ({region})"
        return {
            "timestamp": item.get("start_time") or item.get("last_updated", ""),
            "account_id": aid,
            "event_type": type_label,
            "description": summary,
            "region": region,
            "status": item.get("status_code", ""),
            "source": "HealthEvents",
            "details": _health_event_details(item, type_code, desc),
            "customer_name": names.get(aid, aid),
        }
    path_status = item.get("path_status", "")
    parts = [p for p in (item.get("service_name", ""), item.get("quota_name", "")) if p]
    description = " — ".join(parts) if parts else "Quota event"
    region = item.get("region", "")
    if region:
        description += f" ({region})"
    return {
        "timestamp": item.get("last_event_time") or item.get("last_updated", ""),
        "account_id": aid,
        "event_type": _RECORD_LABELS.get(path_status, path_status.replace("_", " ").title()),
        "description": description,
        "region": region,
        "status": path_status,
        "source": "QuotaWardenRecords",
        "details": _quota_record_details(item),
        "customer_name": names.get(aid, aid),
    }


# ---------------------------------------------------------------------------
# me
# ---------------------------------------------------------------------------

@read_api_bp.route(f"{BASE}/me", methods=["GET"])
@require_session
def me():
    """The signed-in user and role, so the dashboard can disable admin-only controls."""
    return jsonify({"user": guards.current_user(), "groups": list(guards.groups()),
                    "is_admin": guards.is_admin()})


# ---------------------------------------------------------------------------
# accounts
# ---------------------------------------------------------------------------

@read_api_bp.route(f"{BASE}/accounts", methods=["GET"])
@require_session
def list_accounts():
    q = guards.parse_query()
    status = guards.parse_enum("status", ACCOUNT_STATUSES)
    level = guards.parse_enum("level", ACCOUNT_LEVELS)
    sort = guards.parse_enum("sort", ACCOUNT_SORTS, "attention")
    limit = guards.parse_limit(50)
    index = guards.account_index()
    try:
        page = guards.rm().list_accounts(index, q=q, status=status, level=level, sort=sort,
                                         limit=limit, cursor=guards.cursor_param())
    except CursorError as exc:
        return _cursor_error(exc)
    return jsonify(page_json(page, [public_account(e) for e in page.items])), 200


# ---------------------------------------------------------------------------
# quotas
# ---------------------------------------------------------------------------

def _quota_filters():
    return {
        "levels": guards.parse_enum_list("level", LEVELS) or list(LEVELS),
        "account_id": guards.parse_account_param(),
        "region": guards.parse_region_param(),
        "service": guards.parse_service_param(),
        "q": guards.parse_query(),
    }


def quotas_page(limit: int, cursor: str | None, f: dict):
    """One page of quota rows plus the total (None when it is not cheap)."""
    model = guards.rm()
    index = guards.account_index()
    names = _names(index)
    scope = guards.registered_account_ids()
    page = model.quotas(scope, levels=f["levels"], account_id=f["account_id"], region=f["region"],
                        service=f["service"], q=f["q"], names=names, limit=limit, cursor=cursor)
    if not (f["region"] or f["service"] or f["q"]):
        page.total = model.quota_total(index, f["levels"], f["account_id"])
    return page, [quota_row(i, names) for i in page.items]


@read_api_bp.route(f"{BASE}/quotas", methods=["GET"])
@require_session
def list_quotas():
    f = _quota_filters()
    limit = guards.parse_limit(100)
    try:
        page, rows = quotas_page(limit, guards.cursor_param(), f)
    except CursorError as exc:
        return _cursor_error(exc)
    return jsonify(page_json(page, rows)), 200


# ---------------------------------------------------------------------------
# summary
# ---------------------------------------------------------------------------

_STATUS_FIELDS = ("last_cycle_started_at", "last_cycle_completed_at", "last_cycle_status", "last_cycle_issues")
_REQUEST_FIELDS = ("status", "requested_at", "requested_by", "started_at", "completed_at", "succeeded")


def collection_rows(model) -> tuple[dict, dict]:
    rows = model.config_rows(["_collection_status", "_collect_request"], _STATUS_FIELDS + _REQUEST_FIELDS)
    return rows.get("_collection_status", {}), rows.get("_collect_request", {})


def freshness_for(index: list[dict], status_row: dict) -> tuple[str | None, dict]:
    from app.api.quotawarden import _compute_freshness
    last = status_row.get("last_cycle_completed_at")
    last = last if isinstance(last, str) and last else None
    if not last:
        for e in index:
            lu = e["config"].get("last_updated") or e["last_collected_at"]
            if lu and (last is None or str(lu) > last):
                last = str(lu)
    freshness = _compute_freshness(last)
    freshness["cycle_status"] = status_row.get("last_cycle_status", "") or ""
    freshness["cycle_issues"] = [str(i) for i in (status_row.get("last_cycle_issues") or [])][:10]
    return last, freshness


@read_api_bp.route(f"{BASE}/summary", methods=["GET"])
@require_session
def summary():
    from app.services import am_policy
    model = guards.rm()
    index = guards.account_index()
    names = _names(index)
    scope = guards.registered_account_ids()
    portfolio = model.portfolio_summary(index)
    status_row, request_row = collection_rows(model)
    last_collection, freshness = freshness_for(index, status_row)
    attention = [e for e in sort_accounts(index, "attention") if e["health"] != "ok"]
    thresholds = _thresholds()
    return jsonify({
        "portfolio": portfolio,
        "top_quotas": [quota_row(i, names) for i in model.top_quotas(scope, 10)],
        "needs_attention": [public_account(e) for e in attention[:20]],
        "needs_attention_total": len(attention),
        "regions": list(model.region_allowlist),
        "last_collection": last_collection,
        "freshness": freshness,
        "collect_status": {
            "status": request_row.get("status", "") or "",
            "requested_at": request_row.get("requested_at", "") or "",
            "started_at": request_row.get("started_at", "") or "",
            "completed_at": request_row.get("completed_at", "") or "",
            "last_cycle_started_at": status_row.get("last_cycle_started_at", "") or "",
            "last_cycle_completed_at": status_row.get("last_cycle_completed_at", "") or "",
        },
        "mode": am_policy.deployment_mode(),
        "thresholds": {"watch": thresholds.watch, "warning": thresholds.warning,
                       "critical": thresholds.critical},
    }), 200


# ---------------------------------------------------------------------------
# records, events
# ---------------------------------------------------------------------------

@read_api_bp.route(f"{BASE}/records", methods=["GET"])
@require_session
def list_records():
    path_status = guards.parse_enum("path_status", PATH_STATUSES)
    account_id = guards.parse_account_param()
    limit = guards.parse_limit(100)
    names = _names(guards.account_index())
    try:
        page = guards.rm().records(guards.registered_account_ids(), path_status=path_status,
                                   account_id=account_id, limit=limit, cursor=guards.cursor_param())
    except CursorError as exc:
        return _cursor_error(exc)
    return jsonify(page_json(page, [record_row(i, names) for i in page.items])), 200


def events_page(limit: int, cursor: str | None, account_id: str | None, since: str | None,
                region: str | None):
    names = _names(guards.account_index())
    page = guards.rm().events(guards.registered_account_ids(), account_id=account_id, since=since,
                              region=region, limit=limit, cursor=cursor)
    return page, [event_row(i, names) for i in page.items]


@read_api_bp.route(f"{BASE}/events", methods=["GET"])
@require_session
def list_events():
    account_id = guards.parse_account_param()
    since = guards.parse_since()
    region = guards.parse_region_param()
    limit = guards.parse_limit(100)
    try:
        page, rows = events_page(limit, guards.cursor_param(), account_id, since, region)
    except CursorError as exc:
        return _cursor_error(exc)
    return jsonify(page_json(page, rows)), 200


# ---------------------------------------------------------------------------
# coverage
# ---------------------------------------------------------------------------

def _region_gap(cfg: dict) -> dict | None:
    status = cfg.get("region_gap_status", "")
    if not status:
        return None
    return {
        "status": status,
        "reason": str(cfg.get("region_gap_reason", "") or ""),
        "checked_at": cfg.get("region_gap_checked_at", "") or "",
        "regions": [
            {"region": str(g.get("region", "")), "cost_usd": str(g.get("cost_usd", ""))}
            for g in (cfg.get("region_gap_regions") or []) if isinstance(g, dict)
        ],
    }


@read_api_bp.route(f"{BASE}/coverage", methods=["GET"])
@require_session
def coverage():
    from app.api.quotawarden import _coverage_row
    status = guards.parse_enum("status", COVERAGE_STATUSES, "all")
    account_id = guards.parse_account_param()
    limit = guards.parse_limit(50)
    model = guards.rm()
    index = guards.account_index()
    try:
        page = model.coverage(index, status=status, account_id=account_id, limit=limit,
                              cursor=guards.cursor_param())
    except CursorError as exc:
        return _cursor_error(exc)
    region_rows = page.extra.get("regions", {})
    accounts = []
    for e in page.items:
        rows, not_scanned = [], []
        for item in region_rows.get(e["account_id"], []):
            row = _coverage_row(item)
            if row is None:
                if item.get("am_status") != "not_opted_in":
                    not_scanned.append(item.get("region", ""))
                continue
            if status == "incomplete" and row["status"] == "complete":
                continue
            if status == "failed" and row["status"] != "failed":
                continue
            rows.append(row)
        rows.sort(key=lambda r: (r["status"] == "complete", r["region"]))
        perms = sorted({p for r in rows for p in r["needs_role_update"]}
                       | ({"ce:GetCostAndUsage"} if e["config"].get("region_gap_status") == "needs_role_update"
                          else set()))
        accounts.append({
            "account_id": e["account_id"],
            "name": e["name"],
            "problems": e["problems"],
            "regions_complete": e["regions_complete"],
            "regions_total": e["regions_total"],
            "regions": rows,
            "not_scanned": sorted(not_scanned),
            "region_gap": _region_gap(e["config"]),
            "role_updates": perms,
        })
    portfolio_cov = model.portfolio_row().get("coverage")
    portfolio_cov = portfolio_cov if isinstance(portfolio_cov, dict) else {}
    complete = sum(e["regions_complete"] for e in index)
    total = sum(e["regions_total"] for e in index)
    header = {
        "accounts": len(index),
        "accounts_with_problems": sum(1 for e in index if e["problems"] > 0),
        "regions_complete": complete,
        "regions_incomplete": max(total - complete, 0),
        "regions_failed": int(portfolio_cov["failed"]) if "failed" in portfolio_cov else None,
        "never_scanned": sum(1 for e in index if not e["has_summary"] or e["regions_total"] == 0),
        "accounts_with_region_gap": sum(1 for e in index if e["config"].get("region_gap_status") == "gap"),
        "accounts_need_role_update": sum(
            1 for e in index if e["config"].get("region_gap_status") == "needs_role_update"),
    }
    return jsonify({"summary": header, "accounts": accounts, "next": page.next, "total": page.total}), 200


# ---------------------------------------------------------------------------
# accounts/<id>/regions
# ---------------------------------------------------------------------------

@read_api_bp.route(f"{BASE}/accounts/<account_id>/regions", methods=["GET"])
@require_session
def account_regions(account_id: str):
    err = guards.require_valid_account(account_id)
    if err:
        return err
    return jsonify({"account_id": account_id, "regions": guards.rm().account_regions(account_id)}), 200


# ---------------------------------------------------------------------------
# export (streamed CSV)
# ---------------------------------------------------------------------------

QUOTA_EXPORT_HEADERS = ["account_id", "account_name", "region", "service_code", "service_name",
                        "quota_code", "quota_name", "value", "limit", "utilization_pct", "level",
                        "days_to_breach", "last_updated"]
ACCOUNT_EXPORT_HEADERS = ["account_id", "customer_name", "support_level", "am_status", "am_mode",
                          "management_type", "drift_status", "config_compliance", "compliance_annotation",
                          "assessed_total", "managed_auto_adjust", "managed_notify_only", "unmanaged",
                          "unmanaged_in_use", "unmanaged_unused", "last_checked", "last_updated"]


def _account_export_row(e: dict) -> list:
    from app.api.quotawarden import _derive_management_type
    cfg = e["config"]
    am_status = cfg.get("auto_management_status", "")
    am_mode = cfg.get("auto_management_mode", "")

    def _n(name):
        try:
            return int(cfg.get(name, 0) or 0)
        except (TypeError, ValueError):
            return 0
    return [
        e["account_id"], e["customer_name"], cfg.get("support_level", ""), am_status, am_mode,
        _derive_management_type(am_status, am_mode, assessment_auto_adjust=_n("assessment_managed_auto_adjust"),
                                assessment_notify_only=_n("assessment_managed_notify_only")),
        cfg.get("drift_status", ""),
        cfg.get("aggregate_compliance_status", "") or cfg.get("config_rule_compliance", ""),
        cfg.get("compliance_annotation", ""), cfg.get("assessment_total", ""),
        cfg.get("assessment_managed_auto_adjust", ""), cfg.get("assessment_managed_notify_only", ""),
        cfg.get("assessment_unmanaged", ""), cfg.get("assessment_unmanaged_in_use", ""),
        cfg.get("assessment_unmanaged_unused", ""), cfg.get("last_checked", ""), cfg.get("last_updated", ""),
    ]


def _export_user() -> str:
    """Who runs the export: the session user, or ``api-key`` for the shared API key."""
    return (getattr(g, "qw_user_sub", "") or getattr(g, "qw_user_name", "") or "api-key")


def _export_rejected(reason: str, route: str, limiter):
    from app.services.export_limiter import RETRY_AFTER_SECONDS
    logger.warning("QW_EXPORT_REJECTED route=%s reason=%s max_total=%d per_user=%d",
                   route, reason, limiter.max_total, limiter.per_user)
    message = ("You already have an export running; wait for it to finish" if reason == "user"
               else "Too many exports are running; retry shortly")
    resp = jsonify({"error": {"code": 429, "message": message, "reason": f"export_{reason}"}})
    resp.status_code = 429
    resp.headers["Retry-After"] = str(RETRY_AFTER_SECONDS)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def csv_stream(headers: list[str], rows, route: str, deadline=None, limiter=None):
    """Response streaming *rows* (lists) as CSV in chunks; formula-safe cells.

    With a *limiter* (``ReadModel.export_limiter()``) the export first takes
    a per-user and a global slot; when either is full the answer is 429
    with ``Retry-After`` and nothing is read. The slots are given back when
    the response closes (complete, truncated, failed or aborted).

    The first row is read before the response starts, so a read failure up
    front is a 503. The last line tells a client whether it has the whole file:

    - ``#rows,<N>``: complete, N data rows above it;
    - ``#truncated,<N>,<reason>``: cut short after N data rows; reason is
      ``time_limit`` (the export budget ran out), ``read_failed`` (a
      DynamoDB read failed) or ``error``. The cut is also logged
      (``QW_EXPORT_TRUNCATED``).

    A file that ends with neither line was cut in transit (for example a
    closed connection) and is incomplete.
    """
    from app.api.quotawarden import _FormulaSafeCsvWriter
    lease = None
    if limiter is not None:
        lease, reason = limiter.acquire(_export_user())
        if lease is None:
            return _export_rejected(reason, route, limiter)
    try:
        it = iter(rows)
        try:
            first = next(it)
        except StopIteration:
            first = None
    except BaseException:
        if lease is not None:
            lease.release()
        raise
    def body():
        started = time.monotonic()
        buf = io.StringIO()
        writer = _FormulaSafeCsvWriter(buf)
        writer.writerow(headers)
        written = 0
        reason = None
        try:
            row = first
            while row is not None:
                writer.writerow(row)
                written += 1
                if written % EXPORT_CHUNK_ROWS == 0:
                    yield buf.getvalue()
                    buf.seek(0)
                    buf.truncate(0)
                if deadline is not None and deadline.expired():
                    reason = "time_limit"
                    break
                row = next(it, None)
        except GeneratorExit:
            # The server closed the stream (client gone, if the adapter reports it).
            logger.info("QW_EXPORT_ABORTED route=%s rows=%d seconds=%.1f",
                        route, written, time.monotonic() - started)
            raise
        except ReadFailed as exc:
            logger.warning("QW_READ_FAILED route=%s source=%s reason=%s", route, exc.source, exc.reason)
            reason = "read_failed"
        except Exception:  # any other failure still ends the file with the marker
            logger.exception("QW_EXPORT_FAILED route=%s rows=%d", route, written)
            reason = "error"
        if reason is None and deadline is not None and deadline.hit:
            reason = "time_limit"
        seconds = time.monotonic() - started
        if reason:
            logger.warning("QW_EXPORT_TRUNCATED route=%s rows=%d reason=%s seconds=%.1f",
                           route, written, reason, seconds)
            writer.writerow(["#truncated", written, reason])
        else:
            logger.info("QW_EXPORT_COMPLETE route=%s rows=%d seconds=%.1f", route, written, seconds)
            writer.writerow(["#rows", written])
        yield buf.getvalue()
    def generate():
        # The slots are given back when the stream ends, and (call_on_close
        # below) when the server closes a response that never started.
        try:
            yield from body()
        finally:
            if lease is not None:
                lease.release()
    resp = Response(stream_with_context(generate()), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=quotawarden_export.csv",
                             "Cache-Control": "no-store"})
    if lease is not None:
        resp.call_on_close(lease.release)
    return resp
def record_export_rows(model, scope, deadline, names, path_status=None, account_id=None):
    from app.api.quotawarden import _CSV_HEADERS
    for item in model.iter_records(scope, deadline, path_status=path_status, account_id=account_id):
        row = record_row(item, names)
        yield [row.get(h, "") if row.get(h) is not None else "" for h in _CSV_HEADERS]


@read_api_bp.route(f"{BASE}/export", methods=["GET"])
@require_session
def export():
    from app.api.quotawarden import _CSV_HEADERS
    export_type = guards.parse_enum("type", EXPORT_TYPES, "accounts")
    model = guards.rm()
    deadline = model.export_deadline()
    index = guards.account_index()
    names = _names(index)
    scope = guards.registered_account_ids()
    route = request.path
    if export_type == "quotas":
        f = _quota_filters()

        def rows():
            for item in model.iter_quotas(scope, deadline, levels=f["levels"], account_id=f["account_id"],
                                          region=f["region"], service=f["service"], q=f["q"], names=names):
                r = quota_row(item, names)
                yield [r["account_id"], r["account_name"], r["region"], r["service_code"], r["service_name"],
                       r["quota_code"], r["quota_name"], r["value"], r["limit"], r["utilization_pct"],
                       r["level"], "" if r["days_to_breach"] is None else r["days_to_breach"],
                       r["last_updated"]]
        return csv_stream(QUOTA_EXPORT_HEADERS, rows(), route, deadline, model.export_limiter())
    if export_type in ("records", "events"):
        path_status = guards.parse_enum("path_status", PATH_STATUSES)
        account_id = guards.parse_account_param()
        return csv_stream(_CSV_HEADERS, record_export_rows(model, scope, deadline, names, path_status, account_id),
                          route, deadline, model.export_limiter())
    account_id = guards.parse_account_param()
    q = guards.parse_query()
    status = guards.parse_enum("status", ACCOUNT_STATUSES)
    level = guards.parse_enum("level", ACCOUNT_LEVELS)
    selected = sorted((e for e in filter_accounts(index, q=q, status=status, level=level)
                       if not account_id or e["account_id"] == account_id), key=lambda e: e["account_id"])
    return csv_stream(ACCOUNT_EXPORT_HEADERS, (_account_export_row(e) for e in selected), route, deadline,
                      model.export_limiter())
