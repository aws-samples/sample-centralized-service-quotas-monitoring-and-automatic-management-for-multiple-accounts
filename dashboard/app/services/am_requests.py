"""Manual Enable/Disable AM requests, queued by the web tier.

The web tier has no customer credentials. When a partner engineer clicks
Enable AM or Disable AM, the web tier records the request on the region's
``QuotaWardenRegionConfig`` row and adds its key to one sentinel row in
``QuotaWardenAccountConfig`` (``_am_pending``, a string set). The scheduler,
which holds the customer access, picks requests up on its poll loop, claims
each one atomically, runs it and records the result on the region row.

Region row fields:
    pending_action        "enable" | "disable"
    pending_status        "pending" | "running" | "done" | "failed"
    pending_requested_by  who asked (user email or "dashboard")
    pending_requested_at  ISO timestamp
    pending_result        human-readable outcome (set when done/failed)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

REGION_TABLE = "QuotaWardenRegionConfig"
INDEX_TABLE = "QuotaWardenAccountConfig"
INDEX_KEY = {"account_id": "_am_pending"}
# Enable can name the mode; plain "enable" uses the customer's mode.
VALID_ACTIONS = ("enable", "enable_notify_only", "enable_notify_and_adjust", "disable")
# A request still "running" after this long is treated as abandoned and can be retried.
STALE_RUNNING_SECONDS = 900


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _member(account_id: str, region: str) -> str:
    return f"{account_id}#{region}"


def request_action(db: Any, account_id: str, region: str, action: str, requested_by: str) -> bool:
    """Queue *action*. Returns False if a request for this region is already pending or running."""
    if action not in VALID_ACTIONS:
        raise ValueError(f"unknown AM action {action!r}")
    now = _now()
    stale = (now - timedelta(seconds=STALE_RUNNING_SECONDS)).isoformat()
    queued = db.update_item_conditional(
        REGION_TABLE,
        {"account_id": account_id, "region": region},
        "SET pending_action = :a, pending_status = :p, pending_requested_by = :by, "
        "pending_requested_at = :now REMOVE pending_result",
        "attribute_not_exists(pending_status) OR NOT pending_status IN (:p, :r) "
        "OR pending_requested_at < :stale",
        {":a": action, ":p": "pending", ":r": "running", ":by": requested_by or "dashboard",
         ":now": now.isoformat(), ":stale": stale},
    )
    if queued:
        db.update_item(INDEX_TABLE, INDEX_KEY, "ADD pending_members :k", {":k": {_member(account_id, region)}})
    return queued


def pending_keys(db: Any) -> list[tuple[str, str]]:
    item = db.get_item(INDEX_TABLE, INDEX_KEY) or {}
    out = []
    for member in sorted(item.get("pending_members") or ()):
        account_id, _, region = str(member).partition("#")
        if account_id and region:
            out.append((account_id, region))
    return out


def claim(db: Any, account_id: str, region: str) -> dict | None:
    """Move a pending request to running. Returns the region row if this caller won."""
    won = db.update_item_conditional(
        REGION_TABLE,
        {"account_id": account_id, "region": region},
        "SET pending_status = :r, pending_started_at = :now",
        "pending_status = :p",
        {":r": "running", ":p": "pending", ":now": _now().isoformat()},
    )
    if not won:
        return None
    return db.get_item(REGION_TABLE, {"account_id": account_id, "region": region})


def finish(db: Any, account_id: str, region: str, ok: bool, result: str) -> None:
    db.update_item(
        REGION_TABLE,
        {"account_id": account_id, "region": region},
        "SET pending_status = :s, pending_result = :res, pending_completed_at = :now",
        {":s": "done" if ok else "failed", ":res": result[:500], ":now": _now().isoformat()},
    )
    drop(db, account_id, region)


def drop(db: Any, account_id: str, region: str) -> None:
    """Remove a key from the pending index (it no longer needs work)."""
    db.update_item(INDEX_TABLE, INDEX_KEY, "DELETE pending_members :k", {":k": {_member(account_id, region)}})
