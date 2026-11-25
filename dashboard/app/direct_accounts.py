"""Account registry: the ``Accounts`` DynamoDB table.

One item per monitored account (pk ``account_id``):

- public fields: ``role_arn``, ``name``, ``am_mode``, ``created_at``,
  ``updated_at``, ``tags``, plus ``status`` (active | paused | removed).
  The ``ByStatus`` index (pk ``status``, sk ``account_id``) projects only
  these, so readers of the index never see an ExternalId.
- secret fields (base table only): ``external_id_ct`` and, during a
  two-phase rotation, ``external_id_prev_ct`` and ``rotation_started_at``.
  Each is base64 KMS ciphertext under the stack's ExternalId key
  (``alias/<stack>-externalid``) with the encryption context
  ``{"qw_stack": <stack>, "account_id": <id>}``.

Fail closed: :func:`get_entry` returns credentials only for an ``active``
item whose role ARN passes :func:`validate_entry` and whose ciphertext
decrypts. Error messages name the account, never the ExternalId.
"""
from __future__ import annotations

import base64
import dataclasses
import threading
import time
from collections.abc import Callable
from typing import Any

from boto3.dynamodb.conditions import Key

from app.config import Config
from app.direct_role_mapping import (
    DirectRoleEntry,
    DirectRoleMappingError,
    validate_entry,
)

TABLE = "Accounts"
INDEX = "ByStatus"
PUBLIC_FIELDS = ("role_arn", "name", "am_mode", "created_at", "updated_at", "tags")
SECRET_FIELDS = ("external_id_ct", "external_id_prev_ct", "rotation_started_at")
ENCRYPTION_CONTEXT_KEYS = ("qw_stack", "account_id")
STATUS_ACTIVE = "active"
STATUS_PAUSED = "paused"
STATUS_REMOVED = "removed"
REGISTERED_STATUSES = (STATUS_ACTIVE, STATUS_PAUSED)


def key_alias(stack: str) -> str:
    return f"alias/{stack}-externalid"


def encryption_context(stack: str, account_id: str) -> dict[str, str]:
    return {"qw_stack": stack, "account_id": account_id}


def _public(item: dict) -> dict:
    """Only account_id, status and the public fields of an item."""
    return {
        k: item[k]
        for k in ("account_id", "status", *PUBLIC_FIELDS)
        if k in item
    }


def list_public(db, status: str = STATUS_ACTIVE) -> list[dict]:
    """Public fields of every account with *status* (ByStatus index)."""
    items: list[dict] = []
    start = None
    while True:
        page, start = db.query_page(
            TABLE, Key("status").eq(status), index_name=INDEX, start_key=start
        )
        items.extend(_public(i) for i in page)
        if not start:
            return items


def get_public(db, account_id: str) -> dict | None:
    """Public fields of a registered (active or paused) account, else None."""
    for status in REGISTERED_STATUSES:
        page, _ = db.query_page(
            TABLE,
            Key("status").eq(status) & Key("account_id").eq(account_id),
            index_name=INDEX,
        )
        if page:
            return _public(page[0])
    return None


def registered_ids(db) -> list[str]:
    """Sorted IDs of the active and paused accounts."""
    return sorted(
        {i["account_id"] for status in REGISTERED_STATUSES for i in list_public(db, status)}
    )


def encrypt_external_id(kms_client, stack: str, account_id: str, value: str) -> str:
    """Encrypt an ExternalId for *account_id*; returns base64 ciphertext."""
    resp = kms_client.encrypt(
        KeyId=key_alias(stack),
        Plaintext=value.encode("utf-8"),
        EncryptionContext=encryption_context(stack, account_id),
    )
    return base64.b64encode(resp["CiphertextBlob"]).decode("ascii")


def _decrypt(kms_client, account_id: str, ciphertext: Any, label: str) -> str:
    try:
        resp = kms_client.decrypt(
            CiphertextBlob=base64.b64decode(str(ciphertext), validate=True),
            EncryptionContext=encryption_context(Config.STACK_NAME, account_id),
            KeyId=Config.EXTERNAL_ID_KEY_ALIAS,
        )
        return resp["Plaintext"].decode("utf-8")
    except Exception as exc:  # noqa: BLE001 - any failure closes the account
        raise DirectRoleMappingError(
            f"Could not decrypt the {label} for account {account_id} "
            f"({type(exc).__name__})"
        ) from None


def get_entry(db, account_id: str, kms_client=None) -> DirectRoleEntry:
    """Validated, decrypted entry for an active account (base table read).

    Raises DirectRoleMappingError when the account is not registered, not
    active, invalid, or its ExternalId cannot be decrypted.
    """
    try:
        item = db.get_item(TABLE, {"account_id": account_id})
    except Exception as exc:  # noqa: BLE001
        raise DirectRoleMappingError(
            f"Could not read the account registry for account {account_id} "
            f"({type(exc).__name__})"
        ) from None
    if not item:
        raise DirectRoleMappingError(
            f"Account {account_id} is not registered in the account registry"
        )
    status = item.get("status")
    if status != STATUS_ACTIVE:
        raise DirectRoleMappingError(
            f"Account {account_id} is not active in the account registry "
            f"(status {status!r})"
        )
    if not item.get("external_id_ct"):
        raise DirectRoleMappingError(
            f"Account {account_id} has no ExternalId in the account registry"
        )
    if kms_client is None:
        import boto3

        kms_client = boto3.client("kms", region_name=Config.AWS_REGION)
    external_id = _decrypt(kms_client, account_id, item["external_id_ct"], "ExternalId")
    entry = validate_entry(
        account_id,
        item.get("role_arn"),
        external_id,
        Config.DIRECT_ROLE_NAME_PREFIX,
        name=item.get("name"),
        am_mode=item.get("am_mode"),
    )
    if item.get("external_id_prev_ct"):
        previous = _decrypt(
            kms_client, account_id, item["external_id_prev_ct"], "previous ExternalId"
        )
        entry = dataclasses.replace(entry, external_id_prev=previous.strip())
    return entry


class RegistryCache:
    """Thread-safe cache of public registry items, keyed by account ID.

    The whole map is reloaded after *ttl* seconds. A lookup that misses
    reloads early, at most once every *miss_refresh* seconds, so a newly
    registered account is seen within about *miss_refresh* seconds without
    a registry read per lookup.
    """

    def __init__(
        self,
        db,
        ttl: float = 300,
        miss_refresh: float = 30,
        loader: Callable[[Any], dict[str, dict]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._db = db
        self._ttl = ttl
        self._miss_refresh = miss_refresh
        self._loader = loader or (
            lambda d: {i["account_id"]: i for i in list_public(d, STATUS_ACTIVE)}
        )
        self._clock = clock
        self._lock = threading.Lock()
        self._items: dict[str, dict] = {}
        self._loaded_at: float | None = None

    def _reload(self, now: float) -> None:
        self._items = dict(self._loader(self._db))
        self._loaded_at = now

    def get(self, account_id: str) -> dict | None:
        with self._lock:
            now = self._clock()
            if self._loaded_at is None or now - self._loaded_at >= self._ttl:
                self._reload(now)
            elif account_id not in self._items and now - self._loaded_at >= self._miss_refresh:
                self._reload(now)
            return self._items.get(account_id)

    def __contains__(self, account_id: str) -> bool:
        return self.get(account_id) is not None

    def ids(self) -> list[str]:
        with self._lock:
            now = self._clock()
            if self._loaded_at is None or now - self._loaded_at >= self._ttl:
                self._reload(now)
            return sorted(self._items)

    def invalidate(self) -> None:
        with self._lock:
            self._loaded_at = None
