"""Read API: shapes, paging, validation, scope, totals, 503 and streamed export."""

from __future__ import annotations

import csv
import io
import logging

import pytest

from app.read_model import ReadFailed
from tests import fixtures_scale as fx

BASE = "/api/v1/quotawarden-internal"
LIST_ROUTES = ("accounts", "quotas", "summary", "records", "events", "coverage", "export")


@pytest.fixture(scope="module")
def shared_seed():
    """One 60-account seed (more than 500 usage rows) for the read-only tests."""
    mp = pytest.MonkeyPatch()
    try:
        with fx.scale_env(mp) as res:
            yield res, fx.seed(res, accounts=60)
    finally:
        mp.undo()


def _env(res, info):
    model = fx.read_model(res)
    app = fx.make_app(model)
    return res, info, model, app, fx.signed_in_client(app)


@pytest.fixture
def env(shared_seed):
    return _env(*shared_seed)


def _walk(client, path, key="items", limit=None):
    rows, url, pages = [], path, 0
    while True:
        resp = client.get(url)
        assert resp.status_code == 200, resp.get_data(as_text=True)
        data = resp.get_json()
        rows.extend(data[key])
        pages += 1
        if not data["next"]:
            return rows, pages
        sep = "&" if "?" in path else "?"
        from urllib.parse import quote
        url = f"{path}{sep}next={quote(data['next'])}"
        assert pages < 200


@pytest.mark.parametrize("route", LIST_ROUTES)
def test_routes_need_a_session(env, route):
    _, _, _, app, _ = env
    assert app.test_client().get(f"{BASE}/{route}").status_code == 401


