"""Orchestrator reads and writes at scale.

- one get_auto_management_configuration per region per cycle (the
  compliance check reuses the read made by _process_region);
- an unchanged not-opted-in region is not rewritten;
- AccountConfig and RegionConfig get attribute-level updates, so a
  collector coverage_* / assessment_* write made between the scheduler's
  read and write survives (moto);
- SNS counters are exact under concurrent publishes;
- the region gap check runs weekly.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from app.models.db_client import DynamoDBClient
from app.services.config_compliance_collector import ConfigComplianceCollector
from tests.unit.test_orchestrator import _make_config, _make_orchestrator

ACCT = "111111111111"
ENABLED = ["us-east-1", "eu-west-1"]
OPT_IN = "ap-east-1"


@pytest.fixture
def db():
    with mock_aws():
        client = DynamoDBClient(profile_name=None, region="us-east-1")
        client.create_tables()
        yield client


class _Session:
    """Fake assumed session; counts AM configuration reads per region."""

    def __init__(self):
        self.am_reads: dict[str, int] = {}
        self._lock = threading.Lock()

    def client(self, name, region_name=None, config=None):
        if name == "ec2":
            ec2 = MagicMock()
            ec2.describe_regions.return_value = {"Regions": [
                {"RegionName": r, "OptInStatus": "opt-in-not-required"} for r in ENABLED
            ] + [{"RegionName": OPT_IN, "OptInStatus": "not-opted-in"}]}
            return ec2
        if name == "service-quotas":
            sq = MagicMock()

            def _read():
                with self._lock:
                    self.am_reads[region_name] = self.am_reads.get(region_name, 0) + 1
                return {"OptInStatus": "ENABLED", "OptInType": "NotifyOnly"}

            sq.get_auto_management_configuration.side_effect = _read
            return sq
        return MagicMock()


def _orchestrator(db):
    orch, mocks = _make_orchestrator(
        db_client=db,
        config=_make_config(QUOTAWARDEN_REGIONS=",".join(ENABLED),
                            QUOTAWARDEN_REGION_GAP_CHECK=False),
        config_compliance_collector=ConfigComplianceCollector(db),
    )
    mocks["support_level_detector"].detect_support_level.return_value = "basic"
    return orch


def _run(orch, session):
    with patch.object(orch, "_get_assumed_session", return_value=session):
        orch._process_account(ACCT, {"errors": [], "config_rules_compliant": 0,
                                     "sns_published_count": 0, "sns_failed_count": 0})


def test_one_am_read_per_region_per_cycle(db):
    orch, session = _orchestrator(db), _Session()
    _run(orch, session)
    assert session.am_reads == {r: 1 for r in ENABLED}
    # The compliance check still stored a result for every region.
    for region in ENABLED:
        row = db.get_item("QuotaWardenRegionConfig", {"account_id": ACCT, "region": region})
        assert row["am_status"] == "already_enabled"
        assert row["compliance_status"] in ("compliant", "non_compliant", "not_applicable")


def test_compliance_calls_the_api_only_for_missing_regions(db):
    collector = ConfigComplianceCollector(db)
    session = _Session()
    collector.collect_compliance_all_regions(
        ACCT, session, ENABLED, expected_mode="NotifyOnly",
        am_configs={"us-east-1": {"OptInStatus": "ENABLED", "OptInType": "NotifyOnly", "error": ""}},
    )
    assert session.am_reads == {"eu-west-1": 1}


def test_unchanged_opt_in_region_is_not_rewritten(db):
    orch, session = _orchestrator(db), _Session()
    _run(orch, session)
    row = db.get_item("QuotaWardenRegionConfig", {"account_id": ACCT, "region": OPT_IN})
    assert row["am_status"] == "not_opted_in"

    calls = []
    real = db.update_fields

    def _spy(table, key, fields, **kw):
        calls.append((table, dict(key), dict(fields)))
        return real(table, key, fields, **kw)

    with patch.object(db, "update_fields", side_effect=_spy):
        _run(orch, _Session())
    assert not [c for c in calls if c[1].get("region") == OPT_IN]


def test_scheduler_never_puts_full_config_rows(db):
    orch = _orchestrator(db)
    with patch.object(db, "put_item", wraps=db.put_item) as put, \
            patch.object(db, "put_item_if_changed", side_effect=AssertionError("full put")):
        _run(orch, _Session())
    tables = {c.args[0] for c in put.call_args_list}
    assert not tables & {"QuotaWardenAccountConfig", "QuotaWardenRegionConfig"}


def test_collector_writes_between_read_and_write_survive(db):
    db.put_item("QuotaWardenRegionConfig", {"account_id": ACCT, "region": "us-east-1",
                                           "am_status": "disabled", "am_mode": ""})
    db.put_item("QuotaWardenAccountConfig", {"account_id": ACCT, "support_level": "basic"})
    orch = _orchestrator(db)
    orch._load_row_cache(ACCT)  # the scheduler's read

    # The collector writes its own attributes in between.
    db.update_fields("QuotaWardenRegionConfig", {"account_id": ACCT, "region": "us-east-1"},
                     {"coverage_status": "complete", "coverage_updated_at": "t1"})
    db.update_fields("QuotaWardenAccountConfig", {"account_id": ACCT},
                     {"assessment_total": 42, "last_assessment_date": "2026-01-01"})

    orch._update_region_config(ACCT, "us-east-1", am_status="enabled",
                               am_mode="notify_only", last_checked="t2")
    orch._update_account_config(ACCT, support_level="business", last_checked="t2")
    orch._drop_row_cache(ACCT)

    region = db.get_item("QuotaWardenRegionConfig", {"account_id": ACCT, "region": "us-east-1"})
    assert region["am_status"] == "enabled" and region["coverage_status"] == "complete"
    assert region["coverage_updated_at"] == "t1"
    account = db.get_item("QuotaWardenAccountConfig", {"account_id": ACCT})
    assert account["support_level"] == "business" and account["assessment_total"] == 42


def test_unchanged_row_only_refreshes_last_checked(db):
    key = {"account_id": ACCT, "region": "us-east-1"}
    db.put_item("QuotaWardenRegionConfig", {**key, "am_status": "enabled", "am_mode": "x",
                                           "compliance_annotation": "old", "last_checked": "t0"})
    orch = _orchestrator(db)
    orch._update_region_config(ACCT, "us-east-1", am_status="enabled",
                               compliance_annotation="new", last_checked="t1")
    row = db.get_item("QuotaWardenRegionConfig", key)
    assert row["last_checked"] == "t1" and row["compliance_annotation"] == "old"


def test_new_row_gets_defaults(db):
    orch = _orchestrator(db)
    orch._update_region_config(ACCT, "eu-west-1", am_status="read_only", last_checked="t1")
    row = db.get_item("QuotaWardenRegionConfig", {"account_id": ACCT, "region": "eu-west-1"})
    assert row["am_status"] == "read_only" and row["compliance_status"] == "not_applicable"


def test_am_config_reports_the_state_after_enabling():
    orch, _ = _make_orchestrator()
    orch._db_client.get_item.return_value = None
    session = MagicMock()
    sq = session.client.return_value
    sq.get_auto_management_configuration.side_effect = ClientError(
        {"Error": {"Code": "NoSuchResourceException", "Message": "no"}}, "Get")
    with patch("app.services.quotawarden_orchestrator.am_policy.auto_changes_blocked",
               return_value=""):
        result = orch._process_region(ACCT, session, "us-east-1", "notify_only")
    assert result["am_status"] == "enabled"
    assert result["am_config"]["OptInStatus"] == "ENABLED" and result["am_config"]["error"] == ""


def test_am_config_carries_the_read_error():
    orch, _ = _make_orchestrator()
    orch._db_client.get_item.return_value = None
    session = MagicMock()
    session.client.return_value.get_auto_management_configuration.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "Get")
    result = orch._process_region(ACCT, session, "us-east-1", None)
    assert result["am_status"] == "read_only"
    assert result["am_config"]["error"].startswith("AccessDeniedException: ")


@pytest.mark.parametrize("status", ["published", "failed"])
def test_sns_counters_exact_under_concurrency(status):
    orch, mocks = _make_orchestrator()
    mocks["sns_publisher"].publish.return_value = {"status": status, "message_id": "m"}
    summary = {"sns_published_count": 0, "sns_failed_count": 0}
    start = threading.Barrier(20)

    def _worker():
        start.wait()
        for _ in range(50):
            orch._publish_sns("compliance", "non_compliant", ACCT, "n", "s", "q", "d", summary)

    threads = [threading.Thread(target=_worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    key = "sns_published_count" if status == "published" else "sns_failed_count"
    assert summary[key] == 1000


def _gap_orch(checked_days_ago):
    from app.services.quotawarden_orchestrator import QuotaWardenOrchestrator
    o = QuotaWardenOrchestrator.__new__(QuotaWardenOrchestrator)
    o._config = SimpleNamespace(QUOTAWARDEN_REGION_GAP_CHECK=True,
                                QUOTAWARDEN_REGION_GAP_INTERVAL_DAYS=7)
    o._db_client = MagicMock()
    last = (datetime.now(timezone.utc) - timedelta(days=checked_days_ago, minutes=1)).isoformat()
    o._db_client.get_item.return_value = {"region_gap_checked_at": last}
    o._update_account_config = MagicMock()
    return o


def test_region_gap_runs_weekly():
    result = {"status": "ok", "regions": [], "reason": ""}
    with patch("app.services.region_gap.check_region_gap", return_value=result) as check:
        _gap_orch(6)._maybe_check_region_gap(ACCT, MagicMock(), [])
        check.assert_not_called()
        _gap_orch(7)._maybe_check_region_gap(ACCT, MagicMock(), [])
        check.assert_called_once()


def test_region_gap_interval_default_is_seven_days():
    from app.config import Config
    assert Config.QUOTAWARDEN_REGION_GAP_INTERVAL_DAYS == 7
