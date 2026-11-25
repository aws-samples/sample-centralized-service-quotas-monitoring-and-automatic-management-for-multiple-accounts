"""Property test for Determine Path Status Mapping.

Feature: service-quota-dashboard, Property 16: Determine Path Status Mapping

For any valid event_status string and event_type_code string,
``determine_path_status`` shall return:
- ``"happy_path_resolved"`` when event_status is ``"closed"``
- ``"happy_path_in_progress"`` when event_status is ``"open"`` and
  type_code is ``APPROACHING_THRESHOLD`` or ``THRESHOLD_BREACH``

The function must be deterministic — same inputs always produce same output.

**Validates: Requirements 5.1, 5.2**
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.happy_path_processor import HappyPathProcessor

# --- Strategies -----------------------------------------------------------

_HAPPY_TYPE_CODES = [
    "AWS_SERVICEQUOTAS_APPROACHING_THRESHOLD",
    "AWS_SERVICEQUOTAS_THRESHOLD_BREACH",
]

_event_status = st.sampled_from(["open", "closed"])
_event_type_code = st.sampled_from(_HAPPY_TYPE_CODES)


# --- Property test --------------------------------------------------------

@settings(max_examples=100)
@given(event_status=_event_status, event_type_code=_event_type_code)
def test_determine_path_status_mapping(
    event_status: str,
    event_type_code: str,
) -> None:
    """determine_path_status maps event_status + type_code to the correct path_status."""
    result = HappyPathProcessor.determine_path_status(event_status, event_type_code)

    if event_status == "closed":
        assert result == "happy_path_resolved", (
            f"Expected 'happy_path_resolved' for closed event, got '{result}'"
        )
    elif event_status == "open" and event_type_code in _HAPPY_TYPE_CODES:
        assert result == "happy_path_in_progress", (
            f"Expected 'happy_path_in_progress' for open + {event_type_code}, got '{result}'"
        )

    # The function must always return a valid happy-path status
    assert result in {"happy_path_in_progress", "happy_path_resolved"}


@settings(max_examples=100)
@given(event_status=_event_status, event_type_code=_event_type_code)
def test_determine_path_status_is_deterministic(
    event_status: str,
    event_type_code: str,
) -> None:
    """Same inputs always produce the same output (determinism)."""
    result1 = HappyPathProcessor.determine_path_status(event_status, event_type_code)
    result2 = HappyPathProcessor.determine_path_status(event_status, event_type_code)
    assert result1 == result2, "determine_path_status is not deterministic"
