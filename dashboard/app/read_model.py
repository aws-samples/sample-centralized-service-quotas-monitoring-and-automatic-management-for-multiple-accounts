"""Paged DynamoDB reads for the dashboard request paths.

Every read a request handler makes goes through this module. It never calls
``Scan``: lists come from key queries (``Query`` on a table or GSI) or from
``BatchGetItem`` on known keys, read one page at a time.

* Each list call reads at most ``page_budget`` pages per source and stops at
  the request deadline. When it stops early it returns what it found and a
  ``next`` cursor (``partial`` is True).
* ``next`` cursors are opaque and signed. A cursor only works with the same
  filters it was issued for.
* Any DynamoDB error becomes ``ReadFailed``; the app turns it into a 503. A
  read path never answers an error with an empty list.
* Reads of the Accounts table use a projection without ``external_id_ct``
  and ``role_arn``, so secrets never reach the web tier's responses.

Table names: ``TABLE_ACCOUNTS``, ``TABLE_SUMMARIES``, ``TABLE_AM_REQUESTS``
and ``TABLE_SESSIONS`` when set, else ``TABLE_PREFIX`` + logical name.
``USAGE_INDEX_NAME`` names the ServiceQuotas usage GSI (default UsageIndex);
one account's quotas are read from ``AccountUsageIndex``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Iterable, Iterator

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Names shared with the writers (Summaries attribute names are assumptions
# about what the backend writes; they are kept here and in the test fixture).
# ---------------------------------------------------------------------------

LEVELS = ("critical", "warning", "watch", "ok")
# ServiceQuotas GSI: usage_acct ("<account>#<region>") / sk, in-use rows only.
ACCOUNT_USAGE_INDEX = "AccountUsageIndex"
COUNT_KEYS = LEVELS + ("no_data",)
LEVEL_RANK = {"critical": 0, "warning": 1, "watch": 2, "ok": 3, "no_data": 4}
PATH_STATUSES = (
    "healthy",
    "happy_path_in_progress",
    "happy_path_resolved",
    "unhappy_path_alert",
    "unhappy_path_resolved",
)
QUOTA_EVENT_PREFIXES = ("AWS_SERVICEQUOTAS_", "QUOTAWARDEN_REMEDIATION_")

# Account health order used for ranking and the "needs attention" list.
HEALTH_ORDER = ("access", "critical", "warning", "attention", "ok")
HEALTH_RANK = {name: i for i, name in enumerate(HEALTH_ORDER)}

PORTFOLIO_KEY = {"scope": "portfolio", "kind": "summary"}


def account_summary_key(account_id: str) -> dict:
    return {"scope": f"acct#{account_id}", "kind": "account"}


def region_summary_key(account_id: str, region: str) -> dict:
    return {"scope": f"acct#{account_id}", "kind": f"region#{region}"}


# Never add external_id_ct or role_arn here.
ACCOUNTS_FIELDS = ("account_id", "name", "status", "am_mode", "created_at", "updated_at", "tags")
ACCOUNT_SUMMARY_FIELDS = ("scope", "kind", "counts", "worst_level", "last_collected_at",
                          "regions_complete", "regions_total")
REGION_SUMMARY_FIELDS = ("scope", "kind", "counts", "top", "services_total", "services_ok",
                         "failed_services", "coverage_status", "last_collected_at")
CONFIG_FIELDS = (
    "account_id", "custom_name", "customer_name", "tenant_id", "tenant_custom_name",
    "support_level", "access_status", "access_error", "access_checked_at",
    "auto_management_status", "auto_management_mode", "am_mode_effective",
    "assessment_total", "assessment_managed_auto_adjust", "assessment_managed_notify_only",
    "assessment_unmanaged", "assessment_unmanaged_in_use", "assessment_unmanaged_unused",
    "region_gap_status", "region_gap_reason", "region_gap_checked_at", "region_gap_regions",
    "last_checked", "last_updated", "enabled_regions", "drift_status",
    "aggregate_compliance_status", "config_rule_compliance", "config_rule_deployment_status",
    "compliance_annotation", "compliance_evaluation_timestamp",
    "region_discovery_status", "region_discovery_error", "credential_source", "direct_since",
)
COVERAGE_FIELDS = (
    "account_id", "region", "am_status", "coverage_updated_at", "coverage_status",
    "coverage_first_error", "coverage_missing_key_quotas", "coverage_needs_role_update",
    "coverage_bedrock_unmatched_models", "coverage_bedrock_error", "coverage_failed_services",
    "coverage_services_discovered", "coverage_services_succeeded", "coverage_services_unsupported",
    "coverage_services_access_denied", "coverage_services_throttled", "coverage_quotas_collected",
    "coverage_quotas_with_usage_metric", "coverage_quotas_with_data", "coverage_quotas_without_data",
    "coverage_errors", "coverage_window_hours", "coverage_bedrock_models",
    "coverage_failed_services_total",
)

_ENV_TABLES = {
    "Accounts": "TABLE_ACCOUNTS",
    "Summaries": "TABLE_SUMMARIES",
    "AmRequests": "TABLE_AM_REQUESTS",
    "Sessions": "TABLE_SESSIONS",
}

MAX_LIMIT = 200
DEFAULT_DEADLINE_SECONDS = 25.0
MAX_DEADLINE_SECONDS = 50.0
# CSV exports run under their own budget (QW_EXPORT_DEADLINE_SECONDS). The
# web function sets 840 s: under its 900 s Lambda timeout and the 900 s
# API Gateway streaming integration timeout, so the generator always gets to
# write its #truncated marker before either limit closes the stream.
EXPORT_DEADLINE_SECONDS = 50.0
MAX_EXPORT_DEADLINE_SECONDS = 870.0
_BATCH_GET_MAX = 100
_BATCH_WRITE_MAX = 25
_UNPROCESSED_RETRIES = 5


class ReadFailed(Exception):
    """A DynamoDB read did not succeed. The app answers 503 (never an empty list)."""

    def __init__(self, source: str, reason: str):
        super().__init__(f"{source}: {reason}")
        self.source = source
        self.reason = reason


class CursorError(ValueError):
    """The ``next`` cursor is not valid for this request."""


class Deadline:
    """Wall-clock budget for one request, checked between DynamoDB pages."""

    def __init__(self, seconds: float):
        self.seconds = float(seconds)
        self._end = time.monotonic() + self.seconds
        self.hit = False

    def expired(self) -> bool:
        if time.monotonic() >= self._end:
            self.hit = True
            return True
        return False


@dataclass
class Page:
    items: list
    next: str | None = None
    total: int | None = None
    partial: bool = False
    extra: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Streams: one lazily paged Query, resumable after any item it returned.
# ---------------------------------------------------------------------------

def _jsonable_key(item: dict, key_attrs: tuple[str, ...]) -> dict:
    out = {}
    for name in key_attrs:
        if name in item:
            value = item[name]
            if isinstance(value, Decimal):
                raise CursorError("numeric key attributes are not supported in cursors")
            out[name] = value
    return out


class _QueryStream:
    def __init__(self, model: "ReadModel", name: str, source: str, table, kwargs: dict,
                 key_attrs: tuple[str, ...], state, page_limit: int,
                 budget: int | None, deadline: Deadline):
        self.name = name
        self._model = model
        self._source = source
        self._table = table
        self._kwargs = kwargs
        self._key_attrs = key_attrs
        self._page_limit = max(1, int(page_limit))
        self._budget = budget
        self._deadline = deadline
        self._buf: deque = deque()
        self._pages = 0
        self.blocked = False
        if state == "done":
            self._done = True
            self._start = None
        else:
            self._done = False
            self._start = state if isinstance(state, dict) and state else None
        self._position = self._start

    def _fill(self) -> None:
        while not self._buf and not self._done and not self.blocked:
            if self._budget is not None and self._pages >= self._budget:
                self.blocked = True
                return
            if self._deadline.expired():
                self.blocked = True
                return
            kw = dict(self._kwargs)
            kw["Limit"] = self._page_limit
            if self._start:
                kw["ExclusiveStartKey"] = self._start
            resp = self._model._call(self._source, self._table.query, **kw)
            self._pages += 1
            self._buf.extend(resp.get("Items", []))
            self._start = resp.get("LastEvaluatedKey")
            if not self._start:
                self._done = True

    def peek(self):
        self._fill()
        return self._buf[0] if self._buf else None

    def pop(self):
        item = self._buf.popleft()
        self._position = _jsonable_key(item, self._key_attrs)
        return item

    @property
    def exhausted(self) -> bool:
        return self._done and not self._buf

    def state(self):
        if self.exhausted:
            return "done"
        if not self._buf and self._start:
            # Everything read so far was consumed (or filtered out by
            # DynamoDB): resume after the last evaluated key, not the last
            # returned item, so empty filtered pages are not read again.
            return self._start
        return self._position


class _ListStream:
    """An in-memory list in consumption order; resumes after a stored position."""

    def __init__(self, name: str, items: list, pos: Callable[[dict], list], state):
        self.name = name
        self._pos = pos
        self.blocked = False
        if state == "done":
            self._buf: deque = deque()
            self._position = None
        else:
            start = tuple(state) if isinstance(state, list) else None
            self._buf = deque(i for i in items if start is None or tuple(pos(i)) < start)
            self._position = state if isinstance(state, list) else None

    def peek(self):
        return self._buf[0] if self._buf else None

    def pop(self):
        item = self._buf.popleft()
        self._position = list(self._pos(item))
        return item

    @property
    def exhausted(self) -> bool:
        return not self._buf

    def state(self):
        return "done" if self.exhausted else self._position


def _merged(streams: list, order: Callable[[dict], Any], desc: bool) -> Iterator[dict]:
    """K-way merge. Stops when a stream is blocked, so the order stays correct."""
    while True:
        best = None
        for s in streams:
            item = s.peek()
            if item is None:
                if s.blocked:
                    return
                continue
            k = order(item)
            if best is None or (k > best[0] if desc else k < best[0]):
                best = (k, s)
        if best is None:
            return
        yield best[1].pop()


def _chained(streams: list) -> Iterator[dict]:
    for s in streams:
        while True:
            item = s.peek()
            if item is None:
                if s.blocked:
                    return
                break
            yield s.pop()


# ---------------------------------------------------------------------------
# Small value helpers
# ---------------------------------------------------------------------------

def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _counts(value) -> dict:
    src = value if isinstance(value, dict) else {}
    return {k: _int(src.get(k)) for k in COUNT_KEYS}


def _words(q: str | None) -> list[str]:
    return [w for w in (q or "").lower().split() if w]


def _matches(words: list[str], *fields) -> bool:
    if not words:
        return True
    hay = " ".join(str(f or "") for f in fields).lower()
    return all(w in hay for w in words)


def _is_throttle_quota(item: dict) -> bool:
    return (item.get("service_code") == "servicequotas"
            and "throttle rate" in str(item.get("quota_name", "")).lower())


def _projection(fields: Iterable[str]) -> tuple[str, dict]:
    names = {f"#p{i}": f for i, f in enumerate(fields)}
    return ", ".join(names), names


def _event_time(item: dict) -> str:
    if item.get("_kind") == "health":
        return str(item.get("start_time") or item.get("last_updated") or "")
    return str(item.get("last_event_time") or item.get("last_updated") or "")


def _is_quota_health_event(item: dict) -> bool:
    code = str(item.get("type_code") or item.get("eventTypeCode") or "")
    return bool(code) and code.startswith(QUOTA_EVENT_PREFIXES)


# ---------------------------------------------------------------------------
# Read model
# ---------------------------------------------------------------------------

class ReadModel:
    """DynamoDB reads (and the web tier's two writes) for request handlers."""

    def __init__(self, resource, prefix: str = "", *, secret: str = "",
                 deadline_s: float = DEFAULT_DEADLINE_SECONDS, page_budget: int = 3,
                 cache_ttl: float = 60.0, region_allowlist: Iterable[str] = (),
                 export_deadline_s: float = EXPORT_DEADLINE_SECONDS,
                 export_max_total: int = 10, export_per_user: int = 1):
        self._resource = resource
        self.prefix = prefix or ""
        self._secret = secret or ""
        self.deadline_s = min(max(float(deadline_s), 1.0), MAX_DEADLINE_SECONDS)
        self.export_deadline_s = min(max(float(export_deadline_s), 1.0), MAX_EXPORT_DEADLINE_SECONDS)
        self.export_max_total = int(export_max_total)
        self.export_per_user = int(export_per_user)
        self.page_budget = max(1, int(page_budget))
        self.cache_ttl = max(0.0, float(cache_ttl))
        self.region_allowlist = tuple(sorted(set(region_allowlist or ())))
        self._lock = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._cache: dict[str, tuple[float, Any]] = {}

    # -- construction ------------------------------------------------------

    # B107 reviewed: "" means "no cursor secret" (taken from the app config), not a password.
    @classmethod
    def from_env(cls, secret: str = "") -> "ReadModel":  # nosec B107
        import boto3
        from botocore.config import Config as BotoConfig
        from app.config import Config

        def _float(name, default):
            try:
                return float(os.getenv(name, "") or default)
            except ValueError:
                return default

        boto_cfg = BotoConfig(connect_timeout=2, read_timeout=5,
                              retries={"max_attempts": 3, "mode": "standard"})
        region = os.getenv("AWS_REGION") or getattr(Config, "AWS_REGION", None) or "us-east-1"
        resource = boto3.session.Session(region_name=region).resource("dynamodb", config=boto_cfg)
        return cls(
            resource,
            getattr(Config, "TABLE_PREFIX", "") or "",
            secret=secret,
            deadline_s=_float("QW_REQUEST_DEADLINE_SECONDS", DEFAULT_DEADLINE_SECONDS),
            page_budget=int(_float("QW_PAGE_BUDGET", 3)),
            cache_ttl=_float("QUOTAWARDEN_READ_CACHE_SECONDS", 60.0),
            region_allowlist=getattr(Config, "REGION_ALLOWLIST", ()) or (),
            export_deadline_s=_float("QW_EXPORT_DEADLINE_SECONDS", EXPORT_DEADLINE_SECONDS),
            export_max_total=int(_float("QW_MAX_CONCURRENT_EXPORTS", 10)),
            export_per_user=int(_float("QW_MAX_EXPORTS_PER_USER", 1)),
        )

    def table_name(self, logical: str) -> str:
        env = _ENV_TABLES.get(logical)
        if env:
            value = os.getenv(env, "").strip()
            if value:
                return value
        return f"{self.prefix}{logical}"

    @staticmethod
    def usage_index_name() -> str:
        return os.getenv("USAGE_INDEX_NAME", "").strip() or "UsageIndex"

    def _table(self, logical: str):
        return self._resource.Table(self.table_name(logical))

    def deadline(self, seconds: float | None = None) -> Deadline:
        return Deadline(self.deadline_s if seconds is None else min(float(seconds), MAX_DEADLINE_SECONDS))

    def export_deadline(self) -> Deadline:
        """Budget of one streamed CSV export (``export_deadline_s``)."""
        return Deadline(self.export_deadline_s)

    def export_limiter(self):
        """Caps exports running at once (QW_MAX_CONCURRENT_EXPORTS, QW_MAX_EXPORTS_PER_USER).

        A lease outlives the export budget by 60 s, past the Lambda timeout.
        """
        from app.services.export_limiter import ExportLimiter
        return ExportLimiter(self._table("QuotaWardenAccountConfig"), max_total=self.export_max_total,
                             per_user=self.export_per_user, lease_seconds=self.export_deadline_s + 60)

    # -- low-level calls ---------------------------------------------------

    @staticmethod
    def _call(source: str, fn, **kwargs):
        try:
            return fn(**kwargs)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code") or exc.__class__.__name__
            raise ReadFailed(source, str(code)) from exc
        except BotoCoreError as exc:
            raise ReadFailed(source, exc.__class__.__name__) from exc

    def get_row(self, logical: str, key: dict, fields: Iterable[str] | None = None) -> dict | None:
        kwargs: dict[str, Any] = {"Key": key}
        if fields:
            expr, names = _projection(fields)
            kwargs["ProjectionExpression"] = expr
            kwargs["ExpressionAttributeNames"] = names
        resp = self._call(logical, self._table(logical).get_item, **kwargs)
        return resp.get("Item")

    def batch_get(self, logical: str, keys: list[dict], fields: Iterable[str]) -> list[dict]:
        """BatchGetItem in chunks of 100 with a projection; retries unprocessed keys."""
        name = self.table_name(logical)
        expr, names = _projection(fields)
        out: list[dict] = []
        seen: set[str] = set()
        unique = []
        for k in keys:
            marker = json.dumps(k, sort_keys=True)
            if marker not in seen:
                seen.add(marker)
                unique.append(k)
        for start in range(0, len(unique), _BATCH_GET_MAX):
            request = {name: {"Keys": unique[start:start + _BATCH_GET_MAX],
                              "ProjectionExpression": expr, "ExpressionAttributeNames": names}}
            for attempt in range(_UNPROCESSED_RETRIES + 1):
                resp = self._call(logical, self._resource.batch_get_item, RequestItems=request)
                out.extend(resp.get("Responses", {}).get(name, []))
                request = resp.get("UnprocessedKeys") or {}
                if not request:
                    break
                time.sleep(min(0.05 * (2 ** attempt), 1.0))
            else:
                raise ReadFailed(logical, "UnprocessedKeys")
        return out

    def _query_all(self, logical: str, deadline: Deadline, **kwargs) -> list[dict]:
        """Every page of one Query (small, bounded key ranges only); deadline -> ReadFailed."""
        table = self._table(logical)
        items: list[dict] = []
        while True:
            if deadline.expired():
                raise ReadFailed(logical, "DeadlineExceeded")
            resp = self._call(logical, table.query, **kwargs)
            items.extend(resp.get("Items", []))
            last = resp.get("LastEvaluatedKey")
            if not last:
                return items
            kwargs["ExclusiveStartKey"] = last

    def _stream(self, name: str, logical: str, kwargs: dict, key_attrs: tuple[str, ...],
                state, page_limit: int, budget: int | None, deadline: Deadline) -> _QueryStream:
        return _QueryStream(self, name, logical, self._table(logical), kwargs, key_attrs,
                            state, page_limit, budget, deadline)

    # -- cache -------------------------------------------------------------

    def _cached(self, key: str, builder: Callable[[], Any], valid: Callable[[Any], bool] | None = None):
        """Per-process TTL cache; one builder at a time per key (single flight)."""
        if self.cache_ttl <= 0:
            return builder()
        # Another instance's write (rename, resolve) clears this cache too.
        from app.services import cache_generation
        cache_generation.check(self)
        with self._lock:
            entry = self._cache.get(key)
            if entry and time.monotonic() - entry[0] < self.cache_ttl and (valid is None or valid(entry[1])):
                return entry[1]
            klock = self._key_locks.setdefault(key, threading.Lock())
        with klock:
            with self._lock:
                entry = self._cache.get(key)
                if entry and time.monotonic() - entry[0] < self.cache_ttl and (valid is None or valid(entry[1])):
                    return entry[1]
            value = builder()
            with self._lock:
                self._cache[key] = (time.monotonic(), value)
            return value

    def invalidate(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._cache.clear()
            else:
                self._cache.pop(key, None)

    # -- cursors -----------------------------------------------------------

    def _serializer(self):
        from itsdangerous import URLSafeSerializer
        if not self._secret:
            raise RuntimeError("FLASK_SECRET_KEY is not set; refusing to sign cursors")
        return URLSafeSerializer(self._secret, salt="qw-cursor")

    @staticmethod
    def _filter_hash(filters: dict) -> str:
        raw = json.dumps(filters, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def encode_cursor(self, filters: dict, state) -> str:
        return self._serializer().dumps({"f": self._filter_hash(filters), "k": state})

    def decode_cursor(self, token: str | None, filters: dict):
        if not token:
            return None
        from itsdangerous import BadSignature
        if len(token) > 4096:
            raise CursorError("cursor too long")
        try:
            data = self._serializer().loads(token)
        except BadSignature as exc:
            raise CursorError("bad cursor signature") from exc
        if not isinstance(data, dict) or data.get("f") != self._filter_hash(filters):
            raise CursorError("cursor does not match these filters")
        return data.get("k")

    def _paged(self, gen: Iterator[dict], streams: list, limit: int,
               keep: Callable[[dict], bool], filters: dict) -> Page:
        rows: list[dict] = []
        if limit > 0:
            for item in gen:
                if keep(item):
                    rows.append(item)
                    if len(rows) >= limit:
                        break
        more = any(not s.exhausted for s in streams)
        blocked = any(s.blocked for s in streams)
        nxt = self.encode_cursor(filters, {s.name: s.state() for s in streams}) if more else None
        return Page(items=rows, next=nxt, partial=bool(blocked and len(rows) < limit))

    @staticmethod
    def _stream_state(state, name: str):
        if state is None:
            return None
        if not isinstance(state, dict):
            raise CursorError("cursor has the wrong shape")
        return state.get(name, "done")

    # -- registry ----------------------------------------------------------

    def registered_accounts(self) -> dict[str, dict]:
        """Public fields of the active and paused accounts, by id.

        Read from the ``ByStatus`` index only: the web role is denied every
        read of the Accounts base table, which holds the ExternalId
        ciphertexts. The index projects ``ACCOUNTS_FIELDS`` and nothing secret.
        """
        def build():
            out: dict[str, dict] = {}
            dl = self.deadline()
            expr, names = _projection(ACCOUNTS_FIELDS)
            for status in ("active", "paused"):
                for item in self._query_all(
                        "Accounts", dl, IndexName="ByStatus",
                        KeyConditionExpression=Key("status").eq(status),
                        ProjectionExpression=expr, ExpressionAttributeNames=names):
                    aid = str(item.get("account_id", ""))
                    if aid.isdigit() and len(aid) == 12:
                        out[aid] = item
            return out
        return self._cached("registered_accounts", build)

    def registered_ids(self) -> frozenset[str]:
        """Active and paused account IDs (ByStatus index)."""
        return frozenset(self.registered_accounts())

    def direct_scope_ids(self) -> frozenset[str] | None:
        """IDs from the ``_direct_scope`` fallback row, or None when the row does not exist."""
        def build():
            item = self.get_row("AccountScope", {"account_id": "_direct_scope"},
                                ("account_id", "account_ids"))
            if not item:
                return None
            return frozenset(
                str(v).strip() for v in (item.get("account_ids") or [])
                if str(v).strip().isdigit() and len(str(v).strip()) == 12
            )
        return self._cached("direct_scope", build)

    # -- account index -----------------------------------------------------

    def account_index(self, ids: Iterable[str]) -> list[dict]:
        """One entry per registered account, sorted by id (cached, single flight)."""
        wanted = frozenset(ids)

        def build():
            keys = sorted(wanted)
            registry = self.registered_accounts()
            accounts = {a: registry[a] for a in keys if a in registry}
            summaries = {str(i.get("scope", ""))[5:]: i for i in self.batch_get(
                "Summaries", [account_summary_key(a) for a in keys], ACCOUNT_SUMMARY_FIELDS)}
            configs = {i["account_id"]: i for i in self.batch_get(
                "QuotaWardenAccountConfig", [{"account_id": a} for a in keys], CONFIG_FIELDS)}
            entries = [_index_entry(a, accounts.get(a), summaries.get(a), configs.get(a)) for a in keys]
            return (wanted, entries)

        return self._cached("index", build, valid=lambda v: v[0] == wanted)[1]

    def list_accounts(self, index: list[dict], *, q: str | None = None, status: str | None = None,
                      level: str | None = None, sort: str = "attention", limit: int = 50,
                      cursor: str | None = None) -> Page:
        filters = {"op": "accounts", "q": q or "", "status": status or "", "level": level or "",
                   "sort": sort}
        offset = self.decode_cursor(cursor, filters) or 0
        if not isinstance(offset, int) or offset < 0:
            raise CursorError("cursor has the wrong shape")
        rows = filter_accounts(index, q=q, status=status, level=level)
        rows = sort_accounts(rows, sort)
        page = rows[offset:offset + limit]
        end = offset + len(page)
        nxt = self.encode_cursor(filters, end) if end < len(rows) else None
        return Page(items=page, next=nxt, total=len(rows))

    # -- summaries ---------------------------------------------------------

    def portfolio_row(self) -> dict:
        return self._cached("portfolio", lambda: self.get_row("Summaries", PORTFOLIO_KEY) or {})

    def count_records_by_status(self) -> dict:
        def build():
            dl = self.deadline()
            out = {}
            for status in PATH_STATUSES:
                total = 0
                kwargs: dict[str, Any] = {"IndexName": "QuotasByStatus", "Select": "COUNT",
                                          "KeyConditionExpression": Key("path_status").eq(status)}
                table = self._table("QuotaWardenRecords")
                while True:
                    if dl.expired():
                        raise ReadFailed("QuotaWardenRecords", "DeadlineExceeded")
                    resp = self._call("QuotaWardenRecords", table.query, **kwargs)
                    total += _int(resp.get("Count"))
                    if not resp.get("LastEvaluatedKey"):
                        break
                    kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
                out[status] = total
            return out
        return self._cached("records_by_status", build)

    def portfolio_summary(self, index: list[dict]) -> dict:
        row = self.portfolio_row()
        if "accounts_by_level" in row:
            by_level = _counts(row.get("accounts_by_level"))
        else:
            by_level = {k: 0 for k in COUNT_KEYS}
            for e in index:
                by_level[e["worst_level"] if e["worst_level"] in by_level else "no_data"] += 1
        if "quotas_by_level" in row:
            quotas = _counts(row.get("quotas_by_level"))
        else:
            quotas = {k: 0 for k in COUNT_KEYS}
            for e in index:
                for k in COUNT_KEYS:
                    quotas[k] += e["counts"][k]
        if isinstance(row.get("coverage"), dict):
            coverage = {k: _int(v) for k, v in row["coverage"].items()}
        else:
            complete = sum(e["regions_complete"] for e in index)
            total = sum(e["regions_total"] for e in index)
            coverage = {"complete": complete, "incomplete": max(total - complete, 0)}
        if isinstance(row.get("records_by_path_status"), dict):
            records = {k: _int(v) for k, v in row["records_by_path_status"].items()}
        else:
            records = self.count_records_by_status()
        return {
            "accounts": len(index),
            "accounts_by_level": by_level,
            "quotas_by_level": quotas,
            "coverage": coverage,
            "records_by_path_status": records,
            "updated_at": row.get("updated_at"),
            "source": "summary" if row else "computed",
        }

    def top_quotas(self, scope: frozenset[str], limit: int = 10) -> list[dict]:
        """Highest-utilization quotas from the critical and warning partitions."""
        dl = self.deadline()
        streams = [self._stream(lvl, "ServiceQuotas",
                                {"IndexName": self.usage_index_name(),
                                 "KeyConditionExpression": Key("usage_pk").eq(lvl)},
                                ("usage_pk", "usage_sk", "pk", "sk"), None, 25, 2, dl)
                   for lvl in ("critical", "warning")]
        rows = []
        for item in _chained(streams):
            if item.get("account_id") in scope and not _is_throttle_quota(item):
                rows.append(item)
                if len(rows) >= limit:
                    break
        return rows

    def quota_total(self, index: list[dict], levels: Iterable[str], account_id: str | None = None) -> int | None:
        levels = tuple(levels)
        if account_id:
            entry = next((e for e in index if e["account_id"] == account_id), None)
            if entry is None or not entry["has_summary"]:
                return None
            return sum(entry["counts"][lvl] for lvl in levels)
        row = self.portfolio_row()
        if "quotas_by_level" in row:
            counts = _counts(row.get("quotas_by_level"))
            return sum(counts[lvl] for lvl in levels)
        if index and all(e["has_summary"] for e in index):
            return sum(e["counts"][lvl] for e in index for lvl in levels)
        return None

    # -- quotas ------------------------------------------------------------

    def _regions_for(self, account_id: str, region: str | None) -> list[str]:
        if region:
            return [region]
        if self.region_allowlist:
            return list(self.region_allowlist)
        rows = self._query_all("QuotaWardenRegionConfig", self.deadline(),
                               KeyConditionExpression=Key("account_id").eq(account_id),
                               ProjectionExpression="#r", ExpressionAttributeNames={"#r": "region"})
        return sorted({str(r.get("region", "")) for r in rows if r.get("region")})

    def _quota_streams(self, *, levels, account_id, region, service, state, page_limit,
                       budget, deadline):
        if account_id:
            # The sparse AccountUsageIndex holds only the partition's in-use
            # rows, so a page isn't spent filtering out thousands of unused ones.
            streams = []
            for r in self._regions_for(account_id, region):
                flt = None
                if levels and set(levels) != set(LEVELS):
                    flt = Attr("usage_pk").is_in(list(levels))
                if service:
                    flt = Attr("service_code").eq(service) if flt is None else flt & Attr("service_code").eq(service)
                kwargs: dict[str, Any] = {"IndexName": ACCOUNT_USAGE_INDEX,
                                          "KeyConditionExpression": Key("usage_acct").eq(f"{account_id}#{r}")}
                if flt is not None:
                    kwargs["FilterExpression"] = flt
                streams.append(self._stream(
                    r, "ServiceQuotas", kwargs, ("usage_acct", "sk", "pk"),
                    self._stream_state(state, r), page_limit, budget, deadline))
            return streams, _chained(streams)
        streams = []
        for lvl in levels:
            kwargs: dict[str, Any] = {"IndexName": self.usage_index_name(),
                                      "KeyConditionExpression": Key("usage_pk").eq(lvl)}
            flt = None
            if region:
                flt = Attr("region").eq(region)
            if service:
                flt = Attr("service_code").eq(service) if flt is None else flt & Attr("service_code").eq(service)
            if flt is not None:
                kwargs["FilterExpression"] = flt
            streams.append(self._stream(lvl, "ServiceQuotas", kwargs, ("usage_pk", "usage_sk", "pk", "sk"),
                                        self._stream_state(state, lvl), page_limit, budget, deadline))
        return streams, _merged(streams, lambda i: str(i.get("usage_sk", "")), desc=False)

    @staticmethod
    def _quota_keep(scope, q, names):
        words = _words(q)

        def keep(item):
            aid = item.get("account_id", "")
            if aid not in scope or _is_throttle_quota(item):
                return False
            return _matches(words, item.get("quota_name"), item.get("service_code"),
                            item.get("service_name"), aid, (names or {}).get(aid, ""))
        return keep

    def quotas(self, scope: frozenset[str], *, levels: Iterable[str] = LEVELS, account_id: str | None = None,
               region: str | None = None, service: str | None = None, q: str | None = None,
               names: dict | None = None, limit: int = 100, cursor: str | None = None,
               deadline: Deadline | None = None) -> Page:
        levels = tuple(lvl for lvl in LEVELS if lvl in set(levels))
        filters = {"op": "quotas", "levels": levels, "account_id": account_id or "", "region": region or "",
                   "service": service or "", "q": q or ""}
        if account_id:
            # Cursors from the earlier base-table read don't fit the index keys.
            filters["ix"] = ACCOUNT_USAGE_INDEX
        state = self.decode_cursor(cursor, filters)
        dl = deadline or self.deadline()
        streams, gen = self._quota_streams(levels=levels, account_id=account_id, region=region,
                                           service=service, state=state, page_limit=limit + 1,
                                           budget=self.page_budget, deadline=dl)
        return self._paged(gen, streams, limit, self._quota_keep(scope, q, names), filters)

    def iter_quotas(self, scope: frozenset[str], deadline: Deadline, *, levels: Iterable[str] = LEVELS,
                    account_id: str | None = None, region: str | None = None, service: str | None = None,
                    q: str | None = None, names: dict | None = None) -> Iterator[dict]:
        levels = tuple(lvl for lvl in LEVELS if lvl in set(levels))
        _, gen = self._quota_streams(levels=levels, account_id=account_id, region=region, service=service,
                                     state=None, page_limit=500, budget=None, deadline=deadline)
        keep = self._quota_keep(scope, q, names)
        return (i for i in gen if keep(i))

    def account_usage_rows(self, account_id: str) -> list[dict]:
        """Every quota row with usage for one account, all regions (for the report)."""
        dl = self.deadline()
        rows: list[dict] = []
        for r in self._regions_for(account_id, None):
            rows.extend(self._query_all(
                "ServiceQuotas", dl, KeyConditionExpression=Key("pk").eq(f"{account_id}#{r}"),
                FilterExpression=Attr("usage_pk").exists() | Attr("value").gt(0)))
        return rows

    # -- records -----------------------------------------------------------

    def _record_streams(self, *, path_status, account_id, since, state, page_limit, budget, deadline):
        rec_keys = ("account_id", "quota_key")
        gsi_keys = ("path_status", "last_updated", "account_id", "quota_key")
        if account_id:
            kwargs: dict[str, Any] = {"KeyConditionExpression": Key("account_id").eq(account_id)}
            if path_status:
                kwargs["FilterExpression"] = Attr("path_status").eq(path_status)
            s = self._stream("acct", "QuotaWardenRecords", kwargs, rec_keys,
                             self._stream_state(state, "acct"), page_limit, budget, deadline)
            return [s], _chained([s])
        statuses = [path_status] if path_status else list(PATH_STATUSES)
        streams = []
        for st in statuses:
            cond = Key("path_status").eq(st)
            if since:
                cond = cond & Key("last_updated").gte(since)
            streams.append(self._stream(st, "QuotaWardenRecords",
                                        {"IndexName": "QuotasByStatus", "KeyConditionExpression": cond,
                                         "ScanIndexForward": False},
                                        gsi_keys, self._stream_state(state, st), page_limit, budget, deadline))
        return streams, _merged(streams, lambda i: str(i.get("last_updated", "")), desc=True)

    def records(self, scope: frozenset[str], *, path_status: str | None = None, account_id: str | None = None,
                limit: int = 100, cursor: str | None = None, deadline: Deadline | None = None) -> Page:
        filters = {"op": "records", "path_status": path_status or "", "account_id": account_id or ""}
        state = self.decode_cursor(cursor, filters)
        streams, gen = self._record_streams(path_status=path_status, account_id=account_id, since=None,
                                            state=state, page_limit=limit + 1, budget=self.page_budget,
                                            deadline=deadline or self.deadline())
        return self._paged(gen, streams, limit, lambda i: i.get("account_id") in scope, filters)

    def iter_records(self, scope: frozenset[str], deadline: Deadline, *, path_status: str | None = None,
                     account_id: str | None = None) -> Iterator[dict]:
        _, gen = self._record_streams(path_status=path_status, account_id=account_id, since=None,
                                      state=None, page_limit=500, budget=None, deadline=deadline)
        return (i for i in gen if i.get("account_id") in scope)

    # -- events ------------------------------------------------------------

    def events(self, scope: frozenset[str], *, account_id: str | None = None, since: str | None = None,
               region: str | None = None, limit: int = 100, cursor: str | None = None,
               deadline: Deadline | None = None) -> Page:
        """Quota events, newest first. Items carry ``_kind`` = health | record."""
        filters = {"op": "events", "account_id": account_id or "", "since": since or "", "region": region or ""}
        state = self.decode_cursor(cursor, filters)
        dl = deadline or self.deadline()

        def tag(kind):
            def _t(item):
                out = dict(item)
                out["_kind"] = kind
                return out
            return _t

        if account_id:
            cond = Key("account_id").eq(account_id)
            if since:
                cond = cond & Key("start_time").gte(since)
            health = self._stream("health", "HealthEvents",
                                  {"IndexName": "EventsByAccount", "KeyConditionExpression": cond,
                                   "ScanIndexForward": False},
                                  ("account_id", "start_time", "event_arn"),
                                  self._stream_state(state, "health"), limit + 1, self.page_budget, dl)
            rec_state = self._stream_state(state, "records")
            recs = []
            if rec_state != "done":
                recs = [tag("record")(r) for r in self._query_all(
                    "QuotaWardenRecords", dl, KeyConditionExpression=Key("account_id").eq(account_id))]
                if since:
                    recs = [r for r in recs if _event_time(r) >= since]

            def pos(item):
                return [_event_time(item), str(item.get("quota_key", ""))]
            recs.sort(key=pos, reverse=True)
            rec_stream = _ListStream("records", recs, pos, rec_state)
            health_tagged = _TaggingStream(health, tag("health"))
            streams = [health_tagged, rec_stream]
        else:
            rs, _ = self._record_streams(path_status=None, account_id=None, since=since, state=state,
                                         page_limit=limit + 1, budget=self.page_budget, deadline=dl)
            streams = [_TaggingStream(s, tag("record")) for s in rs]

        def keep(item):
            if item.get("account_id") not in scope:
                return False
            if item["_kind"] == "health" and not _is_quota_health_event(item):
                return False
            if region and str(item.get("region", "")) != region:
                return False
            return True

        gen = _merged(streams, _event_time, desc=True)
        return self._paged(gen, streams, limit, keep, filters)

    # -- coverage ----------------------------------------------------------

    def coverage(self, index: list[dict], *, status: str = "all", account_id: str | None = None,
                 limit: int = 50, cursor: str | None = None) -> Page:
        """Accounts problems-first, each with its region coverage rows."""
        filters = {"op": "coverage", "status": status, "account_id": account_id or ""}
        offset = self.decode_cursor(cursor, filters) or 0
        if not isinstance(offset, int) or offset < 0:
            raise CursorError("cursor has the wrong shape")
        rows = [e for e in index if not account_id or e["account_id"] == account_id]
        if status in ("incomplete", "failed"):
            rows = [e for e in rows if e["problems"] > 0]
        rows = sorted(rows, key=lambda e: (-e["problems"], LEVEL_RANK.get(e["worst_level"], 5), e["account_id"]))
        page = rows[offset:offset + limit]
        end = offset + len(page)
        region_rows = self.region_rows([e["account_id"] for e in page])
        nxt = self.encode_cursor(filters, end) if end < len(rows) else None
        return Page(items=page, next=nxt, total=len(rows), extra={"regions": region_rows})

    def region_rows(self, account_ids: list[str], fields: Iterable[str] = COVERAGE_FIELDS) -> dict[str, list[dict]]:
        """RegionConfig rows per account (BatchGet over the allowlist, else Query per account)."""
        out: dict[str, list[dict]] = {a: [] for a in account_ids}
        if not account_ids:
            return out
        if self.region_allowlist:
            keys = [{"account_id": a, "region": r} for a in account_ids for r in self.region_allowlist]
            for item in self.batch_get("QuotaWardenRegionConfig", keys, fields):
                out.setdefault(item.get("account_id", ""), []).append(item)
        else:
            dl = self.deadline()
            for a in account_ids:
                out[a] = self._query_all("QuotaWardenRegionConfig", dl,
                                         KeyConditionExpression=Key("account_id").eq(a))
        for rows in out.values():
            rows.sort(key=lambda r: str(r.get("region", "")))
        return out

    def account_regions(self, account_id: str) -> list[dict]:
        """Every RegionConfig row of one account, with its Summaries region row under ``summary``."""
        rows = self._query_all("QuotaWardenRegionConfig", self.deadline(),
                               KeyConditionExpression=Key("account_id").eq(account_id))
        regions = sorted({str(r.get("region", "")) for r in rows if r.get("region")} | set(self.region_allowlist))
        summaries = {str(s.get("kind", ""))[7:]: s for s in self.batch_get(
            "Summaries", [region_summary_key(account_id, r) for r in regions], REGION_SUMMARY_FIELDS)}
        by_region = {str(r.get("region", "")): dict(r) for r in rows}
        out = []
        for r in sorted(set(by_region) | set(summaries)):
            row = by_region.get(r) or {"account_id": account_id, "region": r}
            s = summaries.get(r)
            if s:
                top = s.get("top") if isinstance(s.get("top"), list) else []
                row["summary"] = {
                    "counts": _counts(s.get("counts")),
                    "top_quota": top[0] if top else None,
                    "services_total": _int(s.get("services_total")),
                    "services_ok": _int(s.get("services_ok")),
                    "failed_services": [str(x)[:120] for x in (s.get("failed_services") or [])][:50],
                    "coverage_status": s.get("coverage_status", ""),
                    "last_collected_at": s.get("last_collected_at", ""),
                }
            out.append(row)
        return out

    def config_rows(self, keys: list[str], fields: Iterable[str]) -> dict[str, dict]:
        """AccountConfig rows by account_id (sentinel rows such as ``_collection_status`` too)."""
        items = self.batch_get("QuotaWardenAccountConfig", [{"account_id": k} for k in keys],
                               ("account_id",) + tuple(f for f in fields if f != "account_id"))
        return {i["account_id"]: i for i in items}

    def region_config_rows(self, account_id: str) -> list[dict]:
        return self._query_all("QuotaWardenRegionConfig", self.deadline(),
                               KeyConditionExpression=Key("account_id").eq(account_id))

    def account_records(self, account_id: str) -> list[dict]:
        return self._query_all("QuotaWardenRecords", self.deadline(),
                               KeyConditionExpression=Key("account_id").eq(account_id))

    def account_assessments(self, account_id: str) -> list[dict]:
        return self._query_all("QuotaWardenAssessments", self.deadline(),
                               KeyConditionExpression=Key("account_id").eq(account_id))

    def record(self, account_id: str, quota_key: str) -> dict | None:
        return self.get_row("QuotaWardenRecords", {"account_id": account_id, "quota_key": quota_key})

    # -- AmRequests (the web tier's only data write besides sessions) --------

    def put_requests(self, items: list[dict]) -> int:
        """BatchWriteItem puts into AmRequests; returns the number written."""
        name = self.table_name("AmRequests")
        written = 0
        for start in range(0, len(items), _BATCH_WRITE_MAX):
            request = {name: [{"PutRequest": {"Item": i}} for i in items[start:start + _BATCH_WRITE_MAX]]}
            for attempt in range(_UNPROCESSED_RETRIES + 1):
                resp = self._call("AmRequests", self._resource.batch_write_item, RequestItems=request)
                request = resp.get("UnprocessedItems") or {}
                if not request:
                    break
                time.sleep(min(0.05 * (2 ** attempt), 1.0))
            else:
                raise ReadFailed("AmRequests", "UnprocessedItems")
            written += min(_BATCH_WRITE_MAX, len(items) - start)
        return written

    def request_progress(self, request_id: str) -> list[dict]:
        return self._query_all("AmRequests", self.deadline(),
                               KeyConditionExpression=Key("request_id").eq(request_id),
                               ProjectionExpression="#t, #s, #r",
                               ExpressionAttributeNames={"#t": "target", "#s": "status", "#r": "result"})


class _TaggingStream:
    """Wraps a stream and copies each popped item with a ``_kind`` tag."""

    def __init__(self, inner, tagger):
        self._inner = inner
        self._tagger = tagger
        self.name = inner.name
        self._head = None

    def peek(self):
        if self._head is None:
            raw = self._inner.peek()
            self._head = self._tagger(raw) if raw is not None else None
        return self._head

    def pop(self):
        head = self.peek()
        self._inner.pop()
        self._head = None
        return head

    @property
    def blocked(self):
        return self._inner.blocked

    @property
    def exhausted(self):
        return self._inner.exhausted

    def state(self):
        return self._inner.state()


# ---------------------------------------------------------------------------
# Account index helpers (pure)
# ---------------------------------------------------------------------------

def _clean(value):
    return value if value is not None else ""


def _index_entry(account_id: str, acc: dict | None, summ: dict | None, cfg: dict | None) -> dict:
    acc, summ, cfg = acc or {}, summ or {}, cfg or {}
    config = {k: cfg[k] for k in CONFIG_FIELDS if k in cfg and k != "account_id"}
    customer = str(cfg.get("customer_name") or "").strip()
    if customer == account_id:
        customer = ""
    custom = str(cfg.get("custom_name") or "").strip()
    name = custom or str(acc.get("name") or "").strip() or customer or account_id
    counts = _counts(summ.get("counts"))
    worst = str(summ.get("worst_level") or "")
    if worst not in LEVEL_RANK:
        worst = next((lvl for lvl in LEVELS if counts[lvl] > 0), "no_data")
    regions_total = _int(summ.get("regions_total"))
    regions_complete = min(_int(summ.get("regions_complete")), regions_total) if regions_total else 0
    access = str(cfg.get("access_status") or "")
    if access and access != "ok":
        health = "access"
    elif worst in ("critical", "warning"):
        health = worst
    elif (worst == "watch" or regions_complete < regions_total
          or cfg.get("region_gap_status") in ("gap", "needs_role_update")):
        health = "attention"
    else:
        health = "ok"
    tenant_id = str(cfg.get("tenant_id") or "")
    return {
        "account_id": account_id,
        "name": name,
        "custom_name": custom,
        "customer_name": customer or account_id,
        "tenant_id": tenant_id,
        "tenant_name": str(cfg.get("tenant_custom_name") or "") or (f"Tenant {tenant_id}" if tenant_id else ""),
        "status": str(acc.get("status") or "active"),
        "am_mode": str(acc.get("am_mode") or ""),
        "created_at": _clean(acc.get("created_at")),
        "updated_at": _clean(acc.get("updated_at")),
        "tags": acc.get("tags") if isinstance(acc.get("tags"), dict) else {},
        "counts": counts,
        "worst_level": worst,
        "last_collected_at": _clean(summ.get("last_collected_at")),
        "regions_complete": regions_complete,
        "regions_total": regions_total,
        "problems": max(regions_total - regions_complete, 0),
        "has_summary": bool(summ),
        "health": health,
        "config": config,
    }


def filter_accounts(index: list[dict], *, q: str | None = None, status: str | None = None,
                    level: str | None = None) -> list[dict]:
    words = _words(q)
    out = []
    for e in index:
        if status and e["status"] != status:
            continue
        if level and e["worst_level"] != level:
            continue
        if not _matches(words, e["account_id"], e["name"], e["customer_name"], e["tenant_name"]):
            continue
        out.append(e)
    return out


def sort_accounts(rows: list[dict], sort: str = "attention") -> list[dict]:
    if sort == "id":
        return sorted(rows, key=lambda e: e["account_id"])
    if sort == "name":
        return sorted(rows, key=lambda e: (e["name"].lower(), e["account_id"]))
    return sorted(rows, key=lambda e: (HEALTH_RANK.get(e["health"], 9), e["name"].lower(), e["account_id"]))


def public_account(entry: dict) -> dict:
    """The fields an account list returns (no secrets, no raw config)."""
    cfg = entry.get("config", {})
    return {
        "account_id": entry["account_id"],
        "name": entry["name"],
        "customer_name": entry["customer_name"],
        "tenant_id": entry["tenant_id"],
        "tenant_name": entry["tenant_name"],
        "status": entry["status"],
        "am_mode": entry["am_mode"],
        "worst_level": entry["worst_level"],
        "counts": entry["counts"],
        "last_collected_at": entry["last_collected_at"],
        "regions_complete": entry["regions_complete"],
        "regions_total": entry["regions_total"],
        "health": entry["health"],
        "support_level": _clean(cfg.get("support_level")),
        "access_status": _clean(cfg.get("access_status")),
        "access_error": _clean(cfg.get("access_error")),
        "am_status": _clean(cfg.get("auto_management_status")),
        "am_mode_effective": _clean(cfg.get("am_mode_effective")),
        "region_gap_status": _clean(cfg.get("region_gap_status")),
        "custom_name": entry.get("custom_name", ""),
        "problems": entry.get("problems", 0),
        "last_checked": _clean(cfg.get("last_checked")),
        "enabled_regions": _region_list(cfg.get("enabled_regions")),
        "assessment": {k: _int(cfg.get("assessment_" + k)) for k in ASSESSMENT_KEYS},
    }


ASSESSMENT_KEYS = ("total", "managed_auto_adjust", "managed_notify_only", "unmanaged",
                   "unmanaged_in_use", "unmanaged_unused")


def _region_list(value) -> list[str]:
    """enabled_regions is stored as a comma string or a list/set; return sorted names."""
    if isinstance(value, str):
        parts = value.split(",")
    elif isinstance(value, (list, set, tuple, frozenset)):
        parts = list(value)
    else:
        return []
    return sorted({str(p).strip() for p in parts if str(p).strip()})
