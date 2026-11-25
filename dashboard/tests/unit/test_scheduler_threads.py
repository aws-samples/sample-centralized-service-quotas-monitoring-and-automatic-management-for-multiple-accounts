"""The scheduler's request thread, lease heartbeat and cycle progress."""
from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

from app.services import am_request_queue
from app.services import collection_state as state
from app.services import scheduler
from app.services.scheduler import _quotawarden_loop
from tests.unit.test_orchestrator import _make_orchestrator


def _since(first):
    """seconds_since_last_cycle: *first* on the first call, then 'recent'."""
    calls = iter([first])
    return lambda _db: next(calls, 60)


def _loop(orch, dispatcher, *, since=None, claims=(), poll=None, db=None, poll_seconds=0):
    db = db or MagicMock()
    claims = iter(claims)
    with patch.object(state, "seconds_since_last_cycle", side_effect=_since(since)), \
            patch.object(state, "retry_due", return_value=False), \
            patch.object(state, "claim_pending_request", side_effect=lambda _db: next(claims, False)), \
            patch.object(state, "finish_request") as finish, \
            patch.object(state, "record_cycle_started"), \
            patch.object(state, "record_cycle_completed"), \
            patch.object(am_request_queue, "poll", side_effect=poll or (lambda *a, **k: 0)):
        _quotawarden_loop(orch, dispatcher, 3600, orch.stop, db_client=db, poll_seconds=poll_seconds)
    return finish


def _orch():
    orch = MagicMock()
    orch.stop = threading.Event()
    return orch


def test_am_request_is_handled_while_a_long_cycle_runs():
    orch = _orch()
    cycle_running = threading.Event()
    handled = threading.Event()
    outcome = {}

    def cycle(**kwargs):
        cycle_running.set()
        outcome["handled_during_cycle"] = handled.wait(5)
        orch.stop.set()
        return {"discovery_succeeded": True}

    def poll(*args, **kwargs):
        if cycle_running.is_set():
            handled.set()
            return 1
        return 0

    orch.run_collection_cycle.side_effect = cycle
    _loop(orch, MagicMock(), since=None, poll=poll)
    assert outcome["handled_during_cycle"] is True


def test_lease_is_renewed_while_the_cycle_runs(monkeypatch):
    monkeypatch.setattr(scheduler, "_LEASE_HEARTBEAT_SECONDS", 0.02)
    orch = _orch()

    def cycle(**kwargs):
        time.sleep(0.3)
        orch.stop.set()
        return {"discovery_succeeded": True}

    orch.run_collection_cycle.side_effect = cycle
    with patch.object(state, "renew_lease", return_value=True) as renew:
        _loop(orch, MagicMock(), since=None)
    main = [c for c in renew.call_args_list if c.kwargs.get("key") == state.LEASE_KEY]
    assert len(main) >= 3
    assert main[0].args[2] == 900


def test_collect_now_dispatches_within_one_poll_then_runs_the_cycle():
    orch = _orch()
    dispatcher = MagicMock()
    order = []
    dispatcher.dispatch_all_accounts.side_effect = lambda **kw: order.append(("dispatch", kw["source"]))

    def cycle(**kwargs):
        order.append(("cycle",))
        orch.stop.set()
        return {"discovery_succeeded": True}

    orch.run_collection_cycle.side_effect = cycle
    finish = _loop(orch, dispatcher, since=60, claims=[True])
    assert order[0] == ("dispatch", "collect_now") and ("cycle",) in order
    dispatcher.dispatch_all_accounts.assert_called_once_with(source="collect_now")
    finish.assert_called_once()


def test_am_requests_run_while_a_global_collect_now_dispatch_is_in_progress():
    """A fleet-wide dispatch takes minutes; AM requests queued meanwhile still run."""
    orch = _orch()
    dispatcher = MagicMock()
    dispatching = threading.Event()
    handled = threading.Event()
    outcome = {}

    def dispatch_all(**kw):
        dispatching.set()
        outcome["handled_during_dispatch"] = handled.wait(5)

    def poll(*args, **kwargs):
        if dispatching.is_set() and "handled_during_dispatch" not in outcome:
            handled.set()
            return 1
        return 0

    def cycle(**kwargs):
        orch.stop.set()
        return {"discovery_succeeded": True}

    dispatcher.dispatch_all_accounts.side_effect = dispatch_all
    orch.run_collection_cycle.side_effect = cycle
    _loop(orch, dispatcher, since=60, claims=[True], poll=poll)
    assert outcome["handled_during_dispatch"] is True


