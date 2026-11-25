"""Consumer for the ``AmRequests`` table (web tier writes, scheduler runs).

One item per (request, target): pk ``request_id``, sk ``target`` =
``{account_id}#{region}`` (``{account_id}#*`` for account-wide actions).
The web tier puts items with ``status = pending``; the scheduler's request
thread queries the ``ByStatus`` index (oldest first), claims each item
``pending -> running`` with a conditional write, runs it and records
``done`` | ``failed`` | ``skipped`` with a short ``result`` and
``completed_at``. A ``running`` item whose ``started_at`` is older than
``ABANDONED_SECONDS`` (the task died) is marked ``failed`` "abandoned".

Actions:
    enable       ``mode`` optional (notify_only | notify_and_adjust)
    set_mode     ``mode`` required
    disable
    enforce      ``mode`` "on" | "off" (absent = on): RegionConfig ``enforce``
    pause/resume Accounts ``status`` active <-> paused (target ``{id}#*``)
    collect_now  ``{id}#*``: orchestrate the account, then a forced dispatch
                 of its regions; ``{id}#{region}``: forced dispatch of the pair
Unregistered accounts and regions outside ``REGION_ALLOWLIST`` are skipped.
"""
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

from boto3.dynamodb.conditions import Key

from app import direct_accounts

logger = logging.getLogger(__name__)

TABLE = "AmRequests"
INDEX = "ByStatus"
ACTIONS = ("enable", "disable", "set_mode", "enforce", "pause", "resume", "collect_now")
ACCOUNT_WIDE = ("pause", "resume", "collect_now")
ABANDONED_SECONDS = 900
MAX_PER_POLL = 200
RESULT_MAX = 500
_ACCOUNT_RE = re.compile(r"^\d{12}$")
_NAMES = {"#s": "status"}


