"""Bounded number of CSV exports running at once.

A streamed export holds one web Lambda instance for up to the export budget
(QW_EXPORT_DEADLINE_SECONDS, 840 s), also after the client has gone: under
Lambda response streaming the function keeps running when the connection
closes. Without a bound, a few hundred abandoned export requests would use
up the web function's reserved concurrency and every other request would get
HTTP 500 from API Gateway.

Two limits, both leases in QuotaWardenAccountConfig (the "_" prefix keeps the
rows out of every account scan):

* ``_export_user#<user>#<n>``: ``per_user`` slots per signed-in user (1 by
  default; API key callers share the user ``api-key``);
* ``_export_slot#<n>``: ``max_total`` slots for the whole deployment.

A slot is taken with a conditional UpdateItem (free, or its lease expired)
and given back when the response closes. A lease expires on its own after
``lease_seconds`` (export budget + 60 s, past the Lambda timeout), so an
instance that dies mid-export cannot keep a slot. ``expires_ttl`` lets
DynamoDB TTL delete idle rows.
"""
from __future__ import annotations

import hashlib
import logging
import random
import time
import uuid
from typing import Any, Callable

from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)

TABLE = "QuotaWardenAccountConfig"
DEFAULT_MAX_TOTAL = 10
DEFAULT_PER_USER = 1
MAX_SLOTS = 100
RETRY_AFTER_SECONDS = 30


class ExportLease:
    """Slots held by one export. ``release`` is idempotent."""

    def __init__(self, limiter: "ExportLimiter", keys: list[str], owner: str):
        self._limiter = limiter
        self.keys = keys
        self.owner = owner
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        for key in self.keys:
            self._limiter._free(key, self.owner)


class ExportLimiter:
    def __init__(self, table: Any, *, max_total: int = DEFAULT_MAX_TOTAL,
                 per_user: int = DEFAULT_PER_USER, lease_seconds: float = 900.0,
                 clock: Callable[[], float] = time.time):
        self._table = table
        self.max_total = min(max(int(max_total), 1), MAX_SLOTS)
        self.per_user = min(max(int(per_user), 1), self.max_total)
        self.lease_seconds = max(float(lease_seconds), 1.0)
        self._clock = clock

    @staticmethod
    def user_key(user: str) -> str:
        # A hash, so no email or user name is stored in the row key.
        return hashlib.sha256((user or "anonymous").encode()).hexdigest()[:32]

    def acquire(self, user: str) -> tuple[ExportLease | None, str]:
        """Take a per-user slot and a global slot.

        Returns ``(lease, "")`` or ``(None, reason)`` with reason ``user``
        (this user already runs ``per_user`` exports) or ``busy`` (the
        deployment runs ``max_total``). A DynamoDB error raises
        ``ReadFailed`` (503 with Retry-After): fail closed.
        """
        owner = uuid.uuid4().hex
        lease = ExportLease(self, [], owner)
        user_slots = [f"_export_user#{self.user_key(user)}#{n}" for n in range(self.per_user)]
        try:
            got = self._claim_one(user_slots, owner)
            if got is None:
                return None, "user"
            lease.keys.append(got)
            slots = [f"_export_slot#{n}" for n in range(self.max_total)]
            random.shuffle(slots)  # spreads writes over the slot rows (not a security use)
            got = self._claim_one(slots, owner)
            if got is None:
                lease.release()
                return None, "busy"
            lease.keys.append(got)
            return lease, ""
        except BaseException:
            lease.release()
            raise

    def _claim_one(self, keys: list[str], owner: str) -> str | None:
        from app.read_model import ReadFailed
        now = self._clock()
        for key in keys:
            try:
                self._table.update_item(
                    Key={"account_id": key},
                    UpdateExpression="SET lease_owner = :o, lease_expires_at = :exp, expires_ttl = :ttl",
                    ConditionExpression="attribute_not_exists(lease_expires_at) OR lease_expires_at < :now",
                    ExpressionAttributeValues={
                        ":o": owner,
                        ":exp": int(now + self.lease_seconds),
                        ":ttl": int(now + self.lease_seconds + 86400),
                        ":now": int(now),
                    },
                )
                return key
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code")
                if code == "ConditionalCheckFailedException":
                    continue
                raise ReadFailed("export_limiter", str(code or exc.__class__.__name__)) from exc
            except BotoCoreError as exc:
                raise ReadFailed("export_limiter", exc.__class__.__name__) from exc
        return None

    def _free(self, key: str, owner: str) -> None:
        try:
            self._table.update_item(
                Key={"account_id": key},
                UpdateExpression="SET lease_expires_at = :zero",
                ConditionExpression="lease_owner = :o",
                ExpressionAttributeValues={":o": owner, ":zero": 0},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return  # expired and taken by another export
            logger.warning("QW_EXPORT_SLOT_RELEASE_FAILED key=%s; it expires on its own", key, exc_info=True)
        except BotoCoreError:
            logger.warning("QW_EXPORT_SLOT_RELEASE_FAILED key=%s; it expires on its own", key, exc_info=True)
