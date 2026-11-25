"""Registered account IDs published for the web tier.

The scheduler reads the account registry (the ``Accounts`` table, see
``direct_accounts``) before each cycle, Collect Now and AM request
(``refresh_registry``) and publishes the registered account IDs (active and
paused), and nothing else, to the ``_direct_scope`` row of the AccountScope
table. The web tier reads that row (``read_direct_ids``) and can't write it,
and it never sees role ARNs or ExternalIds.

IAM grants ``sts:AssumeRole`` on the role-name prefix; the application
fail-closed check (the account must be active in the registry) runs before
every assume.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

from app import direct_accounts

logger = logging.getLogger(__name__)

TABLE = "AccountScope"
KEY = {"account_id": "_direct_scope"}


def refresh_registry(config: Any, db: Any = None) -> frozenset[str] | None:
    """Read the registered account IDs and publish them to ``_direct_scope``.

    Returns the registered (active + paused) account IDs, or None when the
    registry could not be read. A read failure leaves the published row
    unchanged, so a transient error never drops working accounts. The row is
    rewritten only when the IDs change.
    """
    if db is None:
        return None
    try:
        ids = frozenset(direct_accounts.registered_ids(db))
    except Exception as exc:  # noqa: BLE001 - keep the previous row
        logger.warning("QW_READ_FAILED: could not read the account registry: %s",
                       exc.__class__.__name__)
        return None
    if os.environ.get("QW_FAKE_AWS") == "1":
        from app.services import fake_aws
        if not fake_aws.fake_aws_allowed(ids, getattr(config, "STACK_NAME", "")):
            # A load stack must hold only synthetic accounts: refuse the whole
            # registry rather than fake some accounts and assume others.
            logger.error("%s: QW_FAKE_AWS=1 but the stack name or the registry is not "
                         "synthetic-only; registry not published", fake_aws.REFUSED)
            return None
    try:
        publish_direct_ids(db, ids)
    except Exception:
        logger.warning("QuotaWarden: could not publish direct account IDs", exc_info=True)
    return ids




def publish_direct_ids(db: Any, ids: frozenset[str] | set[str]) -> None:
    """Write the account IDs (IDs only) to the ``_direct_scope`` row if changed."""
    wanted = sorted(ids)
    current = db.get_item(TABLE, KEY) or {}
    if current and sorted(current.get("account_ids") or []) == wanted:
        return
    db.put_item(TABLE, {
        **KEY,
        "account_ids": wanted,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })
    logger.info("QuotaWarden: published %d direct account ID(s)", len(wanted))


def read_direct_ids(db: Any) -> frozenset[str] | None:
    """IDs from the ``_direct_scope`` row; None when the row doesn't exist yet."""
    item = db.get_item(TABLE, KEY)
    if not item:
        return None
    return frozenset(
        str(v).strip() for v in (item.get("account_ids") or [])
        if str(v).strip().isdigit() and len(str(v).strip()) == 12
    )
