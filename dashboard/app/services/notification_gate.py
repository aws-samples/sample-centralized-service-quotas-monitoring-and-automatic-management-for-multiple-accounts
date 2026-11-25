"""Decide whether a Health event should notify.

The orchestrator re-reads quota Health events on every cycle. AWS Health
opens a new event for the same quota every day while usage stays at the
threshold, and reports each one closed when its window ends (about seven
days after it opened) even though the quota is unchanged. Notifications are
therefore decided per quota, not per event:

* ``decide`` compares the event with the quota's record (one record per
  account, Region, service and quota name):
  - ``closed``: the event only changed to closed (or arrived closed while
    the quota has a record). The record is updated quietly.
  - ``linked``: the quota already has an open record (Action required) for
    the same event family, the level did not rise and utilization did not
    rise by more than the escalation delta. The event is linked to the
    record and nothing is sent.
  - ``escalate``: the open record's level rose, utilization rose by more
    than the delta, or a different event family appeared for the quota.
  - ``new``: no record, a record that was never notified, or a resolved
    record and an event it has not seen.
* ``reminder_due`` says when an open record gets one reminder per channel
  (``QUOTAWARDEN_REMINDER_DAYS``, 0 turns reminders off).
* A notification is claimed with an atomic DynamoDB conditional write, so
  two concurrent passes can't both send it. The claim keeps its own attempt
  counter: a retry takes an attempt first, and after ``MAX_DELIVERY_ATTEMPTS``
  the claim is ``failed_permanent`` even when the delivery result could not
  be stored.
* Events whose start or last update is older than
  ``QUOTAWARDEN_MAX_EVENT_AGE_DAYS`` are recorded but never notified. The end
  time doesn't count: AWS sets it when the event opens.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


def event_version(event: dict) -> str:
    """Return a stable identifier for the current state of a Health event."""
    arn = event.get("event_arn", "") or event.get("arn", "")
    status = event.get("status_code", "") or event.get("statusCode", "")
    changed = (
        event.get("last_updated_time", "")
        or event.get("start_time", "")
        or event.get("startTime", "")
    )
    if hasattr(changed, "isoformat"):
        changed = changed.isoformat()
    return f"{arn}|{status}|{changed}"


def _parse(value: object) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def event_last_change(event: dict) -> datetime | None:
    """The event's start or last update time, whichever is later.

    ``end_time`` is ignored: AWS sets it when the event opens (about seven
    days ahead), so it would keep an old event "recent".
    """
    times = [
        _parse(event.get(k))
        for k in ("last_updated_time", "start_time", "startTime")
    ]
    times = [t for t in times if t is not None]
    return max(times) if times else None


def is_too_old(event: dict, max_age_days: int, now: datetime | None = None) -> bool:
    """True when the event's start or last update is older than *max_age_days*.

    ``max_age_days <= 0`` disables the cutoff. An event with no usable time
    is treated as current (notify) rather than silently dropped.
    """
    if max_age_days <= 0:
        return False
    changed = event_last_change(event)
    if changed is None:
        return False
    now = now or datetime.now(timezone.utc)
    return now - changed > timedelta(days=max_age_days)


# A channel that failed for a version is retried on
# the next cycles until it succeeds or reaches this many attempts.
MAX_DELIVERY_ATTEMPTS = 5
# A claim that reached MAX_DELIVERY_ATTEMPTS sends attempts.
FAILED_PERMANENT = "failed_permanent"


# A claim older than this with no delivery result for a channel is
# treated as interrupted (the process stopped between claim and send).
CLAIM_TIMEOUT_SECONDS = 15 * 60


def _claim_is_stale(existing: dict, version: str, now) -> bool:
    if existing.get("notified_version") != version or not existing.get("notified_at"):
        return False
    try:
        claimed = datetime.fromisoformat(str(existing["notified_at"]))
    except ValueError:
        return False
    now = now or datetime.now(timezone.utc)
    return (now - claimed).total_seconds() >= CLAIM_TIMEOUT_SECONDS


def channels_to_retry(existing: dict | None, version: str, channels, now=None) -> set[str]:
    """Channels whose last attempt for *version* failed and may be retried.

    Also channels with no result for *version* when the claim is
    older than CLAIM_TIMEOUT_SECONDS, so a crash between claim and delivery
    doesn't suppress the notification for good.
    """
    existing = existing or {}
    if existing.get("notified_version") == version and existing.get("notify_state") == FAILED_PERMANENT:
        return set()
    stale = _claim_is_stale(existing, version, now)
    out: set[str] = set()
    for channel in channels:
        entry = existing.get(f"delivery_{channel}") or {}
        if entry.get("version") == version:
            if (entry.get("status") == "failed"
                    and int(entry.get("attempts", 0) or 0) < MAX_DELIVERY_ATTEMPTS):
                out.add(channel)
        elif stale:
            out.add(channel)
    return out


# --- notifications per quota --------------------------------------------------

NEW, ESCALATE, LINKED, CLOSED = "new", "escalate", "linked", "closed"
OPEN_STATUSES = frozenset({"unhappy_path_alert", "needs_investigation"})
RESOLVED_STATUSES = frozenset({"unhappy_path_resolved"})
DEFAULT_ESCALATION_DELTA_PCT = 2.0
DEFAULT_REMINDER_DAYS = 7
REMINDER_PREFIX = "reminder|"


def event_arn(event: dict) -> str:
    return event.get("event_arn", "") or event.get("arn", "") or ""


def event_status(event: dict) -> str:
    return str(event.get("status_code", "") or event.get("statusCode", "") or "").lower()


def event_family(type_code: str) -> str:
    """"increase_request_failed" or "threshold" (approaching / breach / other)."""
    from app.services.quota_event_text import event_kind
    return "increase_request_failed" if event_kind(type_code) == "increase_request_failed" else "threshold"


def _pct(value) -> float | None:
    try:
        return None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None


def level_of(utilization_pct, thresholds=None) -> str:
    from app.quota_insights import DEFAULT_THRESHOLDS, level_for
    return level_for(_pct(utilization_pct), thresholds or DEFAULT_THRESHOLDS)


def _known_arns(existing: dict) -> set[str]:
    arns = {str(a) for a in (existing.get("event_arns") or ())}
    if existing.get("event_arn"):
        arns.add(str(existing["event_arn"]))
    return arns


def notified_families(existing: dict) -> set[str]:
    families = {str(f) for f in (existing.get("notified_families") or ())}
    if not families and existing.get("event_type") is not None and existing.get("path_status"):
        families.add(event_family(existing.get("event_type", "")))
    return families


def decide(existing: dict | None, event: dict, *, utilization_pct=None,
           delta_pct: float = DEFAULT_ESCALATION_DELTA_PCT, thresholds=None) -> str:
    """NEW, ESCALATE, LINKED or CLOSED for an unhappy-path event (see the module doc)."""
    from app.quota_insights import LEVEL_RANK
    existing = existing or {}
    path_status = existing.get("path_status")
    if not path_status:
        return NEW
    if event_status(event) == "closed":
        return CLOSED
    if path_status in RESOLVED_STATUSES:
        return LINKED if event_arn(event) in _known_arns(existing) else NEW
    if path_status not in OPEN_STATUSES or not existing.get("last_notified_at"):
        # Not open, or open but never notified (an event older than the
        # max age, or a quota that could not be identified).
        return NEW
    type_code = event.get("type_code", "") or event.get("eventTypeCode", "")
    if event_family(type_code) not in notified_families(existing):
        return ESCALATE
    now_pct = _pct(utilization_pct)
    before_pct = _pct(existing.get("notified_utilization_pct", existing.get("utilization_pct")))
    level_now = level_of(now_pct, thresholds)
    level_before = existing.get("notified_level") or level_of(before_pct, thresholds)
    if "unknown" not in (level_now, level_before) and LEVEL_RANK.get(level_now, 0) > LEVEL_RANK.get(level_before, 0):
        return ESCALATE
    if now_pct is not None and before_pct is not None and now_pct - before_pct > float(delta_pct):
        return ESCALATE
    return LINKED


def reminder_due(existing: dict | None, reminder_days: int, now: datetime) -> bool:
    """True when an open (Action required) record is due its reminder."""
    existing = existing or {}
    if reminder_days <= 0 or existing.get("path_status") != "unhappy_path_alert":
        return False
    last = _parse(existing.get("last_notified_at"))
    return last is not None and now - last >= timedelta(days=reminder_days)
