"""Cross-instance invalidation for the web tier's short-lived read caches.

The web tier runs as many Lambda instances, each with its own in-memory
``ReadModel`` cache (60 s by default). A write on one instance (resolve,
reopen, rename) invalidates only that instance's cache. To make the change
visible everywhere at once, each such write also bumps a counter in the
``_web_cache_generation`` row of ``QuotaWardenAccountConfig`` (the ``_`` prefix
keeps it out of every account listing, like the other sentinel rows there).

Before serving from its cache, an instance reads the counter once per request
(one GetItem, memoized on ``flask.g``). When it changed, the instance drops
its caches. A failed read is logged and treated as "no change", so it never
fails the request; the TTL still bounds staleness.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from flask import g, has_request_context

logger = logging.getLogger(__name__)

TABLE = "QuotaWardenAccountConfig"
KEY = {"account_id": "_web_cache_generation"}


def check(model) -> None:
    """Drop ``model``'s caches if another instance wrote since the last check."""
    if getattr(model, "cache_ttl", 0) <= 0 or not has_request_context():
        return
    checked = g.get("qw_cache_gen_checked")
    if checked is None:
        checked = set()
        g.qw_cache_gen_checked = checked
    if id(model) in checked:
        return
    checked.add(id(model))
    try:
        item = model.get_row(TABLE, KEY, ("generation",)) or {}
        generation = int(item.get("generation", 0) or 0)
    except Exception:
        logger.warning("Cache generation check failed; using the cache TTL only", exc_info=True)
        return
    previous = getattr(model, "_qw_cache_generation", None)
    model._qw_cache_generation = generation
    if previous is not None and previous != generation:
        model.invalidate()
        from app.services import read_cache
        read_cache.invalidate()


def bump(db) -> None:
    """Tell every web instance to drop its caches (after a dashboard write)."""
    try:
        db.update_item(
            TABLE, dict(KEY),
            "ADD #g :one SET #u = :t",
            {":one": 1, ":t": datetime.now(timezone.utc).isoformat()},
            {"#g": "generation", "#u": "updated_at"},
        )
    except Exception:
        logger.warning("Could not bump the web cache generation; other instances refresh within the cache TTL",
                       exc_info=True)
