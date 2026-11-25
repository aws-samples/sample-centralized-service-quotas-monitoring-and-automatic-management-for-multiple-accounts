"""Quota levels, trends and recommendations.

Pure functions shared by the Lambda collector and the dashboard. The Lambda
bundles an identical copy (deploy/lambda/quota_collector/quota_insights.py);
a unit test keeps the two files the same.

Design based on field feedback on proactive quota scans: four levels
with partner-set thresholds, days to breach from run-over-run peaks, and a
recommendation for each at-risk quota.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Mapping

LEVELS = ("unknown", "ok", "watch", "warning", "critical")
LEVEL_RANK = {name: i for i, name in enumerate(LEVELS)}
ALERT_LEVELS = ("warning", "critical")

# Days of daily peaks kept on each quota record for the trend.
HISTORY_DAYS = 14


@dataclass(frozen=True)
class Thresholds:
    watch: float
    warning: float
    critical: float


DEFAULT_THRESHOLDS = Thresholds(watch=70.0, warning=80.0, critical=95.0)


def thresholds_from(env: Mapping[str, str]) -> Thresholds:
    """Read QUOTA_WARNING_PCT / QUOTA_CRITICAL_PCT / QUOTA_WATCH_PCT.

    Watch defaults to warning minus 10. Invalid or out-of-order values fall
    back to the defaults (80 / 95 / 70) rather than silently alerting wrong.
    """
    try:
        warning = float(env.get("QUOTA_WARNING_PCT") or DEFAULT_THRESHOLDS.warning)
        critical = float(env.get("QUOTA_CRITICAL_PCT") or DEFAULT_THRESHOLDS.critical)
        watch_raw = env.get("QUOTA_WATCH_PCT")
        watch = float(watch_raw) if watch_raw else warning - 10
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLDS
    if not (0 < watch < warning < critical <= 100):
        return DEFAULT_THRESHOLDS
    return Thresholds(watch=watch, warning=warning, critical=critical)


def utilization_pct(value: Any, limit: Any) -> float | None:
    """Usage as a percent of the limit, or None when it can't be computed."""
    try:
        v, lim = float(value), float(limit)
    except (TypeError, ValueError):
        return None
    if lim <= 0 or v < 0 or math.isnan(v) or math.isnan(lim):
        return None
    return round(v / lim * 100, 1)


def level_for(pct: float | None, t: Thresholds = DEFAULT_THRESHOLDS) -> str:
    if pct is None:
        return "unknown"
    if pct >= t.critical:
        return "critical"
    if pct >= t.warning:
        return "warning"
    if pct >= t.watch:
        return "watch"
    return "ok"


# --- history and trend -----------------------------------------------------------

def update_history(
    history: list[Mapping[str, Any]] | None, day: date, peak: Any, keep: int = HISTORY_DAYS
) -> list[dict]:
    """Add today's peak (replacing an earlier same-day value) and trim.

    History items are ``{"d": "YYYY-MM-DD", "v": <number>}``, oldest first.
    """
    out: dict[str, Any] = {}
    for item in history or []:
        d, v = item.get("d"), item.get("v")
        if isinstance(d, str) and v is not None:
            out[d] = v
    out[day.isoformat()] = peak
    days = sorted(out)[-keep:]
    return [{"d": d, "v": out[d]} for d in days]


def trend(history: list[Mapping[str, Any]] | None, limit: Any) -> dict[str, Any]:
    """Growth per day (least squares over the history) and days to breach.

    Returns ``{"daily_growth": float|None, "days_to_breach": float|None,
    "trend": str}`` where trend is one of ``insufficient_data``,
    ``at_limit``, ``rising``, ``flat`` or ``falling``.
    """
    points = []
    for item in history or []:
        try:
            points.append((date.fromisoformat(item["d"]).toordinal(), float(item["v"])))
        except (KeyError, TypeError, ValueError):
            continue
    try:
        lim = float(limit)
    except (TypeError, ValueError):
        lim = 0.0
    result: dict[str, Any] = {"daily_growth": None, "days_to_breach": None, "trend": "insufficient_data"}
    if not points:
        return result
    latest = points[-1][1]
    if lim > 0 and latest >= lim:
        result["trend"] = "at_limit"
    if len(points) < 2:
        return result
    n = len(points)
    mean_x = sum(p[0] for p in points) / n
    mean_y = sum(p[1] for p in points) / n
    var_x = sum((p[0] - mean_x) ** 2 for p in points)
    if var_x == 0:
        return result
    slope = sum((p[0] - mean_x) * (p[1] - mean_y) for p in points) / var_x
    result["daily_growth"] = round(slope, 4)
    if result["trend"] == "at_limit":
        return result
    # Treat growth below 0.1% of the limit per day as flat (noise).
    tolerance = max(lim * 0.001, 1e-9)
    if slope > tolerance:
        result["trend"] = "rising"
        if lim > 0:
            result["days_to_breach"] = round((lim - latest) / slope, 1)
    elif slope < -tolerance:
        result["trend"] = "falling"
    else:
        result["trend"] = "flat"
    return result