def test_collect_now_claimed_while_a_cycle_runs_is_dispatched_at_once():
    orch = _orch()
    dispatcher = MagicMock()
    dispatched = threading.Event()
    dispatcher.dispatch_all_accounts.side_effect = lambda **kw: dispatched.set()
    seen = {}
    claims_open = threading.Event()

    def claim(_db):
        return claims_open.is_set() and not dispatched.is_set()

    def cycle(**kwargs):
        if "first" not in seen:
            seen["first"] = True
            claims_open.set()
            seen["dispatched_during_cycle"] = dispatched.wait(5)
        else:
            orch.stop.set()
        return {"discovery_succeeded": True}

    orch.run_collection_cycle.side_effect = cycle
    with patch.object(state, "seconds_since_last_cycle", side_effect=_since(None)), \
            patch.object(state, "retry_due", return_value=False), \
            patch.object(state, "claim_pending_request", side_effect=claim), \
            patch.object(state, "finish_request") as finish, \
            patch.object(state, "record_cycle_started"), \
            patch.object(state, "record_cycle_completed"), \
            patch.object(am_request_queue, "poll", return_value=0):
        _quotawarden_loop(orch, dispatcher, 3600, orch.stop, db_client=MagicMock(), poll_seconds=0)
    assert seen["dispatched_during_cycle"] is True
    # The requested cycle ran after the long one and closed the request.
    assert orch.run_collection_cycle.call_count == 2
    finish.assert_called_once()


def test_cycle_dispatches_each_account_and_records_progress():
    orch = _orch()
    dispatcher = MagicMock()
    db = MagicMock()

    def cycle(on_account_done=None, progress=None):
        progress(3, 1)
        on_account_done("111111111111")
        orch.stop.set()
        return {"discovery_succeeded": True}

    orch.run_collection_cycle.side_effect = cycle
    _loop(orch, dispatcher, since=None, db=db)
    dispatcher.dispatch_due.assert_any_call("orchestrated", accounts={"111111111111"})
    progress = [c for c in db.update_item.call_args_list if "cycle_accounts_total" in c.args[2]]
    assert progress and progress[0].args[3][":t"] == 3 and progress[0].args[3][":d"] == 1


def test_dispatch_tick_runs_from_the_request_thread():
    orch = _orch()
    dispatcher = MagicMock()
    ticked = threading.Event()
    dispatcher.dispatch_due.side_effect = lambda source, **kw: ticked.set() if source == "dispatch_tick" else None

    def stop_after_tick(*args, **kwargs):
        if ticked.is_set():
            orch.stop.set()
        return 0

    _loop(orch, dispatcher, since=60, poll=stop_after_tick)
    assert ticked.is_set()


def test_no_request_thread_without_db():
    orch = _orch()
    orch.run_collection_cycle.side_effect = lambda **kw: orch.stop.set() or {"discovery_succeeded": True}
    before = {t.name for t in threading.enumerate()}
    _quotawarden_loop(orch, None, 3600, orch.stop, db_client=None, poll_seconds=0)
    assert "quotawarden-requests" not in {t.name for t in threading.enumerate()} - before


def test_orchestrator_reports_progress_and_per_account_callback():
    orch, _mocks = _make_orchestrator()
    ids = [f"{100000000000 + i}" for i in range(25)]
    done, reports = [], []
    with patch.object(orch, "discover_accounts", return_value=ids), \
            patch.object(orch, "_process_account"):
        summary = orch.run_collection_cycle(
            on_account_done=done.append, progress=lambda t, d: reports.append((t, d)))
    assert sorted(done) == ids and summary["accounts_processed"] == 25
    assert reports[-1] == (25, 25)
    # At most every 10 accounts (the cycle is faster than 30 s).
    assert len(reports) <= 4


def test_per_account_callback_failure_is_not_fatal():
    orch, _mocks = _make_orchestrator()
    with patch.object(orch, "discover_accounts", return_value=["111111111111"]), \
            patch.object(orch, "_process_account"):
        summary = orch.run_collection_cycle(on_account_done=MagicMock(side_effect=RuntimeError("sqs")))
    assert summary["accounts_processed"] == 1 and summary["accounts_skipped"] == 0
