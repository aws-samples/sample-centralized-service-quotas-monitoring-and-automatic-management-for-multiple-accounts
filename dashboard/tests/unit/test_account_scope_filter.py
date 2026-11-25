"""Dashboard scope filter: only registered accounts are shown.

The web tier gets its scope from ``guards.registered_account_ids`` (the
Accounts table through the read model); a read failure is a 503, never an
empty or widened scope.
"""
import pytest

from app.api import guards
from app.api import quotawarden as qg
from app.read_model import ReadFailed

DIRECT_ACCT = "555566667777"
STALE_ACCT = "666677778888"


@pytest.fixture
def scoped(monkeypatch):
    monkeypatch.setattr(guards, "registered_account_ids", lambda: frozenset({DIRECT_ACCT}))


def test_direct_account_in_scope(scoped):
    assert qg._account_in_scope(DIRECT_ACCT)
    assert qg._account_explicitly_in_scope(DIRECT_ACCT)


def test_stale_account_out_of_scope(scoped):
    assert not qg._account_in_scope(STALE_ACCT)
    assert not qg._account_explicitly_in_scope(STALE_ACCT)


def test_filter_drops_stale_and_sentinel_rows(scoped):
    items = [
        {"account_id": DIRECT_ACCT},
        {"account_id": STALE_ACCT},
        {"account_id": "_collection_status"},
        {"account_id": "_direct_scope"},
    ]
    kept = [i["account_id"] for i in qg._filter_internal_items(items)]
    assert kept == [DIRECT_ACCT]


def test_unreadable_scope_fails_closed(monkeypatch):
    def unreadable():
        raise ReadFailed("Accounts", "AllScopeSourcesFailed")
    monkeypatch.setattr(guards, "registered_account_ids", unreadable)
    with pytest.raises(ReadFailed):
        qg._account_in_scope(DIRECT_ACCT)
