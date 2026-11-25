"""Wording and context for quota Health events.

Two cases are handled here:

1. A Health event often has no utilization value. It is shown as "unknown",
   and the latest collector reading for the same quota (service + quota
   name + region) is attached so the reader still sees a number, labelled
   with where it came from and when it was measured.
2. Each event type gets its own wording. A failed AWS-initiated increase
   request is not a threshold alert: the ticket says the request failed,
   gives the request ID, and asks the reader to check the request before
   filing a new one.
"""
from __future__ import annotations

import logging
import re
from decimal import Decimal

logger = logging.getLogger(__name__)

APPROACHING = "AWS_SERVICEQUOTAS_APPROACHING_THRESHOLD"
BREACH = "AWS_SERVICEQUOTAS_THRESHOLD_BREACH"
INCREASE_FAILED = "AWS_SERVICEQUOTAS_INCREASE_REQUEST_FAILED"

_KINDS = {
    APPROACHING: "approaching_threshold",
    BREACH: "threshold_breach",
    INCREASE_FAILED: "increase_request_failed",
}

_HEADLINES = {
    "approaching_threshold": "Quota approaching its limit",
    "threshold_breach": "Quota limit reached",
    "increase_request_failed": "AWS-initiated quota increase request failed",
    "threshold_alert": "Quota threshold alert",
}

_REQUEST_ID_RE = re.compile(
    r"(?:request[\s_-]*id|requestid)\s*[:=#]?\s*['\"]?([A-Za-z0-9][A-Za-z0-9-]{5,})",
    re.IGNORECASE,
)


def event_kind(type_code: str) -> str:
    """Short name for a Health type code; "threshold_alert" if unknown."""
    return _KINDS.get(type_code or "", "threshold_alert")


def headline(type_code: str) -> str:
    return _HEADLINES[event_kind(type_code)]


def extract_request_id(*texts: str) -> str | None:
    """First quota increase request ID found in the given texts, if any."""
    for text in texts:
        if not text:
            continue
        match = _REQUEST_ID_RE.search(text)
        if match:
            return match.group(1)
    return None


def action_text(type_code: str, *, auto_adjustable: bool = False, request_id: str | None = None) -> str:
    """What the reader should do for this event type."""
    kind = event_kind(type_code)
    if kind == "increase_request_failed":
        ref = f" {request_id}" if request_id else " (ID not reported by AWS Health)"
        return (
            f"AWS tried to increase this quota on its own and the request{ref} failed. "
            "Check the request status and reason in the Service Quotas console "
            "(Quota request history) before filing a new request."
        )
    if auto_adjustable:
        return "This quota is auto-adjustable. No action is needed unless the increase does not complete."
    if kind == "threshold_breach":
        return "This quota is at its limit and is not auto-adjustable. Request an increase."
    return "This quota is not auto-adjustable. Request an increase before it reaches the limit."


# ----------------------------------------------------------------------
# Latest collector reading
# ----------------------------------------------------------------------

def _num(value) -> str:
    try:
        d = Decimal(str(value))
    except Exception:
        return str(value)
    return f"{d.normalize():f}" if d == d.to_integral() else f"{d}"


def format_collector_reading(reading: dict | None) -> str:
    """e.g. "collector: 370 of 972 (38.1%) at 2026-09-02T10:00:00Z"."""
    if not reading:
        return ""
    pct = reading.get("utilization_pct")
    pct_txt = f" ({Decimal(str(pct)).quantize(Decimal('0.1'))}%)" if pct is not None else ""
    when = reading.get("last_updated") or "unknown time"
    return f"collector: {_num(reading.get('value'))} of {_num(reading.get('limit'))}{pct_txt} at {when}"


def utilization_text(utilization_pct, reading: dict | None = None) -> str:
    """Utilization line for messages: Health's value, else "unknown" plus the reading."""
    if utilization_pct is not None:
        return f"{utilization_pct}%"
    extra = format_collector_reading(reading)
    return f"unknown (not reported by AWS Health; {extra})" if extra else "unknown (not reported by AWS Health)"


class CollectorReadings:
    """Latest measured collector rows for one account, loaded once on demand.

    Health records are keyed by quota *name* and collector rows by quota
    *code*, so the match is on service code + quota name + region. Only
    measured rows count: a row the collector could not measure has value 0
    and no utilization, which is not a reading.
    """

    def __init__(self, db_client, account_id: str) -> None:
        self._db = db_client
        self._account_id = account_id
        self._index: dict | None = None

    def _load(self) -> dict:
        index: dict = {}
        try:
            rows = list(self._db.query_service_quotas(self._account_id) or [])
        except Exception:
            logger.warning("Account %s: collector readings unavailable", self._account_id, exc_info=True)
            rows = []
        for row in rows:
            if not isinstance(row, dict) or row.get("utilization_pct") is None or row.get("level") == "unknown":
                continue
            key = (
                str(row.get("service_code", "")).lower(),
                str(row.get("quota_name", "")).strip().lower(),
                row.get("region", ""),
            )
            if key not in index or str(row.get("last_updated", "")) > str(index[key].get("last_updated", "")):
                index[key] = row
        return index

    def find(self, service_code: str, quota_name: str, region: str) -> dict | None:
        if not quota_name or quota_name == "unidentified":
            return None
        if self._index is None:
            self._index = self._load()
        row = self._index.get(((service_code or "").lower(), quota_name.strip().lower(), region or ""))
        if not row:
            return None
        return {
            "value": row.get("value"),
            "limit": row.get("limit"),
            "utilization_pct": row.get("utilization_pct"),
            "last_updated": row.get("last_updated", ""),
            "quota_code": str(row.get("quota_key", "")).split("#")[1] if "#" in str(row.get("quota_key", "")) else "",
            "source": "collector",
        }
