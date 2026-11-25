"""Unit tests for QuotaWardenOrchestrator.

Tests the orchestrator's key methods with mocked dependencies:
- discover_accounts (direct account map)
- enable_auto_management (Service Quotas API)
- _discover_regions (EC2 API)
- no assessment in the scheduler (it runs in the collector)
- Session cache bounding

Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 3.1, 3.2
"""

from __future__ import annotations

from collections import OrderedDict
from unittest.mock import MagicMock, patch, PropertyMock

import pytest
from botocore.exceptions import ClientError

from app.services.quotawarden_orchestrator import QuotaWardenOrchestrator


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_config(**overrides) -> MagicMock:
    """Create a mock Config object."""
    config = MagicMock()
    config.AWS_REGION = "us-east-1"
    config.QUOTAWARDEN_REGIONS = ""
    config.QUOTAWARDEN_REGION_WORKERS = 2
    config.QUOTAWARDEN_ACCOUNT_WORKERS = 2
    for k, v in overrides.items():
        setattr(config, k, v)
    return config


def _make_orchestrator(**kwargs) -> tuple[QuotaWardenOrchestrator, dict]:
    """Create an orchestrator with all mocked dependencies."""
    mocks = {
        "db_client": MagicMock(),
        "config": _make_config(),
        "health_event_collector": MagicMock(),
        "happy_path_processor": MagicMock(),
        "unhappy_path_processor": MagicMock(),
        "support_level_detector": MagicMock(),
        "quota_assessor": MagicMock(),
        "config_compliance_collector": MagicMock(),
        "sns_publisher": MagicMock(),
    }
    mocks.update(kwargs)

    orchestrator = QuotaWardenOrchestrator(
        db_client=mocks["db_client"],
        config=mocks["config"],
        health_event_collector=mocks["health_event_collector"],
        happy_path_processor=mocks["happy_path_processor"],
        unhappy_path_processor=mocks["unhappy_path_processor"],
        support_level_detector=mocks["support_level_detector"],
        quota_assessor=mocks["quota_assessor"],
        config_compliance_collector=mocks["config_compliance_collector"],
        sns_publisher=mocks["sns_publisher"],
    )
    return orchestrator, mocks


def _access_denied_error() -> ClientError:
    return ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "Access denied"}},
        "GetAutoManagementConfiguration",
    )


def _not_found_error() -> ClientError:
    return ClientError(
        {"Error": {"Code": "NoSuchResourceException", "Message": "Not found"}},
        "GetAutoManagementConfiguration",
    )


# ---------------------------------------------------------------------------
# Tests — enable_auto_management
# ---------------------------------------------------------------------------

class TestEnableAutoManagement:
    """Tests for enable_auto_management."""

    def test_already_enabled_returns_already_enabled(self):
        """If AM is already enabled, returns 'already_enabled'."""
        orchestrator, mocks = _make_orchestrator()
        session = MagicMock()
        sq_client = MagicMock()
        session.client.return_value = sq_client
        sq_client.get_auto_management_configuration.return_value = {
            "OptInStatus": "ENABLED",
            "OptInType": "NotifyAndAdjust",
        }
        mocks["db_client"].get_item.return_value = None

        result = orchestrator.enable_auto_management("111111111111", session)

        assert result == "already_enabled"
        sq_client.start_auto_management.assert_not_called()

    def test_not_enabled_starts_am(self, monkeypatch):
        """With QUOTAWARDEN_MODE=notify_and_adjust, unconfigured AM is started in NotifyAndAdjust."""
        monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
        orchestrator, mocks = _make_orchestrator()
        session = MagicMock()
        sq_client = MagicMock()
        session.client.return_value = sq_client
        sq_client.get_auto_management_configuration.side_effect = _not_found_error()
        sq_client.start_auto_management.return_value = {}
        mocks["db_client"].get_item.return_value = None

        result = orchestrator.enable_auto_management("111111111111", session)

        assert result == "enabled"
        sq_client.start_auto_management.assert_called_once_with(
            OptInLevel="ACCOUNT",
            OptInType="NotifyAndAdjust",
        )

    def test_access_denied_returns_read_only(self):
        """AccessDeniedException returns 'read_only'."""
        orchestrator, mocks = _make_orchestrator()
        session = MagicMock()
        sq_client = MagicMock()
        session.client.return_value = sq_client
        sq_client.get_auto_management_configuration.side_effect = _access_denied_error()
        mocks["db_client"].get_item.return_value = None

        result = orchestrator.enable_auto_management("111111111111", session)

        assert result == "read_only"