class _Skip(Exception):
    """The request can't apply (unregistered account, region not allowed)."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _key(item: dict) -> dict:
    return {"request_id": item["request_id"], "target": item["target"]}


def claim(db: Any, item: dict) -> bool:
    """Move a pending item to running. True only for the caller that wins."""
    return bool(db.update_item_conditional(
        TABLE, _key(item),
        "SET #s = :running, started_at = :now",
        "#s = :pending",
        {":running": "running", ":pending": "pending", ":now": _now().isoformat()},
        names=_NAMES,
    ))


def finish(db: Any, item: dict, status: str, result: str) -> None:
    db.update_item_conditional(
        TABLE, _key(item),
        "SET #s = :st, #r = :res, completed_at = :now",
        "#s = :running",
        {":st": status, ":res": str(result)[:RESULT_MAX], ":running": "running",
         ":now": _now().isoformat()},
        names={**_NAMES, "#r": "result"},
    )


def reclaim_abandoned(db: Any) -> int:
    """Mark running items older than ABANDONED_SECONDS as failed. Returns the count."""
    cutoff = (_now() - timedelta(seconds=ABANDONED_SECONDS)).isoformat()
    count = 0
    start = None
    while True:
        page, start = db.query_page(TABLE, Key("status").eq("running"), index_name=INDEX,
                                    start_key=start)
        for item in page:
            started = str(item.get("started_at") or "")
            if started and started >= cutoff:
                continue
            if db.update_item_conditional(
                TABLE, _key(item),
                "SET #s = :failed, #r = :res, completed_at = :now",
                "#s = :running AND (attribute_not_exists(started_at) OR started_at < :cutoff)",
                {":failed": "failed", ":res": "abandoned", ":running": "running",
                 ":cutoff": cutoff, ":now": _now().isoformat()},
                names={**_NAMES, "#r": "result"},
            ):
                count += 1
        if not start:
            break
    if count:
        logger.warning("QW_AM_REQUEST_ABANDONED: %d running request(s) marked failed", count)
    return count


def _target(item: dict) -> tuple[str, str]:
    account_id, _, region = str(item.get("target") or "").partition("#")
    return account_id, region


def _registry_item(db: Any, account_id: str, cache: dict | None) -> dict | None:
    if cache is None:
        return direct_accounts.get_public(db, account_id)
    if account_id not in cache:
        cache[account_id] = direct_accounts.get_public(db, account_id)
    return cache[account_id]


def _validate(db: Any, config: Any, item: dict, cache: dict | None = None) -> tuple[str, str, dict]:
    """Return (account_id, region, registry item) or raise _Skip / ValueError.

    *cache* holds registry lookups for one poll; pause/resume always read
    the current status.
    """
    action = item.get("action")
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    account_id, region = _target(item)
    if not _ACCOUNT_RE.match(account_id):
        raise _Skip("invalid account id")
    fresh = action in ("pause", "resume")
    public = _registry_item(db, account_id, None if fresh else cache)
    if not public:
        raise _Skip(f"account {account_id} is not registered")
    if region == "*":
        if action not in ACCOUNT_WIDE:
            raise _Skip(f"{action} needs a region")
    elif region not in frozenset(getattr(config, "REGION_ALLOWLIST", frozenset())):
        raise _Skip(f"region {region or '-'} is not in the region allowlist")
    if action not in ("pause", "resume") and public.get("status") != direct_accounts.STATUS_ACTIVE:
        raise _Skip(f"account {account_id} is {public.get('status')}")
    return account_id, region, public


def _set_account_status(db: Any, account_id: str, current: str, new: str) -> tuple[str, str]:
    if current == new:
        return "done", f"account already {new}"
    ok = db.update_item_conditional(
        direct_accounts.TABLE, {"account_id": account_id},
        "SET #s = :new, updated_at = :now",
        "#s = :cur",
        {":new": new, ":cur": current, ":now": _now().isoformat()},
        names=_NAMES,
    )
    if not ok:
        return "failed", "account status changed concurrently"
    return "done", f"account {new}"


def _dispatch_text(result: Any) -> str:
    return f"dispatched {getattr(result, 'jobs_dispatched', 0)} job(s)"


def _run(db: Any, orchestrator: Any, dispatcher: Any, config: Any, item: dict,
         cache: dict | None = None) -> tuple[str, str]:
    """Run one claimed item. Returns (status, result)."""
    try:
        account_id, region, public = _validate(db, config, item, cache)
    except _Skip as exc:
        return "skipped", str(exc)
    except ValueError as exc:
        return "failed", str(exc)
    action = item["action"]
    mode = str(item.get("mode") or "").strip()
    by = str(item.get("requested_by") or "dashboard")
    if action in ("enable", "set_mode"):
        if action == "set_mode" and not mode:
            return "failed", "set_mode needs a mode"
        ok, text = orchestrator.apply_manual_am_action(
            account_id, region, f"enable_{mode}" if mode else "enable", by)
        return ("done" if ok else "failed"), text
    if action == "disable":
        ok, text = orchestrator.apply_manual_am_action(account_id, region, "disable", by)
        return ("done" if ok else "failed"), text
    if action == "enforce":
        mode = mode.lower() or "on"
        if mode not in ("on", "off"):
            return "failed", f"enforce mode must be on or off, not {mode!r}"
        key = {"account_id": account_id, "region": region}
        row = db.get_item("QuotaWardenRegionConfig", key)
        if not row:
            return "skipped", f"region {region} is not configured for {account_id}"
        db.update_fields("QuotaWardenRegionConfig", key,
                         {"enforce": mode == "on", "last_updated": _now().isoformat()},
                         existing=row)
        return "done", f"enforce {mode} by {by}"
    if action == "pause":
        return _set_account_status(db, account_id, public.get("status", ""), direct_accounts.STATUS_PAUSED)
    if action == "resume":
        return _set_account_status(db, account_id, public.get("status", ""), direct_accounts.STATUS_ACTIVE)
    # collect_now
    if region == "*":
        orchestrator.process_single_account(account_id)
        if dispatcher is None:
            return "done", "account processed; no SQS queue configured"
        return "done", _dispatch_text(
            dispatcher.dispatch_due("collect_now", accounts={account_id}, force=True))
    if dispatcher is None:
        return "failed", "no SQS queue configured"
    return "done", _dispatch_text(
        dispatcher.dispatch_due("collect_now", pairs=[(account_id, region)], force=True))


def _run_safe(db, orchestrator, dispatcher, config, item, cache=None) -> None:
    try:
        status, result = _run(db, orchestrator, dispatcher, config, item, cache)
    except Exception as exc:  # noqa: BLE001 - one request never stops the others
        logger.exception("AM request %s (%s) failed", item.get("request_id"), item.get("action"))
        status, result = "failed", f"Failed: {exc.__class__.__name__}"
    try:
        finish(db, item, status, result)
    except Exception:
        logger.warning("Could not record the result of AM request %s",
                       item.get("request_id"), exc_info=True)


def poll(db: Any, orchestrator: Any, dispatcher: Any, config: Any, *, workers: int = 10) -> int:
    """Run up to MAX_PER_POLL pending items (oldest first). Returns how many ran."""
    reclaim_abandoned(db)
    page, _ = db.query_page(TABLE, Key("status").eq("pending"), index_name=INDEX,
                            limit=MAX_PER_POLL, scan_forward=True)
    claimed = [item for item in page if claim(db, item)]
    if not claimed:
        return 0
    cache: dict = {}
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        for item in claimed:
            pool.submit(_run_safe, db, orchestrator, dispatcher, config, item, cache)
    logger.info("QuotaWarden: processed %d AmRequests item(s)", len(claimed))
    return len(claimed)
