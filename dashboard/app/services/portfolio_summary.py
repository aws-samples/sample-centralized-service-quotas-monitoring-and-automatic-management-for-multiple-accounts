"""Portfolio summary row (Summaries ``scope=portfolio``, ``kind=summary``).

The scheduler recomputes it every hour from the per-account summary items
the collector writes (``scope=acct#<id>``, ``kind=account``), so the
dashboard reads one item instead of every quota row:

- ``accounts_total``: registered accounts (active + paused)
- ``accounts_by_level``: registered accounts by ``worst_level``
- ``quotas_by_level``: quota counts by level, summed over those accounts
- ``coverage``: accounts whose regions are all ``complete``, the others
  (``incomplete``) and registered accounts with no summary yet (``never``)
- ``records_by_status``: QuotaWardenRecords per ``path_status``
  (``QuotasByStatus`` index, Select=COUNT)
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from boto3.dynamodb.conditions import Attr, Key

from app import direct_accounts

logger = logging.getLogger(__name__)

TABLE = "Summaries"
SCOPE = "portfolio"
KIND = "summary"
TTL_DAYS = 30
LEVELS = ("critical", "warning", "watch", "ok", "no_data")
# Every path_status the happy and unhappy path processors write.
PATH_STATUSES = (
    "happy_path_in_progress",
    "happy_path_resolved",
    "unhappy_path_alert",
    "unhappy_path_resolved",
    "needs_investigation",
)
_PROJECTION = ("account_id", "counts", "worst_level", "regions_complete", "regions_total")


def build(db: Any) -> dict:
    """Compute the portfolio item (not written)."""
    registered = set(direct_accounts.registered_ids(db))
    rows = db.scan_projected(TABLE, _PROJECTION, filter_expression=Attr("kind").eq("account"))
    by_account = {
        str(r.get("account_id")): r for r in rows if str(r.get("account_id")) in registered
    }
    accounts_by_level = {level: 0 for level in LEVELS}
    quotas_by_level = {level: 0 for level in LEVELS}
    coverage = {"complete": 0, "incomplete": 0, "never": len(registered - set(by_account))}
    for row in by_account.values():
        level = str(row.get("worst_level") or "no_data")
        accounts_by_level[level if level in accounts_by_level else "no_data"] += 1
        counts = row.get("counts") or {}
        for lvl in LEVELS:
            quotas_by_level[lvl] += int(counts.get(lvl) or 0)
        total = int(row.get("regions_total") or 0)
        complete = int(row.get("regions_complete") or 0)
        coverage["complete" if total and complete >= total else "incomplete"] += 1
    records = {
        status: db.query_count(
            "QuotaWardenRecords", Key("path_status").eq(status), index_name="QuotasByStatus"
        )
        for status in PATH_STATUSES
    }
    now = datetime.now(timezone.utc)
    return {
        "scope": SCOPE,
        "kind": KIND,
        "accounts_total": len(registered),
        "accounts_by_level": accounts_by_level,
        "quotas_by_level": quotas_by_level,
        "coverage": coverage,
        "records_by_status": records,
        "updated_at": now.isoformat(),
        "expires_ttl": int(now.timestamp()) + TTL_DAYS * 86400,
    }


def write_portfolio_summary(db: Any, config: Any = None) -> dict | None:
    """Recompute and store the portfolio row. Failures are logged, never raised."""
    try:
        item = build(db)
        db.put_item(TABLE, item)
        logger.info(
            "QuotaWarden: portfolio summary written (%d accounts)", item["accounts_total"]
        )
        return item
    except Exception:
        logger.warning("QW_PORTFOLIO_SUMMARY_FAILED", exc_info=True)
        return None