# --- recommendations ----------------------------------------------------------------

def console_url(service_code: str, quota_code: str, region: str) -> str:
    return (
        f"https://{region}.console.aws.amazon.com/servicequotas/home/services/"
        f"{service_code}/quotas/{quota_code}?region={region}"
    )


def recommendation(
    *,
    level: str,
    service_code: str,
    quota_code: str,
    region: str,
    limit: Any,
    peak: Any,
    adjustable: bool,
    days_to_breach: float | None = None,
) -> dict[str, Any] | None:
    """What to do about a quota at warning/critical (or breaching within 30 days).

    The suggested limit is 1.5x today's limit, raised to 1.25x the peak if
    that is higher, rounded up. Whether AWS approves an increase
    without review isn't knowable from the API, so we don't claim it.
    """
    soon = days_to_breach is not None and days_to_breach <= 30
    if level not in ALERT_LEVELS and not soon:
        return None
    try:
        lim, pk = float(limit), float(peak)
    except (TypeError, ValueError):
        return None
    if not adjustable:
        return {
            "action": "not_adjustable",
            "text": "This quota can't be increased. Reduce usage or spread the workload "
                    "across Regions or accounts.",
            "console_url": console_url(service_code, quota_code, region),
        }
    suggested = math.ceil(max(lim * 1.5, pk * 1.25))
    return {
        "action": "request_increase",
        "suggested_limit": suggested,
        "text": f"Request an increase to {suggested} in Service Quotas.",
        "console_url": console_url(service_code, quota_code, region),
    }


def to_decimal(value: float | None) -> Decimal | None:
    """DynamoDB-safe number."""
    return None if value is None else Decimal(str(value))


# --- AM-coverage assessment -----------------------------------------------------------

ASSESSMENT_SCENARIOS = (
    "managed_auto_adjust", "managed_notify_only",
    "unmanaged_in_use", "unmanaged_unused", "unmanaged_usage_unknown",
)


def am_scenario(has_usage_metric: bool, is_adjustable: bool, am_status: str, am_mode: str) -> str:
    """``managed_auto_adjust``, ``managed_notify_only`` or ``unmanaged``.

    Managed needs a usage metric and AM enabled; auto-adjust needs the
    NotifyAndAdjust mode and an adjustable quota.
    """
    if not has_usage_metric:
        return "unmanaged"
    if (am_status or "").lower() not in ("enabled", "already_enabled"):
        return "unmanaged"
    mode = (am_mode or "").lower()
    adjusts = "notifyandadjust" in mode or "notify_and_auto_adjust" in mode or "auto_adjust" in mode
    if adjusts and is_adjustable:
        return "managed_auto_adjust"
    return "managed_notify_only"


def classify_quota(
    has_usage_metric: bool,
    is_adjustable: bool,
    am_status: str,
    am_mode: str,
    service_code: str,
    services_with_usage: set[str] | frozenset[str] | None,
) -> str:
    """Assessment scenario of one quota (one of ASSESSMENT_SCENARIOS).

    Unmanaged quotas are split by whether the service has CloudWatch
    AWS/Usage metrics (lower-cased service codes); ``services_with_usage``
    None means the list could not be read (``unmanaged_usage_unknown``).
    """
    scenario = am_scenario(has_usage_metric, is_adjustable, am_status, am_mode)
    if scenario != "unmanaged":
        return scenario
    if services_with_usage is None:
        return "unmanaged_usage_unknown"
    if (service_code or "").lower() in services_with_usage:
        return "unmanaged_in_use"
    return "unmanaged_unused"
