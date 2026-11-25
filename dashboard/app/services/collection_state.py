"""Shared collection state between the web service and the scheduler service.

The scheduler/orchestrator does not run inside the web
worker. The web service and the scheduler service coordinate through two
sentinel rows in QuotaWardenAccountConfig (the "_" prefix keeps them out of
every account scan):

* ``_collect_request`` — "Collect Now" queues a request here; the scheduler
  claims it atomically and runs the cycle. A pending request older than
  ``STALE_REQUEST_SECONDS`` can be replaced (e.g. the scheduler was down).
* ``_collection_status`` — the scheduler records when each cycle started and
  completed. The dashboard freshness label and the
  scheduler's own start-up decision both read this row.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

TABLE = "QuotaWardenAccountConfig"
REQUEST_KEY = {"account_id": "_collect_request"}
STATUS_KEY = {"account_id": "_collection_status"}
STALE_REQUEST_SECONDS = 3600


def _now() -> datetime:
    return datetime.now(timezone.utc)


def request_collection(db: Any, requested_by: str = "dashboard") -> bool:
    """Queue a manual collection. Returns False if one is already pending."""
    now = _now()
    stale_before = (now - timedelta(seconds=STALE_REQUEST_SECONDS)).isoformat()
    return db.update_item_conditional(
        TABLE,
        REQUEST_KEY,
        "SET #s = :pending, requested_at = :now, requested_by = :by",
        "attribute_not_exists(#s) OR #s <> :pending OR requested_at < :stale",
        {
            ":pending": "pending",
            ":now": now.isoformat(),
            ":by": requested_by,
            ":stale": stale_before,
        },
        names={"#s": "status"},
    )


def claim_pending_request(db: Any) -> bool:
    """Atomically move a pending request to running. True if this caller won."""
    return db.update_item_conditional(
        TABLE,
        REQUEST_KEY,
        "SET #s = :running, started_at = :now",
        "#s = :pending",
        {":running": "running", ":pending": "pending", ":now": _now().isoformat()},
        names={"#s": "status"},
    )


def finish_request(db: Any, ok: bool) -> None:
    db.update_item_conditional(
        TABLE,
        REQUEST_KEY,
        "SET #s = :done, completed_at = :now, succeeded = :ok",
        "#s = :running",
        {":done": "done", ":running": "running", ":now": _now().isoformat(), ":ok": ok},
        names={"#s": "status"},
    )


def record_cycle_started(db: Any, source: str) -> str:
    started = _now().isoformat()
    db.update_item(
        TABLE,
        STATUS_KEY,
        "SET last_cycle_started_at = :t, last_cycle_source = :src",
        {":t": started, ":src": source},
    )
    return started


def record_cycle_completed(
    db: Any, source: str, summary: dict | None, dispatched: bool = False,
    status: str = "ok", issues: list[str] | None = None,
) -> None:
    """Record a finished cycle.

    ``dispatched`` says whether quota jobs actually reached SQS. On a fresh
    install the first cycle runs before the collector queue exists; the
    scheduler uses this flag on its next start-up to send the missed jobs.
    """
    summary = summary or {}
    db.update_item(
        TABLE,
        STATUS_KEY,
        "SET last_cycle_completed_at = :t, last_cycle_source = :src, "
        "last_cycle_discovery_succeeded = :ok, last_cycle_accounts_processed = :n, "
        "last_cycle_dispatched = :d, consecutive_failures = :zero, "
        "last_cycle_status = :st, last_cycle_issues = :is",
        {
            ":t": _now().isoformat(),
            ":src": source,
            ":ok": bool(summary.get("discovery_succeeded")),
            ":n": int(summary.get("accounts_processed", 0) or 0),
            ":d": bool(dispatched),
            ":zero": 0,
            # "partial" when some accounts or the
            # dispatch did not complete; the issues say what.
            ":st": status,
            ":is": [str(i)[:200] for i in (issues or [])][:20],
        },
    )


# A failed cycle is recorded separately and retried with backoff, so a
# credential or API outage does not silence monitoring for a whole collection interval.
# ``last_cycle_completed_at`` is the last SUCCESSFUL cycle.
RETRY_DELAYS_SECONDS = (900, 3600, 4 * 3600)


def record_cycle_failed(db: Any, source: str, error: str) -> int:
    """Record a failed cycle. Returns the number of consecutive failures."""
    item = db.get_item(TABLE, STATUS_KEY) or {}
    failures = int(item.get("consecutive_failures", 0) or 0) + 1
    db.update_item(
        TABLE,
        STATUS_KEY,
        "SET last_cycle_failed_at = :t, last_cycle_failed_source = :src, "
        "last_cycle_error = :e, consecutive_failures = :n",
        {":t": _now().isoformat(), ":src": source, ":e": (error or "")[:500], ":n": failures},
    )
    return failures


def retry_due(db: Any) -> bool:
    """True when the last cycle failed and its backoff delay has passed."""
    item = db.get_item(TABLE, STATUS_KEY) or {}
    failures = int(item.get("consecutive_failures", 0) or 0)
    failed_at = item.get("last_cycle_failed_at")
    if failures <= 0 or not isinstance(failed_at, str):
        return False
    try:
        when = datetime.fromisoformat(failed_at)
    except ValueError:
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    delay = RETRY_DELAYS_SECONDS[min(failures, len(RETRY_DELAYS_SECONDS)) - 1]
    return (_now() - when).total_seconds() >= delay


def mark_cycle_dispatched(db: Any) -> None:
    db.update_item(TABLE, STATUS_KEY, "SET last_cycle_dispatched = :d", {":d": True})


def dispatch_missed(db: Any) -> bool:
    """True when the last cycle discovered accounts but sent no quota jobs.

    Rows written before the flag existed (no ``last_cycle_dispatched``) are
    treated as not missed, so upgrades don't trigger an extra dispatch.
    """
    item = db.get_item(TABLE, STATUS_KEY) or {}
    return (
        item.get("last_cycle_dispatched") is False
        and item.get("last_cycle_discovery_succeeded") is True
    )


def last_cycle_completed_at(db: Any) -> str | None:
    item = db.get_item(TABLE, STATUS_KEY) or {}
    value = item.get("last_cycle_completed_at")
    return value if isinstance(value, str) and value else None


def seconds_since_last_cycle(db: Any) -> float | None:
    value = last_cycle_completed_at(db)
    if not value:
        return None
    try:
        done = datetime.fromisoformat(value)
    except ValueError:
        return None
    if done.tzinfo is None:
        done = done.replace(tzinfo=timezone.utc)
    return (_now() - done).total_seconds()


# One scheduler task owns a cycle, start-up catch-up
# or Collect Now at a time, also while an old and a new task overlap during a
# deployment. The lease is short (900 s) and renewed by a heartbeat while
# the work runs; the request thread has its own lease.
LEASE_KEY = {"account_id": "_scheduler_lease"}
REQUESTS_LEASE_KEY = {"account_id": "_requests_lease"}
LEASE_SECONDS = 900


def acquire_lease(db: Any, owner: str, seconds: int, key: dict = LEASE_KEY) -> bool:
    now = _now()
    return db.update_item_conditional(
        TABLE,
        key,
        "SET lease_owner = :o, lease_expires_at = :exp",
        "attribute_not_exists(lease_owner) OR lease_owner = :o OR lease_expires_at < :now",
        {":o": owner, ":exp": (now + timedelta(seconds=seconds)).isoformat(), ":now": now.isoformat()},
    )


def renew_lease(db: Any, owner: str, seconds: int, key: dict = LEASE_KEY) -> bool:
    """Extend a lease this owner holds. False when another owner took it."""
    return db.update_item_conditional(
        TABLE,
        key,
        "SET lease_expires_at = :exp",
        "lease_owner = :o",
        {":o": owner, ":exp": (_now() + timedelta(seconds=seconds)).isoformat()},
    )


def release_lease(db: Any, owner: str, key: dict = LEASE_KEY) -> None:
    db.update_item_conditional(
        TABLE,
        key,
        "SET lease_expires_at = :past",
        "lease_owner = :o",
        {":o": owner, ":past": "1970-01-01T00:00:00+00:00"},
    )


def record_cycle_progress(db: Any, total: int, done: int) -> None:
    """How far the running orchestrator cycle is (for the dashboard)."""
    db.update_item(
        TABLE,
        STATUS_KEY,
        "SET cycle_accounts_total = :t, cycle_accounts_done = :d, cycle_progress_updated_at = :now",
        {":t": int(total), ":d": int(done), ":now": _now().isoformat()},
    )
