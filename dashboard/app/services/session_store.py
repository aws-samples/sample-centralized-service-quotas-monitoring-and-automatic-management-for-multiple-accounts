"""Server-side dashboard sessions.

The browser cookie holds only a signed, random session ID. The Cognito
refresh token, the user's identity, Cognito groups and the expiry live in the
``Sessions`` table under ``session_id = sha256(id)`` (the raw ID is never
stored). That means:

- the cookie contains no readable refresh token;
- logout revokes the session server-side, so a copied cookie stops working;
- sessions have an absolute lifetime (``SESSION_MAX_AGE_SECONDS``, 12 h);
- nothing session-related is written to the account tables.

Rows carry ``expires_ttl`` (epoch seconds) so DynamoDB TTL removes them.

``db`` is duck-typed: ``put_item(table, item)``, ``get_item(table, key)`` and
``update_item(table, key, expr, values, names=None)``. ``SessionDB`` provides
it over the read model's DynamoDB resource (honours ``TABLE_SESSIONS``).
"""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import Any

TABLE = "Sessions"
SESSION_MAX_AGE_SECONDS = 12 * 3600


def _key(session_id: str) -> dict:
    return {"session_id": hashlib.sha256(session_id.encode()).hexdigest()}


def _groups(groups) -> list[str]:
    return sorted({str(g) for g in (groups or []) if str(g).strip()})


def create(db: Any, *, refresh_token: str, sub: str, email: str, access_expires_at: int,
           username: str = "", groups=None) -> str:
    """Store a new session and return its (secret) ID for the cookie."""
    session_id = secrets.token_urlsafe(32)
    now = int(time.time())
    db.put_item(TABLE, {
        **_key(session_id),
        "refresh_token": refresh_token or "",
        "sub": sub or "",
        "email": email or "",
        # Users created without an email (the deploy.sh admin) are audited
        # by Cognito username instead of "anonymous".
        "username": username or "",
        "groups": _groups(groups),
        "created_at": now,
        "access_expires_at": int(access_expires_at),
        "expires_at": now + SESSION_MAX_AGE_SECONDS,
        "expires_ttl": now + SESSION_MAX_AGE_SECONDS + 3600,
        "revoked": False,
    })
    return session_id


def get(db: Any, session_id: str) -> dict | None:
    """Return the live session record, or None if unknown, revoked or past its absolute expiry."""
    if not session_id:
        return None
    item = db.get_item(TABLE, _key(session_id))
    if not item or item.get("revoked") is True:
        return None
    if int(item.get("expires_at", 0)) <= int(time.time()):
        return None
    return item


def update_access(db: Any, session_id: str, item: dict, access_expires_at: int) -> None:
    """After an hourly refresh: new access expiry plus the identity and groups from the new ID token."""
    db.update_item(
        TABLE, _key(session_id),
        "SET access_expires_at = :a, #u = :u, email = :e, #g = :g",
        {":a": int(access_expires_at), ":u": item.get("username", "") or "",
         ":e": item.get("email", "") or "", ":g": _groups(item.get("groups"))},
        {"#u": "username", "#g": "groups"},
    )


def revoke(db: Any, session_id: str) -> dict | None:
    """Mark the session revoked and drop its refresh token. Returns the record as it was."""
    item = db.get_item(TABLE, _key(session_id)) if session_id else None
    if not item:
        return None
    db.update_item(TABLE, _key(session_id), "SET revoked = :t REMOVE refresh_token", {":t": True})
    return item


class SessionDB:
    """The session store's ``db`` over DynamoDB, using the read model's table names."""

    def __init__(self, resource, table_name):
        self._resource = resource
        self._table_name = table_name  # callable: logical name -> table name

    @classmethod
    def from_read_model(cls, model) -> "SessionDB":
        return cls(model._resource, model.table_name)

    def _table(self, logical: str):
        return self._resource.Table(self._table_name(logical))

    def put_item(self, table: str, item: dict) -> None:
        self._table(table).put_item(Item=item)

    def get_item(self, table: str, key: dict) -> dict | None:
        return self._table(table).get_item(Key=key, ConsistentRead=True).get("Item")

    def update_item(self, table: str, key: dict, expr: str, values: dict, names: dict | None = None) -> None:
        kwargs: dict[str, Any] = {"Key": key, "UpdateExpression": expr, "ExpressionAttributeValues": values}
        if names:
            kwargs["ExpressionAttributeNames"] = names
        self._table(table).update_item(**kwargs)
