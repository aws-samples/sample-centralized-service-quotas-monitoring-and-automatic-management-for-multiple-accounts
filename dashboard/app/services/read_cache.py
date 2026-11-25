"""Short-lived cache for the dashboard's portfolio-wide table reads.

Dashboard routes need every account's rows, which means a DynamoDB Scan. The
data changes once per collection cycle (daily by default), so each web
process scans a table at most once per ``QUOTAWARDEN_READ_CACHE_SECONDS``
(default 60) instead of on every request and for every browser tab.
Writes made through the web tier invalidate the affected table.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any

_lock = threading.Lock()
# (id(db), table) -> (db, loaded_at, items). Holding db keeps id() unambiguous.
_entries: dict[tuple[int, str], tuple[Any, float, list[dict]]] = {}


def _ttl() -> float:
    try:
        return max(0.0, float(os.getenv("QUOTAWARDEN_READ_CACHE_SECONDS", "60")))
    except ValueError:
        return 60.0


def scan(db: Any, table: str) -> list[dict]:
    """Return ``db.scan(table)``, reusing a recent result from this process."""
    ttl = _ttl()
    key = (id(db), table)
    now = time.monotonic()
    if ttl > 0:
        with _lock:
            entry = _entries.get(key)
            if entry and entry[0] is db and now - entry[1] < ttl:
                return [dict(i) if isinstance(i, dict) else i for i in entry[2]]
    items = db.scan(table)
    if ttl > 0 and isinstance(items, list):
        with _lock:
            _entries[key] = (db, now, [dict(i) if isinstance(i, dict) else i for i in items])
    return items


def invalidate(table: str | None = None) -> None:
    with _lock:
        for key in [k for k in _entries if table is None or k[1] == table]:
            _entries.pop(key, None)
