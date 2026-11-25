"""Unit tests for SupportLevelDetector.

Requirements: 2.1, 2.2, 2.3, 2.4
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from app.services.support_level_detector import SupportLevelDetector


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_session(severity_levels: list[dict] | None = None, error: ClientError | None = None) -> MagicMock:
    """Create a mock boto3.Session whose support client behaves as specified."""
    session = MagicMock()
    support_client = MagicMock()
    session.client.return_value = support_client

    if error is not None:
        support_client.describe_severity_levels.side_effect = error
    else:
        support_client.describe_severity_levels.return_value = {
            "severityLevels": severity_levels or []
        }
    return session


def _subscription_required_error() -> ClientError:
    return ClientError(
        {"Error": {"Code": "SubscriptionRequiredException", "Message": "Subscription required"}},
        "DescribeSeverityLevels",
    )


def _generic_client_error() -> ClientError:
    return ClientError(
        {"Error": {"Code": "InternalServerError", "Message": "Something went wrong"}},
        "DescribeSeverityLevels",
    )


# ---------------------------------------------------------------------------
# Tests — detect_support_level
# ---------------------------------------------------------------------------

class TestDetectSupportLevel:
    """Tests for SupportLevelDetector.detect_support_level."""

    def test_subscription_required_returns_basic(self) -> None:
        """SubscriptionRequiredException → 'basic'."""
        session = _make_session(error=_subscription_required_error())
        detector = SupportLevelDetector()
        assert detector.detect_support_level(session) == "basic"

    def test_severity_with_critical_returns_enterprise(self) -> None:
        """Severity levels including 'critical' → 'enterprise'."""
        levels = [
            {"code": "low", "name": "Low"},
            {"code": "normal", "name": "Normal"},
            {"code": "high", "name": "High"},
            {"code": "urgent", "name": "Urgent"},
            {"code": "critical", "name": "Critical"},
        ]
        session = _make_session(severity_levels=levels)
        detector = SupportLevelDetector()
        assert detector.detect_support_level(session) == "enterprise"

    def test_severity_without_critical_returns_business(self) -> None:
        """Severity levels without 'critical' → 'business'."""
        levels = [
            {"code": "low", "name": "Low"},
            {"code": "normal", "name": "Normal"},
            {"code": "high", "name": "High"},
            {"code": "urgent", "name": "Urgent"},
        ]
        session = _make_session(severity_levels=levels)
        detector = SupportLevelDetector()
        assert detector.detect_support_level(session) == "business"

    def test_generic_client_error_is_unknown(self) -> None:
        """A failed read is 'unknown', not 'business'."""
        session = _make_session(error=_generic_client_error())
        detector = SupportLevelDetector()
        assert detector.detect_support_level(session) == "unknown"

    def test_empty_severity_levels_returns_business(self) -> None:
        """Empty severity levels list → 'business'."""
        session = _make_session(severity_levels=[])
        detector = SupportLevelDetector()
        assert detector.detect_support_level(session) == "business"


# ---------------------------------------------------------------------------
# Tests — classify_severity_levels (static / pure)
# ---------------------------------------------------------------------------

class TestClassifySeverityLevels:
    """Tests for SupportLevelDetector.classify_severity_levels."""

    def test_empty_list_returns_business(self) -> None:
        assert SupportLevelDetector.classify_severity_levels([]) == "business"

    def test_critical_present_returns_enterprise(self) -> None:
        levels = [{"code": "low"}, {"code": "critical"}]
        assert SupportLevelDetector.classify_severity_levels(levels) == "enterprise"

    def test_no_critical_returns_business(self) -> None:
        levels = [{"code": "low"}, {"code": "normal"}, {"code": "high"}, {"code": "urgent"}]
        assert SupportLevelDetector.classify_severity_levels(levels) == "business"

    def test_only_critical_returns_enterprise(self) -> None:
        levels = [{"code": "critical"}]
        assert SupportLevelDetector.classify_severity_levels(levels) == "enterprise"
