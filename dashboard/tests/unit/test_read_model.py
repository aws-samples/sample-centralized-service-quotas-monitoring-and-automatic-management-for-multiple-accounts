"""ReadModel: paged key reads, signed cursors, fallbacks and failure mode."""

from __future__ import annotations

import json
import threading

import pytest

from app.read_model import CursorError, ReadFailed, ReadModel
from tests import fixtures_scale as fx


@pytest.fixture(scope="module")
def env():
    """One 40-account seed shared by this module; tests that change data restore it."""
    mp = pytest.MonkeyPatch()
    try:
        with fx.scale_env(mp) as res:
            yield res, fx.seed(res, accounts=40)
    finally:
        mp.undo()


def _scope(info):
    return frozenset(info["registered"])


def _all_pages(fetch):
    rows, cursor, pages = [], None, 0
    while True:
        page = fetch(cursor)
        rows.extend(page.items)
        pages += 1
        if not page.next:
            return rows, pages
        cursor = page.next
        assert pages < 500


# --- registry and index -------------------------------------------------------

def test_registered_ids_are_active_and_paused_only(env):
    res, info = env
    model = fx.read_model(res)
    assert model.registered_ids() == frozenset(info["registered"])
    removed = set(info["accounts"]) - set(info["registered"])
    assert removed and not (removed & model.registered_ids())


def test_account_index_never_carries_secrets(env):
    res, info = env
    model = fx.read_model(res)
    with fx.count_calls() as log:
        index = model.account_index(model.registered_ids())
    assert len(index) == len(info["registered"])
    blob = json.dumps(index, default=str)
    assert fx.FAKE_EXTERNAL_ID_CT not in blob
    assert fx.FAKE_ROLE_NAME not in blob
    assert "BatchGetItem" in log.ops() and "Scan" not in log.ops()


def test_accounts_projection_excludes_secret_attributes():
    from app.read_model import ACCOUNTS_FIELDS
    assert "external_id_ct" not in ACCOUNTS_FIELDS
    assert "role_arn" not in ACCOUNTS_FIELDS


