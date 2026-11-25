"""What QuotaWarden may change in a customer's Automatic Management.

Two deployment-level controls, read from the environment on every call so a
redeploy (or a test) can change them without a restart of anything else:

``QUOTAWARDEN_MODE``
    ``observe`` (default for new installs)
        Never call Start/StopAutoManagement. Record current state and what
        QuotaWarden *would* have done.
    ``notify_only``
        Enable AM in NotifyOnly mode where it is not configured yet.
    ``notify_and_adjust``
        Enable AM in NotifyAndAdjust mode where it is not configured yet. The
        partner chooses this explicitly, after the customer has opted in.

``QUOTAWARDEN_PAUSED``
    Kill switch. ``true`` blocks every Start/StopAutoManagement call,
    by QuotaWarden or manual, regardless of the mode.

AM that a customer turns off is never turned back on unless the
partner set ``enforce`` explicitly for that account and region. Otherwise
QuotaWarden records it and raises an alert.
"""

from __future__ import annotations

import os

MODE_OBSERVE = "observe"
MODE_NOTIFY_ONLY = "notify_only"
MODE_NOTIFY_AND_ADJUST = "notify_and_adjust"
VALID_MODES = (MODE_OBSERVE, MODE_NOTIFY_ONLY, MODE_NOTIFY_AND_ADJUST)

OPT_IN_NOTIFY_ONLY = "NotifyOnly"
OPT_IN_NOTIFY_AND_ADJUST = "NotifyAndAdjust"


def deployment_mode() -> str:
    """Return the configured mode. Anything unknown is treated as ``observe``."""
    mode = os.getenv("QUOTAWARDEN_MODE", MODE_OBSERVE).strip().lower().replace("-", "_")
    return mode if mode in VALID_MODES else MODE_OBSERVE


def is_paused() -> bool:
    return os.getenv("QUOTAWARDEN_PAUSED", "false").strip().lower() in ("1", "true", "yes", "on")


def normalize_mode(value: str | None) -> str:
    """observe / notify_only / notify_and_adjust, or '' when not recognised."""
    v = str(value or "").strip().lower().replace("-", "_")
    return v if v in VALID_MODES else ""


def effective_mode(override: str | None = None) -> str:
    """Per-account am_mode from the direct account map wins over
    QUOTAWARDEN_MODE (the deployment mode)."""
    return normalize_mode(override) or deployment_mode()


def auto_changes_blocked(mode: str | None = None) -> str | None:
    """Reason QuotaWarden's own AM changes are not allowed right now, or None."""
    if is_paused():
        return "QuotaWarden is paused (QUOTAWARDEN_PAUSED)"
    if normalize_mode(mode):
        if normalize_mode(mode) == MODE_OBSERVE:
            return "QuotaWarden leaves AM unchanged for this customer (am_mode=observe in the account registry)"
        return None
    if deployment_mode() == MODE_OBSERVE:
        return "QuotaWarden is in observe mode (QUOTAWARDEN_MODE=observe)"
    return None


def expected_opt_in_type(mode: str | None = None) -> str:
    """OptInType the compliance check expects, or '' in observe mode."""
    mode = normalize_mode(mode) or deployment_mode()
    if mode == MODE_NOTIFY_AND_ADJUST:
        return OPT_IN_NOTIFY_AND_ADJUST
    if mode == MODE_NOTIFY_ONLY:
        return OPT_IN_NOTIFY_ONLY
    return ""


def manual_changes_blocked() -> str | None:
    """Reason a manual Enable/Disable AM action is not allowed, or None.

    Only the kill switch blocks manual actions; observe mode still lets a
    partner engineer act on one account deliberately.
    """
    if is_paused():
        return "QuotaWarden is paused (QUOTAWARDEN_PAUSED); AM changes are blocked"
    return None


def default_opt_in_type(mode: str | None = None) -> str:
    """OptInType for a region that has no stored desired mode."""
    if (normalize_mode(mode) or deployment_mode()) == MODE_NOTIFY_AND_ADJUST:
        return OPT_IN_NOTIFY_AND_ADJUST
    return OPT_IN_NOTIFY_ONLY


def opt_in_type_for(desired_mode: str | None, mode: str | None = None) -> str:
    """Map a stored desired mode to the API OptInType; fall back to the deployment default."""
    value = (desired_mode or "").lower()
    if "notifyandadjust" in value or "auto_adjust" in value or "notify_and_adjust" in value:
        return OPT_IN_NOTIFY_AND_ADJUST
    if "notifyonly" in value or "notify_only" in value:
        return OPT_IN_NOTIFY_ONLY
    return default_opt_in_type(mode)


def mode_label(opt_in_type: str) -> str:
    """Label stored in DynamoDB for an OptInType (the stored labels are stable)."""
    return "notify_and_auto_adjust" if opt_in_type == OPT_IN_NOTIFY_AND_ADJUST else "notifyonly"


def enforce_is_explicit(region_config: dict | None) -> bool:
    """True only when the partner explicitly set enforce=True for this region."""
    return (region_config or {}).get("enforce") is True