def test_accounts_shape_paging_and_no_secrets(env):
    _, info, _, _, client = env
    first = client.get(f"{BASE}/accounts?limit=10").get_json()
    assert first["total"] == len(info["registered"])
    item = first["items"][0]
    for key in ("account_id", "name", "status", "am_mode", "worst_level", "counts", "last_collected_at"):
        assert key in item
    rows, pages = _walk(client, f"{BASE}/accounts?limit=10")
    assert pages == -(-len(info["registered"]) // 10)
    assert sorted(r["account_id"] for r in rows) == sorted(info["registered"])
    body = client.get(f"{BASE}/accounts?limit=200").get_data(as_text=True)
    assert fx.FAKE_EXTERNAL_ID_CT not in body and fx.FAKE_ROLE_NAME not in body
    assert "external_id_ct" not in body and "role_arn" not in body


def test_accounts_search_and_filters(env):
    _, info, _, _, client = env
    data = client.get(f"{BASE}/accounts?q=account%2000014").get_json()
    assert [r["account_id"] for r in data["items"]] == [fx.account_id(14)]
    paused = client.get(f"{BASE}/accounts?status=paused&limit=200").get_json()
    assert paused["items"] and {r["status"] for r in paused["items"]} == {"paused"}
    assert client.get(f"{BASE}/accounts?status=removed").status_code == 400
    assert client.get(f"{BASE}/accounts?level=nope").status_code == 400


@pytest.mark.parametrize("route", ("accounts", "quotas", "records", "events", "coverage"))
def test_limit_and_cursor_validation(env, route):
    _, _, _, _, client = env
    assert client.get(f"{BASE}/{route}?limit=201").status_code == 400
    assert client.get(f"{BASE}/{route}?limit=0").status_code == 400
    assert client.get(f"{BASE}/{route}?limit=x").status_code == 400
    assert client.get(f"{BASE}/{route}?next=not-a-cursor").status_code == 400


@pytest.mark.parametrize("route", ("quotas", "records", "events", "coverage", "export"))
def test_account_param_is_validated_and_scoped(env, route):
    _, info, _, _, client = env
    removed = next(a for a in info["accounts"] if a not in info["registered"])
    assert client.get(f"{BASE}/{route}?account_id=12345").status_code == 400
    assert client.get(f"{BASE}/{route}?account_id=999999999999").status_code == 404
    assert client.get(f"{BASE}/{route}?account_id={removed}").status_code == 404
    assert client.get(f"{BASE}/{route}?account_id={info['registered'][0]}").status_code == 200


@pytest.mark.parametrize("path", ("accounts/{a}/regions", "accounts/{a}", "accounts/{a}/report",
                                  "assessment/{a}", "assessment/{a}/export"))
def test_path_account_is_validated_and_scoped(env, path):
    _, info, _, _, client = env
    assert client.get(f"{BASE}/" + path.format(a="12345")).status_code == 400
    assert client.get(f"{BASE}/" + path.format(a="999999999999")).status_code == 404
    assert client.get(f"{BASE}/" + path.format(a=info["registered"][0])).status_code == 200


def test_quotas_totals_from_summaries_with_many_rows(env):
    _, info, _, _, client = env
    total_rows = sum(info["quotas_by_level"].values())
    assert total_rows > 500
    data = client.get(f"{BASE}/quotas?limit=200").get_json()
    assert data["total"] == total_rows
    assert len(data["items"]) == 200 and data["next"]
    crit = client.get(f"{BASE}/quotas?level=critical&limit=5").get_json()
    assert crit["total"] == info["quotas_by_level"]["critical"]
    rows, _ = _walk(client, f"{BASE}/quotas?level=critical,warning&limit=50")
    assert len(rows) == info["quotas_by_level"]["critical"] + info["quotas_by_level"]["warning"]
    assert {"level", "utilization_pct", "recommendation", "account_name", "quota_code"} <= set(rows[0])


def test_quotas_filters(env):
    _, info, _, _, client = env
    aid = info["registered"][4]
    rows, _ = _walk(client, f"{BASE}/quotas?account_id={aid}&limit=3")
    assert len(rows) == 10 and {r["account_id"] for r in rows} == {aid}
    reg = client.get(f"{BASE}/quotas?region=eu-west-1&limit=200").get_json()
    assert reg["items"] and {r["region"] for r in reg["items"]} == {"eu-west-1"}
    assert reg["total"] is None  # not cheap with a region filter
    svc = client.get(f"{BASE}/quotas?service=lambda&limit=200").get_json()
    assert svc["items"] and {r["service_code"] for r in svc["items"]} == {"lambda"}
    q = client.get(f"{BASE}/quotas?q=concurrent%20executions&limit=200").get_json()
    assert q["items"] and all("Concurrent" in r["quota_name"] for r in q["items"])
    assert client.get(f"{BASE}/quotas?region=Mars").status_code == 400
    assert client.get(f"{BASE}/quotas?service=EC2%20x").status_code == 400
    assert client.get(f"{BASE}/quotas?level=bad").status_code == 400
    # Over-long values are rejected by length before the format check.
    assert client.get(f"{BASE}/quotas?region=us-{'east-' * 400}1").status_code == 400
    assert client.get(f"{BASE}/quotas?service={'a' * 65}").status_code == 400
    assert client.get(f"{BASE}/quotas?account_id={'1' * 13}").status_code == 400


def test_summary_freshness_falls_back_to_account_updates(env):
    _, _, _, _, client = env
    data = client.get(f"{BASE}/summary").get_json()
    assert data["last_collection"]  # newest AccountConfig last_updated
    assert data["freshness"]["status"] in ("fresh", "stale")


def test_records_and_events(env):
    _, info, _, _, client = env
    rows, pages = _walk(client, f"{BASE}/records?limit=20")
    assert pages > 1 and len(rows) == sum(info["records_by_path_status"].values())
    assert {"display_label", "display_color", "customer_name"} <= set(rows[0])
    alerts = client.get(f"{BASE}/records?path_status=unhappy_path_alert&limit=200").get_json()
    assert {r["path_status"] for r in alerts["items"]} == {"unhappy_path_alert"}
    assert client.get(f"{BASE}/records?path_status=bogus").status_code == 400
    aid = info["registered"][0]
    events = client.get(f"{BASE}/events?account_id={aid}&limit=50").get_json()["items"]
    assert {e["source"] for e in events} == {"HealthEvents", "QuotaWardenRecords"}
    for key in ("timestamp", "account_id", "event_type", "description", "region", "status", "source",
                "details", "customer_name"):
        assert key in events[0]
    since = client.get(f"{BASE}/events?since=2030-01-01T00:00:00Z").get_json()
    assert since["items"] == []
    assert client.get(f"{BASE}/events?since=tomorrow").status_code == 400


def test_coverage_grouped_problems_first(env):
    _, info, _, _, client = env
    data = client.get(f"{BASE}/coverage?limit=5").get_json()
    assert data["summary"]["accounts"] == len(info["registered"])
    assert data["summary"]["regions_incomplete"] == info["coverage"]["incomplete"]
    assert data["accounts"][0]["problems"] >= 1
    assert data["accounts"][0]["regions"][0]["status"] != "complete"
    assert data["next"]
    only = client.get(f"{BASE}/coverage?status=incomplete&limit=200").get_json()
    assert only["accounts"] and all(a["problems"] > 0 for a in only["accounts"])
    assert all(r["status"] != "complete" for a in only["accounts"] for r in a["regions"])
    assert client.get(f"{BASE}/coverage?status=weird").status_code == 400


def test_account_regions(env):
    _, info, _, _, client = env
    data = client.get(f"{BASE}/accounts/{info['registered'][0]}/regions").get_json()
    assert [r["region"] for r in data["regions"]] == sorted(fx.REGIONS)


def _csv(resp):
    return list(csv.reader(io.StringIO(resp.get_data(as_text=True))))


def test_export_marks_truncation_at_the_deadline(env, monkeypatch, caplog):
    _, _, model, _, client = env
    from app.read_model import Deadline
    # Expire only the export's own budget; the scope read must still succeed
    # (a failed scope read is a 503, not an empty export).
    monkeypatch.setattr(model, "export_deadline", lambda: Deadline(0))
    with caplog.at_level(logging.WARNING):
        rows = _csv(client.get(f"{BASE}/export?type=quotas"))
    assert rows[-1][0] == "#truncated" and rows[-1][2] == "time_limit"
    assert int(rows[-1][1]) == len(rows) - 2
    assert "QW_EXPORT_TRUNCATED" in caplog.text and "reason=time_limit" in caplog.text


def test_complete_export_ends_with_the_row_count(env, caplog):
    _, info, _, _, client = env
    with caplog.at_level(logging.INFO):
        rows = _csv(client.get(f"{BASE}/export?type=quotas"))
    assert rows[0][0] == "account_id"
    assert rows[-1] == ["#rows", str(len(rows) - 2)]
    assert not any(r and r[0] == "#truncated" for r in rows)
    assert "QW_EXPORT_COMPLETE" in caplog.text
    accounts = _csv(client.get(f"{BASE}/export"))
    assert accounts[-1] == ["#rows", str(len(info["registered"]))]


def _broken_rows(n, exc):
    for i in range(n):
        yield [str(i)]
    raise exc


@pytest.mark.parametrize("exc, reason", [
    (RuntimeError("boom"), "error"),
    (ReadFailed("ServiceQuotas", "ProvisionedThroughputExceededException"), "read_failed"),
])
def test_export_failure_mid_stream_ends_with_the_error_marker(env, caplog, exc, reason):
    _, _, _, app, _ = env
    from app.api.read_api import csv_stream
    with app.test_request_context("/x"), caplog.at_level(logging.WARNING):
        resp = csv_stream(["n"], _broken_rows(1203, exc), "/x")
        text = "".join(resp.response)
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[-1] == ["#truncated", "1203", reason]
    assert "QW_EXPORT_TRUNCATED" in caplog.text and f"reason={reason}" in caplog.text


def test_export_budget_is_its_own_and_capped():
    import inspect
    from app.read_model import MAX_EXPORT_DEADLINE_SECONDS, ReadModel
    res = object()
    assert ReadModel(res, export_deadline_s=840).export_deadline().seconds == 840.0
    assert ReadModel(res, export_deadline_s=99999).export_deadline_s == MAX_EXPORT_DEADLINE_SECONDS
    # The request budget stays at most 50 s; only exports get the long one.
    assert ReadModel(res, deadline_s=99999).deadline().seconds == 50.0
    assert ReadModel(res).export_deadline_s == 50.0
    from app import read_model
    assert '_float("QW_EXPORT_DEADLINE_SECONDS", EXPORT_DEADLINE_SECONDS)' in inspect.getsource(read_model)


# --- thin wrappers keep their older keys -------------------------------------------

def test_quotas_overview_wrapper(env):
    _, info, _, _, client = env
    data = client.get(f"{BASE}/quotas-overview?limit=50").get_json()
    assert set(data) >= {"overview", "quotas", "pagination", "filters"}
    assert data["overview"]["level_counts"]["critical"] == info["quotas_by_level"]["critical"]
    assert len(data["quotas"]) == 50 and data["pagination"]["next"]
    assert client.get(f"{BASE}/quotas-overview?limit=500").status_code == 400


def test_recent_events_wrapper(env):
    _, info, _, _, client = env
    data = client.get(f"{BASE}/recent-events?limit=5").get_json()
    assert len(data["events"]) == 5 and data["pagination"]["next"]
    assert client.get(f"{BASE}/recent-events?account_id=999999999999").status_code == 404


def test_account_records_wrapper(env):
    _, info, _, _, client = env
    data = client.get(f"{BASE}/accounts/{info['registered'][0]}").get_json()
    assert data["total"] == 2 and data["records"][0]["display_label"]


# --- API-key routes -------------------------------------------------------------------

def test_api_key_routes(env):
    _, info, _, app, _ = env
    c = app.test_client()
    h = {"X-API-Key": "test-api-key"}
    s = c.get("/api/v1/quotawarden/summary", headers=h)
    assert s.status_code == 200
    body = s.get_data(as_text=True)
    assert s.get_json()["summary"]["total_accounts"] == len(info["registered"])
    assert fx.FAKE_EXTERNAL_ID_CT not in body and fx.FAKE_ROLE_NAME not in body
    assert c.get(f"/api/v1/accounts/{info['registered'][0]}/quotawarden", headers=h).status_code == 200
    assert c.get("/api/v1/accounts/999999999999/quotawarden", headers=h).status_code == 404
    exp = c.get("/api/v1/quotawarden/export", headers=h)
    assert exp.status_code == 200 and exp.is_streamed
    assert len(_csv(exp)) - 2 == sum(info["records_by_path_status"].values())
