"""Config Rule Evaluator — pure functions for AM compliance evaluation.

Contains the evaluation logic that determines compliance status and
the display mapping for the dashboard UI. All functions are pure
(no side effects, no I/O) and can be tested with property-based tests.

Requirements: 2.2, 2.3, 2.4, 2.5, 5.2, 5.3, 5.4, 5.5
"""

from __future__ import annotations


def evaluate_am_compliance(
    am_status: str,
    am_mode: str,
    expected_mode: str,
    error: str | None = None,
) -> tuple[str, str]:
    """Evaluate AM compliance and return (compliance_type, annotation).

    Parameters
    ----------
    am_status:
        Current AM status: ``"ENABLED"``, ``"DISABLED"``, or error string.
    am_mode:
        Current AM mode: ``"NotifyAndAdjust"``, ``"NotifyOnly"``, etc.
    expected_mode:
        Expected AM mode from account configuration.
    error:
        Optional error string from the Service Quotas API.

    Returns
    -------
    tuple[str, str]
        ``(compliance_type, annotation)`` where compliance_type is
        ``"COMPLIANT"`` or ``"NON_COMPLIANT"``.
    """
    annotation = build_evaluation_annotation(
        am_status, am_mode, expected_mode, error
    )

    if error:
        # A read that failed or was denied proves
        # nothing either way. INSUFFICIENT_DATA is AWS Config's own value
        # for this; QuotaWarden shows it as "unknown".
        return ("INSUFFICIENT_DATA", f"Could not read AM status: {error}"[:255])
    if not expected_mode:
        # Observe mode (QuotaWarden leaves AM as the customer set it).
        state = f"{am_status} {am_mode}".strip() or "unknown"
        return ("NOT_APPLICABLE", f"Observe mode: AM is {state}; nothing enforced"[:255])

    if am_status.upper() == "DISABLED":
        return ("NON_COMPLIANT", annotation)

    if am_status.upper() == "ENABLED":
        if am_mode == expected_mode:
            return ("COMPLIANT", annotation)
        return ("NON_COMPLIANT", annotation)

    # Unknown status — treat as non-compliant
    return ("NON_COMPLIANT", annotation)


def build_evaluation_annotation(
    am_status: str,
    am_mode: str,
    expected_mode: str,
    error: str | None = None,
) -> str:
    """Build the annotation string for a compliance evaluation.

    - Error → ``"Error: {error}"``
    - AM disabled → ``"Automatic Management is disabled"``
    - AM enabled + mode matches → ``"AM enabled in {mode} mode"``
    - AM enabled + mode mismatch →
      ``"AM mode is {am_mode}, expected {expected_mode}"``
    """
    if error:
        return f"Error: {error}"

    if am_status.upper() == "DISABLED":
        return "Automatic Management is disabled"

    if am_status.upper() == "ENABLED":
        if am_mode == expected_mode:
            return f"AM enabled in {am_mode} mode"
        return f"AM mode is {am_mode}, expected {expected_mode}"

    return f"Unknown AM status: {am_status}"


def get_compliance_display(
    config_rule_compliance: str,
    deployment_status: str,
) -> tuple[str, str, str]:
    """Return ``(label, badge_class, icon)`` for compliance display.

    - ``deployment_status == "read_only"`` →
      ``("Read Only", "badge-grey", "fa-lock")``
    - ``"compliant"`` →
      ``("Compliant", "badge-green", "fa-check-circle")``
    - ``"non_compliant"`` →
      ``("Non-Compliant", "badge-red", "fa-exclamation-triangle")``
    - ``"not_applicable"`` or anything else →
      ``("N/A", "badge-grey", "")``

    The ``deployment_status == "read_only"`` check takes precedence.
    """
    if deployment_status == "read_only":
        return ("Read Only", "badge-grey", "fa-lock")

    mapping: dict[str, tuple[str, str, str]] = {
        "compliant": ("Compliant", "badge-green", "fa-check-circle"),
        "non_compliant": (
            "Non-Compliant",
            "badge-red",
            "fa-exclamation-triangle",
        ),
        "not_applicable": ("N/A", "badge-grey", ""),
    }
    return mapping.get(config_rule_compliance, ("N/A", "badge-grey", ""))
