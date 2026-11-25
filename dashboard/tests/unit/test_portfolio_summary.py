"""Portfolio summary row written by the scheduler, against moto."""
from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import pytest
from moto import mock_aws

from app.services import portfolio_summary
from tests.unit.test_am_request_queue import _create, _table

A, B, C, D = "111111111111", "222222222222", "333333333333", "444444444444"


@pytest.fixture
def db(monkeypatch):
    with mock_aws():
        monkeypatch.setattr("app.config.Config.TABLE_PREFIX", "")
        for name in ("Accounts", "Summaries", "QuotaWardenRecords"):
            _create(name)
        accounts = _table("Accounts")
        for account_id, status in ((A, "active"), (B, "active"), (C, "paused"), (D, "removed")):
            accounts.put_item(Item={"account_id": account_id, "status": status,
                                    "external_id_ct": "c2VjcmV0"})
        summaries = _table("Summaries")
        account_items = {
            A: {"counts": {"critical": 2, "warning": 1, "watch": 0, "ok": 40, "no_data": 3},
                "worst_level": "critical", "regions_complete": 4, "regions_total": 4},
            B: {"counts": {"critical": 0, "warning": 0, "watch": 5, "ok": 10, "no_data": 0},
                "worst_level": "watch", "regions_complete": 2, "regions_total": 4},
            # Removed account: not part of the portfolio.
            D: {"counts": {"critical": 9, "warning": 9, "watch": 9, "ok": 9, "no_data": 9},
                "worst_level": "critical", "regions_complete": 1, "regions_total": 1},
        }
        for account_id, fields in account_items.items():
            summaries.put_item(Item={"scope": f"acct#{account_id}", "kind": "account",
                                     "account_id": account_id, **fields})
            summaries.put_item(Item={"scope": f"acct#{account_id}", "kind": "region#us-east-1",
                                     "account_id": account_id, "counts": {"critical": 100},
                                     "coverage_status": "complete"})
        records = _table("QuotaWardenRecords")
        for i, status in enumerate(["unhappy_path_alert"] * 3 + ["happy_path_resolved"] * 2
                                   + ["needs_investigation"]):
            records.put_item(Item={"account_id": A, "quota_key": f"q{i}", "path_status": status,
                                   "last_updated": f"2026-01-0{i + 1}T00:00:00+00:00"})
        from app.models.db_client import DynamoDBClient
        yield DynamoDBClient(region="us-east-1")


def test_portfolio_row_matches_the_account_summaries(db):
    item = portfolio_summary.write_portfolio_summary(db)
    stored = _table("Summaries").get_item(Key={"scope": "portfolio", "kind": "summary"})["Item"]
    assert stored["updated_at"] == item["updated_at"] and int(stored["expires_ttl"]) > 0
    assert stored["accounts_total"] == 3
    assert stored["accounts_by_level"] == {"critical": 1, "warning": 0, "watch": 1, "ok": 0, "no_data": 0}
    assert stored["quotas_by_level"] == {"critical": 2, "warning": 1, "watch": 5, "ok": 50, "no_data": 3}
    assert stored["coverage"] == {"complete": 1, "incomplete": 1, "never": 1}
    assert stored["records_by_status"] == {
        "happy_path_in_progress": 0, "happy_path_resolved": 2, "unhappy_path_alert": 3,
        "unhappy_path_resolved": 0, "needs_investigation": 1}


def test_failure_is_logged_not_raised():
    db = MagicMock()
    db.query_page.side_effect = RuntimeError("dynamodb unavailable")
    assert portfolio_summary.write_portfolio_summary(db) is None
    db.put_item.assert_not_called()


def test_scheduler_writes_it_from_the_request_thread():
    from app.services import am_request_queue
    from app.services import collection_state as state
    from app.services.scheduler import _quotawarden_loop
    orch = MagicMock()
    stop = threading.Event()
    calls = []

    polls = []

    def poll(*args, **kwargs):
        polls.append(1)
        if len(polls) >= 5:
            stop.set()
        return 0

    with patch.object(state, "seconds_since_last_cycle", return_value=60), \
            patch.object(state, "retry_due", return_value=False), \
            patch.object(state, "claim_pending_request", return_value=False), \
            patch.object(am_request_queue, "poll", side_effect=poll), \
            patch.object(portfolio_summary, "write_portfolio_summary",
                         side_effect=lambda db, config: calls.append(db)):
        _quotawarden_loop(orch, MagicMock(), 3600, stop, db_client=MagicMock(), poll_seconds=0)
    # Hourly: once, not on every poll.
    assert len(calls) == 1
