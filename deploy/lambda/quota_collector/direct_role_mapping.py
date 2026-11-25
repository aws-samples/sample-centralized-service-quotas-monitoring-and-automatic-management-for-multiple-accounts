"""Fail-closed registry for direct cross-account onboarding.

Each customer account creates a plain cross-account IAM role that trusts the
QuotaWarden central account (gated by a mandatory ExternalId), and QuotaWarden
assumes it directly via STS.

Every item of the account registry (the ``Accounts`` table) is checked with
``validate_entry``: a 12-digit account ID, the role ARN we will assume and
the ExternalId we must present.

``name`` (display name) and ``am_mode`` (observe | notify_only |
notify_and_adjust, aliases accepted) are optional. They never invalidate an
entry: a blank or non-string ``name`` and an unrecognised ``am_mode`` are
treated as unset (the deployment mode applies). The onboarding scripts reject
such values before writing.

Fail-closed rules:
- Account IDs must be 12-digit AWS account IDs.
- ``role_arn`` must be a valid IAM role ARN whose role name starts with the
  configured prefix (default ``QuotaWarden-Direct-``) so the assumable surface
  is constrained and the IAM ``Resource`` can be scoped.
- ``external_id`` must be present and non-empty — ExternalId is mandatory for
  confused-deputy protection. An entry without it is invalid.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# Default role-name prefix guardrail. Overridable by the caller (config) so a
# deployment can tighten/rename it, but never empty.
DEFAULT_DIRECT_ROLE_NAME_PREFIX = "QuotaWarden-Direct-"

# Per-account Automatic Management mode accepted in the account registry.
ACCEPTED_AM_MODES = ("observe", "notify_only", "notify_and_adjust")
AM_MODE_VALUES = {
    "notifyandadjust": "notify_and_adjust",
    "notify_and_adjust": "notify_and_adjust",
    "notifyonly": "notify_only",
    "notify_only": "notify_only",
    "observe": "observe",
    "unchanged": "observe",
    "leaveunchanged": "observe",
    "leave_unchanged": "observe",
    "none": "observe",
}


def normalize_am_mode(value: Any) -> str:
    """Registry am_mode value -> observe / notify_only / notify_and_adjust, or ''."""
    key = str(value or "").strip().lower().replace("-", "").replace(" ", "")
    return AM_MODE_VALUES.get(key, AM_MODE_VALUES.get(key.replace("_", ""), ""))


def _entry_name(value: Any) -> str:
    """Optional display name: a non-empty string, at most 100 characters."""
    if not isinstance(value, str):
        return ""
    return value.strip()[:100]
class DirectRoleMappingError(ValueError):
    """Raised when the direct-role account mapping is unsafe to use."""


_ACCOUNT_ID = re.compile(r"^[0-9]{12}$")
# IAM role ARN, partition-agnostic. Captures the role name (after role/ or any
# path) so we can enforce the name prefix guardrail.
#   arn:aws:iam::123456789012:role/QuotaWarden-Direct-Collector
#   arn:aws:iam::123456789012:role/some/path/QuotaWarden-Direct-Collector
_ROLE_ARN = re.compile(
    r"^arn:[a-z0-9-]+:iam::(?P<account>[0-9]{12}):role/(?:[\w+=,.@-]+/)*"
    r"(?P<role_name>[\w+=,.@-]+)$"
)


@dataclass(frozen=True)
class DirectRoleEntry:
    """One customer account's direct-assume registration."""

    account_id: str
    role_arn: str
    external_id: str
    role_name: str
    name: str = ""
    am_mode: str = ""
    # Registry rotation: the previous ExternalId, tried when the current one
    # is refused (two-phase rotation). Empty outside a rotation.
    external_id_prev: str = ""


def _prefix_tuple(role_name_prefix: str | tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Comma-separated prefixes (or a sequence) -> non-empty tuple."""
    raw = role_name_prefix.split(",") if isinstance(role_name_prefix, str) else (role_name_prefix or ())
    return tuple(
        str(p).strip() for p in raw if str(p).strip()
    ) or (DEFAULT_DIRECT_ROLE_NAME_PREFIX,)


def validate_entry(
    account_id: Any,
    role_arn: Any,
    external_id: Any,
    prefixes: str | tuple[str, ...] | list[str] = DEFAULT_DIRECT_ROLE_NAME_PREFIX,
    name: Any = "",
    am_mode: Any = "",
) -> DirectRoleEntry:
    """Validate one account registration and return its entry.

    Fail-closed: a non 12-digit account, a missing or malformed role ARN, an
    ARN in another account, a role name without an accepted prefix or a
    missing ExternalId raises DirectRoleMappingError. Messages name the
    account, never the ExternalId.
    """
    prefixes = _prefix_tuple(prefixes)
    if not isinstance(account_id, str) or not _ACCOUNT_ID.fullmatch(account_id):
        raise DirectRoleMappingError("Account IDs must be 12-digit AWS account IDs")
    if not isinstance(role_arn, str) or not role_arn.strip():
        raise DirectRoleMappingError(
            f"Account entry for {account_id} is missing role_arn"
        )
    role_arn = role_arn.strip()
    match = _ROLE_ARN.fullmatch(role_arn)
    if not match:
        raise DirectRoleMappingError(
            f"Direct role ARN for account {account_id} is malformed"
        )
    # The role must belong to the account it is registered under.
    if match.group("account") != account_id:
        raise DirectRoleMappingError(
            f"Direct role ARN for account {account_id} belongs to a "
            "different account"
        )
    role_name = match.group("role_name")
    if not role_name.startswith(prefixes):
        raise DirectRoleMappingError(
            f"Direct role for account {account_id} must have a name starting "
            f"with one of {list(prefixes)!r} (got {role_name!r})"
        )

    # ExternalId is mandatory — no confused-deputy-exposed entries.
    if not isinstance(external_id, str) or not external_id.strip():
        raise DirectRoleMappingError(
            f"Account entry for {account_id} is missing a "
            "non-empty external_id (ExternalId is mandatory)"
        )

    return DirectRoleEntry(
        account_id=account_id,
        role_arn=role_arn,
        external_id=external_id.strip(),
        role_name=role_name,
        name=_entry_name(name),
        am_mode=normalize_am_mode(am_mode),
    )
