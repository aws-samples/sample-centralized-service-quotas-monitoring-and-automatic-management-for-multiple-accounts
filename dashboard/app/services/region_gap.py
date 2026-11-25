"""Find regions with spend that QuotaWarden does not scan.

One Cost Explorer call per account per day (GetCostAndUsage costs USD 0.01
per request). The check never fails the collection cycle: missing
permissions give status ``needs_role_update`` and other problems give
``unavailable``.
"""
from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from typing import Any

from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)

REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d+$")
LOOKBACK_DAYS = 30
MIN_COST_USD = 1.0
MAX_REGIONS = 20
ACCESS_DENIED_CODES = frozenset({"AccessDenied", "AccessDeniedException", "UnauthorizedOperation"})


def spend_by_region(ce_client: Any, account_id: str, today: date) -> dict[str, float]:
    """Unblended cost per region code over the last LOOKBACK_DAYS days."""
    totals: dict[str, float] = {}
    request = {
        "TimePeriod": {
            "Start": (today - timedelta(days=LOOKBACK_DAYS)).isoformat(),
            "End": today.isoformat(),
        },
        "Granularity": "MONTHLY",
        "Metrics": ["UnblendedCost"],
        "GroupBy": [{"Type": "DIMENSION", "Key": "REGION"}],
        # Only this account, also when the role sits in a management account.
        "Filter": {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [account_id]}},
    }
    for _ in range(20):  # bounded paging
        resp = ce_client.get_cost_and_usage(**request)
        for period in resp.get("ResultsByTime", []):
            for group in period.get("Groups", []):
                region = (group.get("Keys") or [""])[0]
                if not REGION_RE.match(region or ""):
                    continue  # "global", "NoRegion", ...
                try:
                    amount = float(group["Metrics"]["UnblendedCost"]["Amount"])
                except (KeyError, TypeError, ValueError):
                    continue
                totals[region] = totals.get(region, 0.0) + amount
        token = resp.get("NextPageToken")
        if not token:
            break
        request["NextPageToken"] = token
    return totals


def check_region_gap(session: Any, account_id: str, scanned_regions: set[str],
                     today: date | None = None) -> dict:
    """Return {status, regions, reason}. ``regions`` lists unscanned regions with spend."""
    today = today or date.today()
    try:
        ce = session.client("ce", region_name="us-east-1")
        totals = spend_by_region(ce, account_id, today)
    except ClientError as exc:
        err = exc.response.get("Error", {})
        code, message = err.get("Code", ""), str(err.get("Message", ""))
        if "not enabled for cost explorer" in message.lower():
            return {"status": "unavailable", "regions": [],
                    "reason": "Cost Explorer is not enabled for this account"}
        if code in ACCESS_DENIED_CODES:
            return {"status": "needs_role_update", "regions": [],
                    "reason": "Customer role needs ce:GetCostAndUsage"}
        logger.warning("Region gap check failed for %s: %s", account_id, code)
        return {"status": "unavailable", "regions": [], "reason": code or "Cost Explorer error"}
    except Exception as exc:  # noqa: BLE001 - optional check
        logger.warning("Region gap check failed for %s: %s", account_id, type(exc).__name__)
        return {"status": "unavailable", "regions": [], "reason": type(exc).__name__}

    gaps = sorted(
        ((r, c) for r, c in totals.items() if c >= MIN_COST_USD and r not in scanned_regions),
        key=lambda g: -g[1],
    )[:MAX_REGIONS]
    # Stored in DynamoDB, which takes no floats: keep the amount as a string.
    gaps = [{"region": r, "cost_usd": f"{c:.2f}"} for r, c in gaps]
    return {"status": "gap" if gaps else "ok", "regions": gaps, "reason": ""}
