"""Dashboard at scale: one paged request per page, no per-account requests from the
browser, account search combobox, CSRF header, admin-only controls."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests import fixtures_scale as fx
from tests.unit.test_internal_api_auth import TestConfig

APP = Path(__file__).resolve().parents[2] / "app"
TEMPLATE = (APP / "templates/quotawarden_dashboard.html").read_text()
JS = (APP / "static/quotawarden.js").read_text()
COMPONENTS = (APP / "static/qw_components.js").read_text()
CSS = (APP / "static/quotawarden.css").read_text()
BASE = "/api/v1/quotawarden-internal"


def _rules():
    from app import create_app
    app = create_app(TestConfig)
    return {re.sub(r"<[^>]+>", "X", r.rule) for r in app.url_map.iter_rules()}


def test_no_per_account_fan_out_and_no_big_limits():
    assert not re.search(r"Promise\.all\(\s*\w+\.map", JS)
    assert "limit=500" not in JS and "limit: 500" not in JS
    # The old per-account records loop and the unpaged feeds are gone.
    assert not re.search(r"api\('/accounts/' \+ encodeURIComponent\(\w+\)\)", JS)
    assert "/quotas-overview" not in JS and "/recent-events" not in JS
    assert "S.records" not in JS and "allAccounts" not in JS


def test_every_api_path_is_a_registered_rule():
    rules = _rules()
    used = set(re.findall(r"(?:api\(|new Pager\()'(/[a-z\-/]+)", JS))
    assert {"/me", "/summary", "/events", "/quotas", "/accounts", "/records", "/coverage", "/bulk"} <= used
    for path in used:
        full = BASE + path
        assert any(rule.startswith(full.rstrip("/")) or full.startswith(rule.split("X")[0].rstrip("/"))
                   for rule in rules), path
    # Fetches outside api() (CSV export) hit a registered rule too.
    for path in re.findall(r"fetch\(BASE \+ '(/[a-z\-/]+)'", JS):
        assert BASE + path in rules, path


def test_pages_load_one_paged_list_each():
    pagers = dict(re.findall(r"(\w+): new Pager\('(/[a-z\-]+)'", JS))
    assert pagers == {"accounts": "/accounts", "quotas": "/quotas", "records": "/records",
                      "events": "/events", "coverage": "/coverage"}
    for limit in re.findall(r"\{ limit: (\d+)", JS):
        assert int(limit) <= 200


def test_overview_needs_at_most_three_calls():
    body = re.search(r"function loadOverview\(\) \{.*?\n    \}\n", JS, re.S).group(0)
    assert body.count("api(") <= 2  # events + (one account's top quotas), plus summary at start
    assert "limit: 4" in body


def test_non_get_requests_send_the_csrf_header():
    api = re.search(r"function api\(path, opts\) \{.*?\n    \}\n", JS, re.S).group(0)
    assert "X-QW-CSRF" in api and "csrfToken()" in api and "method !== 'GET'" in api
    assert "qw_csrf=" in JS


def test_hidden_account_select_is_kept_and_combobox_has_aria_roles():
    assert re.search(r'<select[^>]*id="fAccount"[^>]*\bhidden\b', TEMPLATE)
    assert re.search(r'<input[^>]*id="accInput"[^>]*role="combobox"', TEMPLATE)
    assert 'aria-controls="accList"' in TEMPLATE and 'aria-expanded="false"' in TEMPLATE
    assert re.search(r'id="accList"[^>]*role="listbox"', TEMPLATE)
    assert 'role="option"' in COMPONENTS and "aria-activedescendant" in COMPONENTS
    assert "$('#fAccount').addEventListener('change'" in JS
    assert "dispatchEvent" in COMPONENTS


def test_components_load_before_the_dashboard_script():
    a = TEMPLATE.index('<script src="{{ request.script_root }}/static/qw_components.js"></script>')
    b = TEMPLATE.index('<script src="{{ request.script_root }}/static/quotawarden.js"></script>')
    assert a < b


def test_no_inline_handlers_in_components():
    assert not re.search(r"""[`'"][^`'"]*<[a-z][^>]*\son[a-z]+=""", COMPONENTS)
    assert "javascript:" not in COMPONENTS
    assert "innerHTML" not in re.search(r"function esc\(.*?\n    \}\n", COMPONENTS, re.S).group(0)


def test_long_lists_are_virtualised():
    for container in ("custList", "qRows", "eRows", "rRows"):
        assert f"vlist('{container}'" in JS
    assert ".vlist{" in CSS


def test_viewers_see_admin_controls_disabled():
    assert "Admins only" in JS and "is_admin" in JS
    for el in ('id="collectBtn" data-admin', 'id="bulkBtn" data-admin', 'id="nAdd" data-admin'):
        assert el in TEMPLATE
    assert 'id="viewerNote" hidden' in TEMPLATE
    # Every POST the dashboard sends comes from a control marked admin-only.
    for action in ("collectAcc", "renameAcc", "renameTenant", "resolveRec", "reopenRec", "unsub", "am"):
        tags = re.findall(r'data-action="' + action + r'"[^>]*', JS)
        assert tags and all("adm(" in t for t in tags), action


def test_bulk_dialog_does_a_dry_run_first_and_polls_progress():
    for el in ('id="bulkDlg"', 'id="bkAction"', 'id="bkDry"', 'id="bkYes" disabled', 'id="bkProg"'):
        assert el in TEMPLATE
    assert "dry_run: dry" in JS and "run.dry_run = false" in JS
    assert "'/bulk/' + encodeURIComponent(requestId)" in JS


def test_collect_now_reports_the_real_status():
    assert "collect_status" in JS and "15000" in JS
    assert "'/collect-now'" in JS
    assert "setTimeout(loadAll" not in JS


def test_export_menu_has_types():
    for t in ("quotas", "records", "accounts"):
        assert f'data-action="export" data-v="{t}"' in TEMPLATE
    assert "type: type" in JS


def test_dashboard_text_has_no_release_wording():
    for text in (JS, COMPONENTS, TEMPLATE, CSS):
        assert not re.search(r"\bv\d+\.\d+", text)
        assert "preview" not in text.lower() and "classic" not in text.lower()


@pytest.fixture
def env(monkeypatch):
    with fx.scale_env(monkeypatch) as res:
        fx.register(res, "111111111111")
        fx.put(res, "QuotaWardenAccountConfig", {
            "account_id": "111111111111", "custom_name": "Payments", "enabled_regions": "us-west-2,us-east-1, eu-west-1",
            "assessment_total": 40, "assessment_managed_auto_adjust": 12, "assessment_unmanaged_in_use": "3",
            "last_checked": "2026-01-01T00:00:00Z"})
        model = fx.read_model(res)
        app = fx.make_app(model)
        yield fx.signed_in_client(app)


def test_account_list_carries_what_the_account_row_shows(env):
    data = env.get(f"{BASE}/accounts").get_json()
    item = data["items"][0]
    assert item["custom_name"] == "Payments"
    assert item["enabled_regions"] == ["eu-west-1", "us-east-1", "us-west-2"]
    assert item["assessment"]["total"] == 40 and item["assessment"]["unmanaged_in_use"] == 3
    assert item["assessment"]["unmanaged"] == 0
    assert item["last_checked"] == "2026-01-01T00:00:00Z"
    assert "problems" in item


def test_region_list_accepts_lists_and_ignores_other_types():
    from app.read_model import _region_list
    assert _region_list(["b", " a ", ""]) == ["a", "b"]
    assert _region_list({"x"}) == ["x"]
    assert _region_list(None) == [] and _region_list(5) == []
