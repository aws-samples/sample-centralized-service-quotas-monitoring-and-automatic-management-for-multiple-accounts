"""Read API at scale: a moto seed of 1,000 accounts and a budget per call.

For every dashboard endpoint the benchmark checks three things:

* no DynamoDB ``Scan`` is issued;
* the items read stay within a budget that depends on the page size, the
  number of partitions read and (for a cold account index) the account count,
  never on the total number of quota rows;
* the call finishes within ``QW_BENCH_BUDGET_S`` seconds (default 3) locally.

When ``CI`` is ``true`` (GitHub Actions sets it) the wall-clock budgets are
reported but not asserted, because shared runners are slower and vary; the
no-Scan and items-read assertions still run.

``QW_BENCH_ACCOUNTS`` changes the seed size (default 1000). Run with ``-s``
to see the per-endpoint table (operations, items read, milliseconds).
"""
from __future__ import annotations

import os
import time
from collections import Counter
from urllib.parse import quote

import pytest

from tests import fixtures_scale as fx

BASE = "/api/v1/quotawarden-internal"
ACCOUNTS = int(os.getenv("QW_BENCH_ACCOUNTS", "1000"))
BUDGET_S = float(os.getenv("QW_BENCH_BUDGET_S", "3"))
SEED_BUDGET_S = 30.0
# Wall-clock budgets fail the run only outside CI (see the module docstring).
ASSERT_TIMING = os.getenv("CI", "").strip().lower() not in ("true", "1")
USAGE_ROWS = 10
EXPORT_ROWS = 2000
REGIONS = fx.REGIONS

RESULTS: list[tuple[str, str, int, int, float]] = []
SEED_SECONDS: list[float] = []


def _print_table():
    if not RESULTS:
        return
    print(f"\nRead API benchmark: {ACCOUNTS} accounts x {len(REGIONS)} regions x {USAGE_ROWS} usage rows"
          + (f" (seeded in {SEED_SECONDS[0]:.1f} s)" if SEED_SECONDS else ""))
    print(f"{'endpoint':<34} {'operations':<44} {'items':>7} {'ms':>8}")
    for name, ops, _calls, items, ms in RESULTS:
        print(f"{name:<34} {ops:<44} {items:>7} {ms:>8.1f}")


@pytest.fixture(scope="module")
def bench():
    mp = pytest.MonkeyPatch()
    try:
        with fx.scale_env(mp) as res:
            started = time.perf_counter()
            info = fx.seed(res, accounts=ACCOUNTS, usage_rows_per_account=USAGE_ROWS)
            seed_s = time.perf_counter() - started
            SEED_SECONDS[:] = [seed_s]
            model = fx.read_model(res)
            app = fx.make_app(model)
            client = fx.signed_in_client(app)
            yield {"res": res, "info": info, "model": model, "client": client, "seed_s": seed_s}
    finally:
        mp.undo()
        _print_table()


def _measure(name, fn):
    """Run *fn* with no Scan allowed; return (result, call log, ms) and record a table row."""
    with fx.forbid_scan(), fx.count_calls() as log:
        started = time.perf_counter()
        result = fn()
        ms = (time.perf_counter() - started) * 1000
    assert "Scan" not in log.ops(), f"{name} issued a Scan"
    ops = ", ".join(f"{op}x{n}" for op, n in sorted(Counter(log.ops()).items())) or "(cached)"
    RESULTS.append((name, ops, len(log.calls), log.items_read, ms))
    if ASSERT_TIMING:
        assert ms <= BUDGET_S * 1000, f"{name} took {ms:.0f} ms (budget {BUDGET_S:.1f} s)"
    return result, log, ms


def _get(client, path):
    resp = client.get(path)
    assert resp.status_code == 200, resp.get_data(as_text=True)[:500]
    return resp.get_json()


def _registered(bench) -> int:
    return len(bench["info"]["registered"])


def _paged_budget(bench, limit: int, partitions: int) -> int:
    return bench["model"].page_budget * (limit + 1) * partitions


def _warm_budget(limit: int) -> int:
    return limit * (1 + len(REGIONS)) + 50


@pytest.fixture
def warm(bench):
    """The account index and scope are built before the measured call."""
    _get(bench["client"], f"{BASE}/accounts?limit=1")
    return bench


def test_seed_is_fast_enough(bench):
    assert bench["info"]["usage_rows"] == ACCOUNTS * USAGE_ROWS
    if ASSERT_TIMING:
        assert bench["seed_s"] < SEED_BUDGET_S, f"seeding took {bench['seed_s']:.1f} s"


