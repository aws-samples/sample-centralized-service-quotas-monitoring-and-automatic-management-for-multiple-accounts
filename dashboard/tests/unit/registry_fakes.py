"""Test helpers: an in-memory account registry in place of the Accounts table.

``patch_registry`` replaces ``app.direct_accounts.list_public``,
``get_public``, ``registered_ids`` and ``get_entry`` with versions backed by
an account-map style dict (the shape the old ``DIRECT_ROLE_ACCOUNT_MAP`` used),
so the orchestrator, dispatcher and scope code read it exactly as they read
the table. ``patch_lambda_registry`` does the same for the Lambda handler's
GetItem and KMS decrypt.
"""
from __future__ import annotations

import json
from typing import Any

from app import direct_accounts
from app.direct_role_mapping import DirectRoleMappingError, validate_entry

PREFIX = "QuotaWarden-Direct-"


def _items(mapping: Any, statuses: dict[str, str] | None) -> dict[str, dict]:
    raw = json.loads(mapping) if isinstance(mapping, str) else dict(mapping or {})
    statuses = statuses or {}
    items = {}
    for account_id, entry in raw.items():
        item = {"account_id": account_id, "status": statuses.get(account_id, "active")}
        for key in ("role_arn", "name", "am_mode"):
            if entry.get(key) is not None:
                item[key] = entry[key]
        item["_external_id"] = entry.get("external_id", "")
        item["_external_id_prev"] = entry.get("external_id_prev", "")
        items[account_id] = item
    return items


def _public(item: dict) -> dict:
    return {k: v for k, v in item.items() if not k.startswith("_")}


def patch_registry(monkeypatch, mapping: Any, statuses: dict[str, str] | None = None,
                   prefix: str = PREFIX) -> dict[str, dict]:
    """Back ``app.direct_accounts`` with *mapping*; returns the items dict."""
    items = _items(mapping, statuses)

    def list_public(db, status="active"):
        return [_public(i) for i in items.values() if i["status"] == status]

    def get_public(db, account_id):
        item = items.get(account_id)
        return _public(item) if item and item["status"] in ("active", "paused") else None

    def registered_ids(db):
        return sorted(a for a, i in items.items() if i["status"] in ("active", "paused"))

    def get_entry(db, account_id, kms_client=None):
        item = items.get(account_id)
        if not item:
            raise DirectRoleMappingError(
                f"Account {account_id} is not registered in the account registry"
            )
        if item["status"] != "active":
            raise DirectRoleMappingError(
                f"Account {account_id} is not active in the account registry "
                f"(status {item['status']!r})"
            )
        entry = validate_entry(
            account_id, item.get("role_arn"), item["_external_id"], prefix,
            name=item.get("name"), am_mode=item.get("am_mode"),
        )
        if item["_external_id_prev"]:
            import dataclasses
            entry = dataclasses.replace(entry, external_id_prev=item["_external_id_prev"])
        return entry

    monkeypatch.setattr(direct_accounts, "list_public", list_public)
    monkeypatch.setattr(direct_accounts, "get_public", get_public)
    monkeypatch.setattr(direct_accounts, "registered_ids", registered_ids)
    monkeypatch.setattr(direct_accounts, "get_entry", get_entry)
    return items


def patch_lambda_registry(monkeypatch, handler_module, mapping: Any,
                          statuses: dict[str, str] | None = None) -> list[str]:
    """Back the Lambda handler's registry GetItem and KMS decrypt with *mapping*.

    Returns the list of account IDs read from the "table", in order.
    """
    items = _items(mapping, statuses)
    reads: list[str] = []

    def read_item(account_id):
        reads.append(account_id)
        item = items.get(account_id)
        if not item:
            return None
        out = _public(item)
        if item["_external_id"]:
            out["external_id_ct"] = "ct:" + item["_external_id"]
        if item["_external_id_prev"]:
            out["external_id_prev_ct"] = "ct:" + item["_external_id_prev"]
        return out

    def decrypt(account_id, ciphertext, label):
        return str(ciphertext)[3:]

    handler_module._registry_cache.clear()
    monkeypatch.setattr(handler_module, "_read_registry_item", read_item)
    monkeypatch.setattr(handler_module, "_decrypt_external_id", decrypt)
    return reads
