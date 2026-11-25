"""Scheduler loop behaviour after the web/scheduler split."""
from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

from app.services import collection_state as state
from app.services.scheduler import _quotawarden_loop


def _run_loop(db, *, since, claims, interval=3600, dispatcher=None):
    """Run the loop for a bounded number of polls and return the orchestrator."""
    orch = MagicMock()
    orch.run_collection_cycle.return_value = {"discovery_succeeded": True}
    dispatcher = dispatcher or MagicMock()
    stop = threading.Event()
    claim_iter = iter(claims)

    def _claim(_db):
        try:
            return next(claim_iter)
        except StopIteration:
            stop.set()
            return False

    with patch.object(state, "seconds_since_last_cycle", return_value=since), \
            patch.object(state, "claim_pending_request", side_effect=_claim), \
            patch.object(state, "finish_request") as finish, \
            patch.object(state, "record_cycle_started"), \
            patch.object(state, "record_cycle_completed") as completed:
        _quotawarden_loop(orch, dispatcher, interval, stop, db_client=db, poll_seconds=0)
    return orch, dispatcher, finish, completed


def test_restart_does_not_repeat_a_recent_cycle():
    orch, _d, _f, _c = _run_loop(MagicMock(), since=60, claims=[])
    orch.run_collection_cycle.assert_not_called()


def test_startup_runs_when_last_cycle_is_old():
    orch, dispatcher, _f, completed = _run_loop(MagicMock(), since=99999, claims=[])
    assert orch.run_collection_cycle.call_count >= 1
    dispatcher.dispatch_if_allowed.assert_called()
    completed.assert_called()


def test_unknown_cooldown_is_recorded_as_a_failed_dispatch_not_a_skip():
    from app.services.quota_dispatcher import CooldownUnavailable
    dispatcher = MagicMock()
    dispatcher.dispatch_if_allowed.side_effect = CooldownUnavailable("unknown")
    _o, _d, _f, completed = _run_loop(MagicMock(), since=99999, claims=[], dispatcher=dispatcher)
    kwargs = completed.call_args_list[0].kwargs
    assert kwargs["dispatched"] is False
    assert kwargs["status"] == "partial"
    assert any("CooldownUnavailable" in i for i in kwargs["issues"])


def test_collect_now_request_runs_cycle_and_bypasses_cooldown():
    orch, dispatcher, finish, _c = _run_loop(MagicMock(), since=60, claims=[True])
    orch.run_collection_cycle.assert_called_once()
    dispatcher.dispatch_all_accounts.assert_called_once_with(source="collect_now")
    dispatcher.dispatch_if_allowed.assert_not_called()
    finish.assert_called_once()


def test_request_collection_is_conditional():
    db = MagicMock()
    db.update_item_conditional.return_value = False
    assert state.request_collection(db) is False
    kwargs = db.update_item_conditional.call_args
    assert "requested_at < :stale" in kwargs.args[3]


def test_scheduler_worker_exits_nonzero_when_scheduler_does_not_start(monkeypatch):
    import importlib
    import sys
    from pathlib import Path

    deploy_dir = Path(__file__).resolve().parents[3] / "deploy"
    monkeypatch.syspath_prepend(str(deploy_dir))
    sys.modules.pop("scheduler_worker", None)
    worker = importlib.import_module("scheduler_worker")
    with patch("app.services.scheduler.start_quotawarden_scheduler", return_value=None), \
            patch("app.create_app"), \
            patch("app.config.Config.ENABLE_SCHEDULER", True):
        assert worker.main() == 1


# ---------------------------------------------------------------------------
# Fresh install: the first cycle runs before the SQS queue exists.
# ---------------------------------------------------------------------------

def _status_db(item):
    db = MagicMock()
    db.get_item.return_value = item
    return db


def test_restart_catches_up_missed_dispatch():
    db = _status_db({"last_cycle_dispatched": False, "last_cycle_discovery_succeeded": True})
    orch, dispatcher, _f, _c = _run_loop(db, since=60, claims=[])
    orch.run_collection_cycle.assert_not_called()
    dispatcher.dispatch_all_accounts.assert_called_once_with(source="startup_catchup")
    db.update_item.assert_called()  # marked as dispatched


def test_restart_no_catch_up_when_jobs_were_sent():
    db = _status_db({"last_cycle_dispatched": True, "last_cycle_discovery_succeeded": True})
    _o, dispatcher, _f, _c = _run_loop(db, since=60, claims=[])
    dispatcher.dispatch_all_accounts.assert_not_called()


def test_restart_no_catch_up_when_discovery_failed():
    db = _status_db({"last_cycle_dispatched": False, "last_cycle_discovery_succeeded": False})
    _o, dispatcher, _f, _c = _run_loop(db, since=60, claims=[])
    dispatcher.dispatch_all_accounts.assert_not_called()


def test_restart_no_catch_up_for_rows_without_flag():
    db = _status_db({"last_cycle_discovery_succeeded": True})
    _o, dispatcher, _f, _c = _run_loop(db, since=60, claims=[])
    dispatcher.dispatch_all_accounts.assert_not_called()


def test_cycle_without_queue_records_not_dispatched():
    orch = MagicMock()
    orch.run_collection_cycle.return_value = {"discovery_succeeded": True}
    stop = threading.Event()
    with patch.object(state, "seconds_since_last_cycle", return_value=None), \
            patch.object(state, "claim_pending_request", side_effect=lambda _db: stop.set() or False), \
            patch.object(state, "record_cycle_started"), \
            patch.object(state, "record_cycle_completed") as completed:
        _quotawarden_loop(orch, None, 3600, stop, db_client=MagicMock(), poll_seconds=0)
    assert completed.call_args.kwargs["dispatched"] is False


def test_scheduler_disabled_by_flag():
    from app.services import scheduler
    with patch.object(scheduler.Config, "ENABLE_SCHEDULER", False), \
            patch.object(scheduler, "DynamoDBClient") as db:
        assert scheduler.start_quotawarden_scheduler(MagicMock()) is None
        db.assert_not_called()


def test_scheduler_starts():
    from app.services import scheduler
    with patch.object(scheduler.Config, "ENABLE_SCHEDULER", True), \
            patch.object(scheduler.Config, "SQS_QUEUE_URL", ""), \
            patch.object(scheduler, "DynamoDBClient"), \
            patch("app.services.sns_publisher.SNSPublisher"), \
            patch.object(scheduler.threading, "Thread") as thread:
        result = scheduler.start_quotawarden_scheduler(MagicMock())
        assert result is thread.return_value
        thread.return_value.start.assert_called_once()