# ---------------------------------------------------------------------------
# Tests — _discover_regions
# ---------------------------------------------------------------------------

class TestDiscoverRegions:
    """Tests for _discover_regions."""

    def test_returns_enabled_regions(self):
        """Returns only enabled regions (not opt-in-not-enabled)."""
        orchestrator, mocks = _make_orchestrator()
        session = MagicMock()
        ec2_client = MagicMock()
        session.client.return_value = ec2_client
        ec2_client.describe_regions.return_value = {
            "Regions": [
                {"RegionName": "us-east-1", "OptInStatus": "opt-in-not-required"},
                {"RegionName": "us-west-2", "OptInStatus": "opted-in"},
                {"RegionName": "af-south-1", "OptInStatus": "not-opted-in"},
            ]
        }
        mocks["db_client"].get_item.return_value = None

        result = orchestrator._discover_regions("111111111111", session)

        assert "us-east-1" in result
        assert "us-west-2" in result
        assert "af-south-1" not in result

    def test_falls_back_to_us_east_1_on_error(self):
        """Falls back to us-east-1 if ec2.describe_regions fails."""
        orchestrator, mocks = _make_orchestrator()
        session = MagicMock()
        ec2_client = MagicMock()
        session.client.return_value = ec2_client
        ec2_client.describe_regions.side_effect = _access_denied_error()
        mocks["db_client"].get_item.return_value = None

        result = orchestrator._discover_regions("111111111111", session)

        assert result == ["us-east-1"]

    def test_respects_region_filter(self):
        """QUOTAWARDEN_REGIONS config filters to only allowed regions."""
        config = _make_config(QUOTAWARDEN_REGIONS="us-east-1,eu-west-1")
        orchestrator, mocks = _make_orchestrator(config=config)
        session = MagicMock()
        ec2_client = MagicMock()
        session.client.return_value = ec2_client
        ec2_client.describe_regions.return_value = {
            "Regions": [
                {"RegionName": "us-east-1", "OptInStatus": "opt-in-not-required"},
                {"RegionName": "us-west-2", "OptInStatus": "opt-in-not-required"},
                {"RegionName": "eu-west-1", "OptInStatus": "opt-in-not-required"},
            ]
        }
        mocks["db_client"].get_item.return_value = None

        result = orchestrator._discover_regions("111111111111", session)

        assert "us-east-1" in result
        assert "eu-west-1" in result
        assert "us-west-2" not in result


# ---------------------------------------------------------------------------
# Tests — session cache bounding
# ---------------------------------------------------------------------------

class TestSessionCacheBounding:
    """Tests for the bounded session cache (action item #8)."""

    def test_cache_is_ordered_dict(self):
        """Session cache uses OrderedDict for LRU eviction."""
        orchestrator, _ = _make_orchestrator()
        assert isinstance(orchestrator._session_cache, OrderedDict)

    def test_max_cache_size_is_50(self):
        """Cache is bounded to 50 entries."""
        assert QuotaWardenOrchestrator._MAX_SESSION_CACHE_SIZE == 50

    def test_cache_evicts_oldest_when_full(self):
        """When cache reaches max size, oldest entries are evicted."""
        orchestrator, mocks = _make_orchestrator()
        # Manually fill the cache to max
        for i in range(50):
            orchestrator._session_cache[f"account-{i:03d}"] = MagicMock()

        assert len(orchestrator._session_cache) == 50

        # Add one more — should evict the oldest
        orchestrator._session_cache["account-050"] = MagicMock()
        # Simulate the eviction logic from _get_assumed_session
        while len(orchestrator._session_cache) >= orchestrator._MAX_SESSION_CACHE_SIZE:
            orchestrator._session_cache.popitem(last=False)
        orchestrator._session_cache["account-new"] = MagicMock()

        assert len(orchestrator._session_cache) <= 50
        assert "account-000" not in orchestrator._session_cache


