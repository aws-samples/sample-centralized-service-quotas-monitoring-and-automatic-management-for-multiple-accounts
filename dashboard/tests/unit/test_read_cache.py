"""Dashboard routes don't scan whole tables on every request."""

from unittest.mock import MagicMock

import pytest

from app.services import read_cache
from tests.unit.test_internal_api_auth import TestConfig, _make_session_cookie


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_READ_CACHE_SECONDS", "60")
    read_cache.invalidate()
    yield
    read_cache.invalidate()


def test_repeated_reads_scan_once():
    db = MagicMock()
    db.scan.return_value = [{"account_id": "111122223333"}]
    for _ in range(5):
        assert read_cache.scan(db, "QuotaWardenRecords") == [{"account_id": "111122223333"}]
    assert db.scan.call_count == 1


def test_callers_get_copies():
    db = MagicMock()
    db.scan.return_value = [{"account_id": "1"}]
    read_cache.scan(db, "T")[0]["customer_name"] = "mutated"
    assert "customer_name" not in read_cache.scan(db, "T")[0]


def test_invalidate_and_ttl_zero_force_a_new_scan(monkeypatch):
    db = MagicMock()
    db.scan.return_value = []
    read_cache.scan(db, "QuotaWardenAccountConfig")
    read_cache.invalidate("QuotaWardenAccountConfig")
    read_cache.scan(db, "QuotaWardenAccountConfig")
    monkeypatch.setenv("QUOTAWARDEN_READ_CACHE_SECONDS", "0")
    read_cache.scan(db, "QuotaWardenAccountConfig")
    assert db.scan.call_count == 3


def test_dashboard_summary_never_scans(monkeypatch):
    """The summary reads summaries and the cached account index, never a Scan."""
    from app import create_app
    from tests import fixtures_scale as fx
    c = create_app(TestConfig).test_client()
    c.set_cookie("cognito_session", _make_session_cookie(), domain="localhost")
    with fx.seeded_model(monkeypatch, accounts=20) as model:
        c.application.config["READ_MODEL"] = model
        with fx.forbid_scan(), fx.count_calls() as log:
            for _ in range(4):
                assert c.get("/api/v1/quotawarden-internal/summary").status_code == 200
    assert "Scan" not in log.ops()
    # The account index (2 BatchGets: Summaries, AccountConfig; the registry
    # comes from the ByStatus index) is built once and reused; each request
    # adds one BatchGet for the collection status rows.
    assert log.count("BatchGetItem") == 2 + 4
