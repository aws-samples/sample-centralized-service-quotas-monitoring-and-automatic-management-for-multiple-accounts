"""Property test for Support Level Classification.

Feature: service-quota-dashboard, Property 1: Support Level Classification

For any list of AWS severity level objects, ``classify_severity_levels``
shall return ``"enterprise"`` if and only if at least one severity level
has code ``"critical"``, and ``"business"`` otherwise.  The function must
be total — it must return a valid classification for any input list
(including empty).

**Validates: Requirements 2.3, 2.4**
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.support_level_detector import SupportLevelDetector

# --- Strategies -----------------------------------------------------------

# Known AWS severity level codes (non-critical)
_NON_CRITICAL_CODES = ["low", "normal", "high", "urgent"]

_severity_level = st.fixed_dictionaries(
    {"code": st.text(min_size=1, max_size=20)},
    optional={"name": st.text(min_size=0, max_size=50)},
)

_severity_list = st.lists(_severity_level, min_size=0, max_size=15)


# --- Property test --------------------------------------------------------

@settings(max_examples=100)
@given(severity_levels=_severity_list)
def test_classify_severity_levels_enterprise_iff_critical(
    severity_levels: list[dict],
) -> None:
    """classify_severity_levels returns 'enterprise' iff any level has code 'critical'."""
    result = SupportLevelDetector.classify_severity_levels(severity_levels)

    has_critical = any(level.get("code") == "critical" for level in severity_levels)

    if has_critical:
        assert result == "enterprise", (
            f"Expected 'enterprise' when 'critical' is present, got '{result}'"
        )
    else:
        assert result == "business", (
            f"Expected 'business' when no 'critical' present, got '{result}'"
        )

    # The function must always return a valid classification
    assert result in {"basic", "business", "enterprise"}