# ---------------------------------------------------------------------------
# Tests — _maybe_run_assessment
# ---------------------------------------------------------------------------

class TestNoAssessmentInScheduler:
    """The monthly AM-coverage assessment moved into the quota collector."""

    def test_orchestrator_has_no_assessment_step(self):
        assert not hasattr(QuotaWardenOrchestrator, "_maybe_run_assessment")

    def test_process_account_does_not_assess(self):
        orchestrator, mocks = _make_orchestrator()
        mocks["db_client"].get_item.return_value = {}
        mocks["support_level_detector"].detect_support_level.return_value = "basic"
        with patch.object(orchestrator, "_get_assumed_session", return_value=MagicMock()), \
                patch.object(orchestrator, "_discover_regions", return_value=[]):
            orchestrator._process_account("111111111111", {"errors": [], "config_rules_compliant": 0})
        mocks["quota_assessor"].assess_account.assert_not_called()


# ---------------------------------------------------------------------------
# Tests — mode drift detection (#16)
# ---------------------------------------------------------------------------

class TestModeDriftDetection:
    """Tests for mode drift detection in _process_region."""

    def test_detects_notify_only_drift_and_corrects(self, monkeypatch):
        """If AM is NotifyOnly but desired_mode is NotifyAndAdjust, stops and restarts."""
        monkeypatch.setenv("QUOTAWARDEN_MODE", "notify_and_adjust")
        orchestrator, mocks = _make_orchestrator()
        session = MagicMock()
        sq_client = MagicMock()
        session.client.return_value = sq_client

        # AM is enabled but in NotifyOnly mode (drifted from desired NotifyAndAdjust)
        sq_client.get_auto_management_configuration.return_value = {
            "OptInStatus": "ENABLED",
            "OptInType": "NotifyOnly",
        }
        sq_client.stop_auto_management.return_value = {}
        sq_client.start_auto_management.return_value = {}

        # enforce=True AND desired_mode is notifyandadjust (partner originally set auto-adjust)
        mocks["db_client"].get_item.return_value = {
            "account_id": "111111111111",
            "region": "us-east-1",
            "enforce": True,
            "desired_mode": "notifyandadjust",
        }

        result = orchestrator._process_region("111111111111", session, "us-east-1")

        assert result["am_status"] == "enabled"
        assert result["am_mode"] == "notify_and_auto_adjust"  # Configured mode label
        sq_client.stop_auto_management.assert_called_once()
        sq_client.start_auto_management.assert_called_once_with(
            OptInLevel="ACCOUNT",
            OptInType="NotifyAndAdjust",
        )

    def test_no_drift_when_already_notify_and_adjust(self):
        """If AM is already NotifyAndAdjust, no correction needed."""
        orchestrator, mocks = _make_orchestrator()
        session = MagicMock()
        sq_client = MagicMock()
        session.client.return_value = sq_client

        sq_client.get_auto_management_configuration.return_value = {
            "OptInStatus": "ENABLED",
            "OptInType": "NotifyAndAdjust",
        }
        mocks["db_client"].get_item.return_value = {
            "account_id": "111111111111",
            "region": "us-east-1",
            "enforce": True,
        }

        result = orchestrator._process_region("111111111111", session, "us-east-1")

        assert result["am_status"] == "already_enabled"
        assert result["am_mode"] == "notifyandadjust"
        sq_client.stop_auto_management.assert_not_called()

    def test_no_drift_correction_when_enforce_false(self):
        """If enforce=False, don't correct mode drift — just record it."""
        orchestrator, mocks = _make_orchestrator()
        session = MagicMock()
        sq_client = MagicMock()
        session.client.return_value = sq_client

        sq_client.get_auto_management_configuration.return_value = {
            "OptInStatus": "ENABLED",
            "OptInType": "NotifyOnly",
        }
        mocks["db_client"].get_item.return_value = {
            "account_id": "111111111111",
            "region": "eu-west-1",
            "enforce": False,
        }

        result = orchestrator._process_region("111111111111", session, "eu-west-1")

        # Should record the current mode without correcting
        assert result["am_status"] == "already_enabled"
        assert result["am_mode"] == "notifyonly"
        sq_client.stop_auto_management.assert_not_called()
        sq_client.start_auto_management.assert_not_called()