def test_account_index_is_cached_and_single_flight(env):
    res, info = env
    model = fx.read_model(res)
    ids = model.registered_ids()
    calls = []
    original = model.batch_get

    def counting(*a, **k):
        calls.append(a[0])
        return original(*a, **k)
    model.batch_get = counting
    threads = [threading.Thread(target=model.account_index, args=(ids,)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # One build for 8 threads; the registry comes from the ByStatus index,
    # never a BatchGet on the Accounts base table.
    assert calls.count("Summaries") == 1 and "Accounts" not in calls
    model.invalidate("index")
    model.account_index(ids)
    assert calls.count("Summaries") == 2 and "Accounts" not in calls


# --- accounts list and search ----------------------------------------------------

def test_list_accounts_pages_and_totals(env):
    res, info = env
    model = fx.read_model(res)
    index = model.account_index(model.registered_ids())
    rows, pages = _all_pages(lambda c: model.list_accounts(index, limit=7, cursor=c))
    assert pages > 1
    assert sorted(e["account_id"] for e in rows) == sorted(info["registered"])
    first = model.list_accounts(index, limit=7)
    assert first.total == len(info["registered"])


def test_search_is_multi_word_and_ranked(env):
    res, info = env
    model = fx.read_model(res)
    index = model.account_index(model.registered_ids())
    page = model.list_accounts(index, q="ACCOUNT 0001", limit=50)
    assert page.items and all("0001" in e["name"] for e in page.items)
    # Every word must match (AND), across id, name, customer and tenant.
    page = model.list_accounts(index, q="0001 tenant t4", limit=50)
    assert [e["account_id"] for e in page.items] == [fx.account_id(14)]
    ranked = model.list_accounts(index, limit=50).items
    from app.read_model import HEALTH_RANK
    ranks = [HEALTH_RANK[e["health"]] for e in ranked]
    assert ranks == sorted(ranks)
    assert ranked[0]["health"] == "access"  # access problems come first


def test_search_caps_at_limit_with_total(env):
    from app.read_model import _index_entry
    res, _ = env
    model = fx.read_model(res)
    index = [_index_entry(fx.account_id(i), {"name": f"Account {i:05d}"}, None, None) for i in range(260)]
    page = model.list_accounts(index, q="account", limit=200)
    assert len(page.items) == 200
    assert page.total == 260
    assert page.next


# --- cursors ------------------------------------------------------------------------

def test_tampered_or_foreign_cursor_is_rejected(env):
    res, info = env
    model = fx.read_model(res)
    scope = _scope(info)
    page = model.quotas(scope, limit=5)
    assert page.next
    with pytest.raises(CursorError):
        model.quotas(scope, limit=5, cursor=page.next[:-3] + "abc")
    with pytest.raises(CursorError):
        model.quotas(scope, levels=["critical"], limit=5, cursor=page.next)
    other = ReadModel(res, fx.PREFIX, secret="another-secret", region_allowlist=fx.REGIONS)  # nosec B106 - test fixture, not a credential
    with pytest.raises(CursorError):
        other.quotas(scope, limit=5, cursor=page.next)


def test_cursor_needs_a_signing_secret(env):
    res, info = env
    model = ReadModel(res, fx.PREFIX, secret="", region_allowlist=fx.REGIONS)  # nosec B106 - test fixture, not a credential
    with pytest.raises(RuntimeError):
        model.quotas(_scope(info), limit=1)


# --- quotas ---------------------------------------------------------------------------

def test_quotas_merge_levels_highest_first_without_duplicates(env):
    res, info = env
    model = fx.read_model(res)
    scope = _scope(info)
    rows, pages = _all_pages(lambda c: model.quotas(scope, limit=50, cursor=c))
    assert pages > 1
    keys = [(r["pk"], r["sk"]) for r in rows]
    assert len(keys) == len(set(keys)) == len(info["registered"]) * 10
    pcts = [float(r["utilization_pct"]) for r in rows]
    assert pcts == sorted(pcts, reverse=True)


def test_quotas_level_filter_and_total(env):
    res, info = env
    model = fx.read_model(res)
    scope = _scope(info)
    index = model.account_index(scope)
    rows, _ = _all_pages(lambda c: model.quotas(scope, levels=["critical"], limit=100, cursor=c))
    assert {r["usage_pk"] for r in rows} == {"critical"}
    assert len(rows) == info["quotas_by_level"]["critical"]
    assert model.quota_total(index, ["critical"]) == info["quotas_by_level"]["critical"]


def test_quotas_for_one_account_use_its_partitions(env):
    res, info = env
    model = fx.read_model(res)
    aid = info["registered"][3]
    with fx.count_calls() as log:
        rows, _ = _all_pages(lambda c: model.quotas(_scope(info), account_id=aid, limit=4, cursor=c))
    assert len(rows) == 10 and {r["account_id"] for r in rows} == {aid}
    assert set(log.ops()) == {"Query"}
    regional, _ = _all_pages(lambda c: model.quotas(_scope(info), account_id=aid, region="eu-west-1",
                                                     limit=50, cursor=c))
    assert regional and {r["region"] for r in regional} == {"eu-west-1"}


def test_quotas_skip_out_of_scope_accounts(env):
    res, info = env
    model = fx.read_model(res)
    removed = set(info["accounts"]) - set(info["registered"])
    rows, _ = _all_pages(lambda c: model.quotas(_scope(info), limit=200, cursor=c))
    assert not ({r["account_id"] for r in rows} & removed)


def test_page_budget_returns_partial_results_and_resumes(env):
    res, info = env
    model = fx.read_model(res, page_budget=1)
    scope = _scope(info)
    target = info["registered"][5]
    page = model.quotas(scope, q=target, limit=50)
    assert page.partial and page.next
    rows, _ = _all_pages(lambda c: model.quotas(scope, q=target, limit=50, cursor=c))
    assert len(rows) == 10 and {r["account_id"] for r in rows} == {target}


# --- summaries --------------------------------------------------------------------

def test_portfolio_summary_from_row(env):
    res, info = env
    model = fx.read_model(res)
    summary = model.portfolio_summary(model.account_index(model.registered_ids()))
    assert summary["source"] == "summary"
    assert summary["quotas_by_level"]["critical"] == info["quotas_by_level"]["critical"]


def test_portfolio_summary_falls_back_when_row_missing(env):
    res, info = env
    table = res.Table(fx.PREFIX + "Summaries")
    key = {"scope": "portfolio", "kind": "summary"}
    row = table.get_item(Key=key)["Item"]
    table.delete_item(Key=key)
    try:
        model = fx.read_model(res)
        summary = model.portfolio_summary(model.account_index(model.registered_ids()))
    finally:
        table.put_item(Item=row)
    assert summary["source"] == "computed"
    for level in fx.LEVELS:
        assert summary["quotas_by_level"][level] == info["quotas_by_level"][level]
        assert summary["accounts_by_level"][level] == info["accounts_by_level"][level]
    assert summary["coverage"] == info["coverage"]
    # records counts come from Select=COUNT queries; not scoped, so all seeded records.
    assert sum(summary["records_by_path_status"].values()) == info["records"]


def test_top_quotas_are_critical_first(env):
    res, info = env
    model = fx.read_model(res)
    top = model.top_quotas(_scope(info), 10)
    assert top and top[0]["usage_pk"] == "critical"
    pcts = [float(r["utilization_pct"]) for r in top if r["usage_pk"] == "critical"]
    assert pcts == sorted(pcts, reverse=True)


# --- records, events, coverage, regions ----------------------------------------------------

def test_records_by_status_account_and_merged(env):
    res, info = env
    model = fx.read_model(res)
    scope = _scope(info)
    alerts, _ = _all_pages(lambda c: model.records(scope, path_status="unhappy_path_alert", limit=3, cursor=c))
    assert alerts and {r["path_status"] for r in alerts} == {"unhappy_path_alert"}
    assert len(alerts) == info["records_by_path_status"]["unhappy_path_alert"]
    aid = info["registered"][0]
    mine = model.records(scope, account_id=aid, limit=50).items
    assert len(mine) == 2 and {r["account_id"] for r in mine} == {aid}
    merged, pages = _all_pages(lambda c: model.records(scope, limit=7, cursor=c))
    assert pages > 1 and len(merged) == sum(info["records_by_path_status"].values())
    times = [r["last_updated"] for r in merged]
    assert times == sorted(times, reverse=True)


def test_events_for_an_account_merge_health_and_records(env):
    res, info = env
    model = fx.read_model(res)
    aid = info["registered"][2]
    rows, _ = _all_pages(lambda c: model.events(_scope(info), account_id=aid, limit=1, cursor=c))
    assert sorted(r["_kind"] for r in rows) == ["health", "record", "record"]
    portfolio = model.events(_scope(info), limit=10).items
    assert portfolio and {r["_kind"] for r in portfolio} == {"record"}


def test_coverage_lists_problem_accounts_first(env):
    res, info = env
    model = fx.read_model(res)
    index = model.account_index(model.registered_ids())
    page = model.coverage(index, limit=5)
    problems = {a for a, _ in info["incomplete_regions"]} & set(info["registered"])
    assert problems
    assert {e["account_id"] for e in page.items[:len(problems)]} <= problems | set()
    assert page.items[0]["problems"] >= 1
    only = model.coverage(index, status="incomplete", limit=50)
    assert {e["account_id"] for e in only.items} == problems
    assert set(page.extra["regions"]) == {e["account_id"] for e in page.items}


def test_account_regions_attach_summary_rows(env):
    res, info = env
    model = fx.read_model(res)
    regions = model.account_regions(info["registered"][0])
    assert [r["region"] for r in regions] == sorted(fx.REGIONS)
    assert all("summary" in r and "counts" in r["summary"] for r in regions)


def test_account_usage_rows_include_every_region(env):
    res, info = env
    model = fx.read_model(res)
    rows = model.account_usage_rows(info["registered"][0])
    assert len(rows) == 10


# --- writes and failures --------------------------------------------------------------

def test_put_requests_and_progress(env):
    res, info = env
    model = fx.read_model(res)
    items = [{"request_id": "11111111-2222-3333-4444-555555555555", "target": f"{a}#us-east-1",
              "status": "pending", "requested_at": "2026-01-01T00:00:00+00:00", "action": "enable"}
             for a in info["registered"][:30]]
    with fx.count_calls() as log:
        assert model.put_requests(items) == 30
    assert set(log.ops()) == {"BatchWriteItem"}
    progress = model.request_progress(items[0]["request_id"])
    assert len(progress) == 30 and {p["status"] for p in progress} == {"pending"}


def test_missing_table_raises_read_failed(env):
    res, info = env
    model = ReadModel(res, "missing-", secret=fx.SECRET, region_allowlist=fx.REGIONS)
    with pytest.raises(ReadFailed) as exc:
        model.registered_ids()
    assert exc.value.source == "Accounts"
    with pytest.raises(ReadFailed):
        model.quotas(_scope(info), limit=5)


def test_table_names_honour_env(monkeypatch, env):
    res, info = env
    model = fx.read_model(res)
    assert model.table_name("Accounts") == fx.PREFIX + "Accounts"
    monkeypatch.setenv("TABLE_ACCOUNTS", "custom-accounts")
    monkeypatch.setenv("USAGE_INDEX_NAME", "OtherIndex")
    assert model.table_name("Accounts") == "custom-accounts"
    assert model.table_name("ServiceQuotas") == fx.PREFIX + "ServiceQuotas"
    assert ReadModel.usage_index_name() == "OtherIndex"


@pytest.mark.allow_from_env
def test_from_env_reads_settings(monkeypatch, env):
    monkeypatch.setenv("QW_PAGE_BUDGET", "2")
    monkeypatch.setenv("QW_REQUEST_DEADLINE_SECONDS", "500")
    model = ReadModel.from_env(secret="s")  # nosec B106 - test fixture, not a credential
    assert model.page_budget == 2
    assert model.deadline_s == 50.0  # hard maximum
    assert model.prefix == fx.PREFIX
    assert set(model.region_allowlist) == set(fx.REGIONS)
