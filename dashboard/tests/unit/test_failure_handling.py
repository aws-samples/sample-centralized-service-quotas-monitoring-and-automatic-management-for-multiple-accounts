"""Failed cycles retry with backoff; failed notifications are resent; alarms exist."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.services import collection_state as state
from app.services.scheduler import _quotawarden_loop
from tests.unit.test_orchestrator import _make_orchestrator
from tests.unit.test_web_tier_isolation import _template


class _StatusDB:
    def __init__(self, item=None):
        self.item = dict(item or {})

    def get_item(self, _t, _k):
        return dict(self.item)

    def update_item(self, _t, _k, _expr, values, names=None):
        expr = _expr.split("SET ", 1)[1]
        for part in expr.split(","):
            attr, ref = [x.strip() for x in part.split("=")]
            self.item[attr] = values[ref]


def _iso(delta_seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=delta_seconds)).isoformat()


def test_failed_cycle_is_recorded_and_not_counted_as_completed():
    orch = MagicMock()
    orch.run_collection_cycle.side_effect = RuntimeError("STS outage")
    stop = threading.Event()
    stop.set()  # run only the start-up cycle
    with patch.object(state, "seconds_since_last_cycle", return_value=None), \
         patch.object(state, "record_cycle_started"), \
         patch.object(state, "record_cycle_completed") as completed, \
         patch.object(state, "record_cycle_failed", return_value=1) as failed:
        _quotawarden_loop(orch, MagicMock(), 86400, stop, db_client=MagicMock(), poll_seconds=0)
    completed.assert_not_called()
    failed.assert_called_once()
    assert "STS outage" in failed.call_args.args[2]


@pytest.mark.parametrize("failures,age,due", [
    (1, 600, False), (1, 901, True),
    (2, 3000, False), (2, 3601, True),
    (3, 4 * 3600 - 5, False), (5, 4 * 3600 + 5, True),
    (0, 999999, False),
])
def test_retry_backoff(failures, age, due):
    db = _StatusDB({"consecutive_failures": failures, "last_cycle_failed_at": _iso(age)})
    assert state.retry_due(db) is due


def test_failure_then_success_resets_the_counter():
    db = _StatusDB()
    assert state.record_cycle_failed(db, "ecs_scheduler", "boom") == 1
    assert state.record_cycle_failed(db, "ecs_scheduler", "boom") == 2
    state.record_cycle_completed(db, "ecs_scheduler", {"discovery_succeeded": True})
    assert db.item["consecutive_failures"] == 0
    assert state.retry_due(db) is False


def test_cycle_is_due_before_the_interval_when_retry_is_due():
    orch = MagicMock()
    orch.run_collection_cycle.return_value = {"discovery_succeeded": True}
    stop = threading.Event()
    stop.set()
    with patch.object(state, "seconds_since_last_cycle", return_value=600), \
         patch.object(state, "retry_due", return_value=True), \
         patch.object(state, "record_cycle_started"), \
         patch.object(state, "record_cycle_completed"):
        _quotawarden_loop(orch, MagicMock(), 86400, stop, db_client=MagicMock(), poll_seconds=0)
    orch.run_collection_cycle.assert_called_once()


def test_failed_sns_publish_is_recorded_for_retry():
    """A failed publish stays claimed and is recorded as failed for this version."""
    orch, mocks = _make_orchestrator()
    db = mocks["db_client"]
    db.record_delivery.return_value = {"attempts": 1}
    key = {"account_id": "111111111111", "quota_key": "ec2#q#us-east-1"}
    orch._record_sns_delivery(key, "v2", {"status": "failed"}, True)
    db.record_delivery.assert_called_once_with("QuotaWardenRecords", key, "sns", "v2", "failed", None)
    db.update_item.assert_not_called()


def test_successful_publish_is_recorded_as_delivered():
    orch, mocks = _make_orchestrator()
    db = mocks["db_client"]
    orch._record_sns_delivery({}, "v2", {"status": "published", "message_id": "m-1"}, True)
    db.record_delivery.assert_called_once_with("QuotaWardenRecords", {}, "sns", "v2", "delivered", "m-1")
    db.record_delivery.reset_mock()
    orch._record_sns_delivery({}, "v2", {"status": "skipped_unchanged"}, False)
    db.record_delivery.assert_not_called()


def test_alarms_exist_and_notify_the_alerts_topic():
    resources = _template("04-service.yaml")["Resources"]
    for name in ("CycleFailedAlarm", "NoSuccessfulCycleAlarm", "NotificationFailedAlarm"):
        alarm = resources[name]["Properties"]
        assert alarm["AlarmActions"][0] == "HasAlertsTopic"
    nosuccess = resources["NoSuccessfulCycleAlarm"]["Properties"]
    assert nosuccess["Period"] * nosuccess["EvaluationPeriods"] == 26 * 3600
    assert nosuccess["TreatMissingData"] == "breaching"
    dlq = next(r for r in _template("05-lambda-quota-collector.yaml")["Resources"].values()
               if r.get("Type") == "AWS::CloudWatch::Alarm")
    assert any(isinstance(a, list) and a[0] == "HasAlertsTopic" for a in dlq["Properties"]["AlarmActions"])