def test_accounts_cold(bench):
    bench["model"].invalidate()
    data, log, _ = _measure("accounts (cold index)", lambda: _get(bench["client"], f"{BASE}/accounts"))
    n = _registered(bench)
    assert data["total"] == n and len(data["items"]) == 50
    # Scope ids (keys only) plus one BatchGet item per account from Accounts,
    # Summaries and AccountConfig: about 4 items per registered account.
    assert log.items_read <= 4 * n + 200, log.items_read
    assert log.count("BatchGetItem") <= 3 * (-(-n // 100)) + 10


def test_accounts_warm(warm):
    data, log, _ = _measure("accounts (warm)", lambda: _get(warm["client"], f"{BASE}/accounts"))
    assert len(data["items"]) == 50
    assert log.items_read <= _warm_budget(50)


def test_accounts_search(warm):
    data, log, _ = _measure("accounts?q=", lambda: _get(warm["client"], f"{BASE}/accounts?q=Account+0012&limit=200"))
    assert data["items"] and all("0012" in i["name"] for i in data["items"])
    assert log.items_read <= _warm_budget(200)


@pytest.mark.parametrize("label,params,partitions", [
    ("quotas (default)", "", len(fx.LEVELS)),
    ("quotas?level=critical", "?level=critical", 1),
    ("quotas?account_id=", f"?account_id={fx.account_id(0)}", len(REGIONS)),
])
def test_quotas(warm, label, params, partitions):
    data, log, _ = _measure(label, lambda: _get(warm["client"], f"{BASE}/quotas{params}"))
    assert data["items"]
    assert log.items_read <= _paged_budget(warm, 100, partitions) + 50


def test_quotas_total_comes_from_the_summary(warm):
    data = _get(warm["client"], f"{BASE}/quotas?level=critical")
    assert data["total"] == warm["info"]["quotas_by_level"]["critical"]


def test_summary(warm):
    data, log, _ = _measure("summary", lambda: _get(warm["client"], f"{BASE}/summary"))
    assert data["portfolio"]
    assert log.items_read <= _registered(warm) + 100


def test_records(warm):
    from app.read_model import PATH_STATUSES
    data, log, _ = _measure("records", lambda: _get(warm["client"], f"{BASE}/records"))
    assert len(data["items"]) == 100
    assert log.items_read <= _paged_budget(warm, 100, len(PATH_STATUSES)) + 50


def test_events(warm):
    from app.read_model import PATH_STATUSES
    data, log, _ = _measure("events", lambda: _get(warm["client"], f"{BASE}/events"))
    assert len(data["items"]) == 100
    assert log.items_read <= _paged_budget(warm, 100, len(PATH_STATUSES)) + 50


def test_events_for_one_account(warm):
    from app.read_model import PATH_STATUSES
    path = f"{BASE}/events?account_id={fx.account_id(0)}"
    data, log, _ = _measure("events?account_id=", lambda: _get(warm["client"], path))
    assert data["items"]
    assert log.items_read <= _paged_budget(warm, 100, len(PATH_STATUSES) + 1) + 50


def test_coverage(warm):
    data, log, _ = _measure("coverage", lambda: _get(warm["client"], f"{BASE}/coverage"))
    assert len(data["accounts"]) == 50
    assert data["summary"]["accounts"] == _registered(warm)
    assert log.items_read <= _warm_budget(50)


def test_coverage_next_page(warm):
    first = _get(warm["client"], f"{BASE}/coverage")
    path = f"{BASE}/coverage?next={quote(first['next'])}"
    data, log, _ = _measure("coverage (page 2)", lambda: _get(warm["client"], path))
    assert len(data["accounts"]) == 50
    assert log.items_read <= _warm_budget(50)


def test_export_quotas_first_rows(warm):
    def read_first_rows():
        resp = warm["client"].get(f"{BASE}/export?type=quotas", buffered=False)
        assert resp.status_code == 200
        lines = 0
        try:
            for chunk in resp.response:
                lines += (chunk if isinstance(chunk, str) else chunk.decode()).count("\n")
                if lines > EXPORT_ROWS:
                    break
        finally:
            resp.close()
        return lines

    lines, log, _ = _measure(f"export type=quotas ({EXPORT_ROWS} rows)", read_first_rows)
    assert lines > EXPORT_ROWS
    # Rows are merged from one stream per level, read 500 at a time.
    assert log.items_read <= EXPORT_ROWS + 500 * len(fx.LEVELS) + 50


def test_bulk_dry_run_all_accounts(warm):
    def dry_run():
        resp = warm["client"].post(f"{BASE}/bulk", json={"action": "collect_now", "dry_run": True})
        assert resp.status_code == 200, resp.get_data(as_text=True)
        return resp.get_json()

    data, log, _ = _measure("bulk dry_run (all accounts)", dry_run)
    assert data["accounts"] == _registered(warm) and data["targets"] == _registered(warm)
    assert "BatchWriteItem" not in log.ops()
    assert log.items_read <= _warm_budget(50)
