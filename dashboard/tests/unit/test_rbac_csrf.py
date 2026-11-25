"""Roles, CSRF and CORS, checked for every route in the URL map.

* Every POST rule under /api/v1/quotawarden-internal/: no session 401; a
  viewer or a user in no group 403; an Admin without or with a wrong
  X-QW-CSRF header 403; an Admin with the right header gets past the checks.
* Every rule with <account_id>: a malformed ID is 400, an unregistered one 404.
* CORS is off unless CORS_ORIGINS names explicit origins.
* The Cognito groups exist in 05-auth.yaml and deploy.sh adds admin to Admins.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests import fixtures_scale as fx
from tests.unit.cfn_yaml import load_cfn

INTERNAL = "/api/v1/quotawarden-internal/"
REPO = Path(__file__).resolve().parents[3]
ADMIN = ("QuotaWardenAdmins",)
VIEWER = ("QuotaWardenViewers",)
# A body that passes each route's own body checks, so scope checks are reached.
BODY = {"enforce": True, "custom_name": "Name", "quota_key": "L-1#x", "action": "collect_now",
        "dry_run": True}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("QUOTAWARDEN_PAUSED", raising=False)
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    with fx.scale_env(monkeypatch) as res:
        info = fx.seed(res, accounts=3)
        app = fx.make_app(fx.read_model(res))
        yield app, info["registered"][0]


def _rules(app, method):
    return sorted((r for r in app.url_map.iter_rules()
                   if method in r.methods and r.rule.startswith(INTERNAL)), key=lambda r: r.rule)


def _fill(rule, account_id):
    values = {"account_id": account_id, "region": "us-east-1", "tenant_id": "tenant-1",
              "batch_id": "00000000-0000-4000-8000-000000000001"}
    path = rule.rule
    for arg in rule.arguments:
        assert arg in values, f"no test value for <{arg}> in {rule.rule}"
        path = path.replace(f"<{arg}>", values[arg])
    return path


def _message(resp):
    return (resp.get_json() or {}).get("error", {}).get("message", "")


def test_post_rules_are_found(env):
    app, _ = env
    paths = {r.rule for r in _rules(app, "POST")}
    assert len(paths) >= 12
    for expected in ("bulk", "collect", "accounts/<account_id>/collect-now",
                     "accounts/<account_id>/regions/<region>/enable-am", "notifications/subscribe"):
        assert INTERNAL + expected in paths


def test_every_post_rule_needs_a_session(env):
    app, acct = env
    client = app.test_client()
    for rule in _rules(app, "POST"):
        resp = client.post(_fill(rule, acct), json=BODY)
        assert resp.status_code == 401, rule.rule


@pytest.mark.parametrize("groups", [VIEWER, ()], ids=["viewer", "no-group"])
def test_every_post_rule_refuses_non_admins(env, groups):
    app, acct = env
    client = fx.signed_in_client(app, groups=groups)
    for rule in _rules(app, "POST"):
        resp = client.post(_fill(rule, acct), json=BODY)
        assert resp.status_code == 403, rule.rule
        assert _message(resp) == "Admin role required", rule.rule


def test_every_post_rule_needs_the_csrf_header(env):
    app, acct = env
    missing = fx.signed_in_client(app, csrf=False)
    wrong = fx.signed_in_client(app, csrf=False)
    for rule in _rules(app, "POST"):
        path = _fill(rule, acct)
        for client, headers in ((missing, {}), (wrong, {"X-QW-CSRF": "not-the-token"})):
            resp = client.post(path, json=BODY, headers=headers)
            assert resp.status_code == 403, rule.rule
            assert _message(resp) == "CSRF token missing or invalid", rule.rule


def test_csrf_token_of_another_session_is_refused(env):
    app, acct = env
    other = fx.signed_in_client(app)
    client = fx.signed_in_client(app, csrf=False)
    resp = client.post(INTERNAL + "bulk", json=BODY,
                       headers={"X-QW-CSRF": other.environ_base["HTTP_X_QW_CSRF"]})
    assert resp.status_code == 403


def test_admin_with_csrf_gets_past_the_checks(env):
    app, acct = env
    client = fx.signed_in_client(app)
    for rule in _rules(app, "POST"):
        resp = client.post(_fill(rule, acct), json=BODY)
        assert resp.status_code not in (401, 403), f"{rule.rule}: {resp.status_code} {_message(resp)}"


def test_get_routes_need_no_csrf_and_viewers_can_read(env):
    app, _ = env
    client = fx.signed_in_client(app, groups=VIEWER, csrf=False)
    assert client.get(INTERNAL + "summary").status_code == 200
    me = client.get(INTERNAL + "me").get_json()
    assert me == {"user": "eng@example.com", "groups": ["QuotaWardenViewers"], "is_admin": False}
    admin = fx.signed_in_client(app).get(INTERNAL + "me").get_json()
    assert admin["is_admin"] is True


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_every_account_rule_validates_and_scopes_the_account(env, method):
    app, _ = env
    client = fx.signed_in_client(app)
    rules = [r for r in _rules(app, method) if "account_id" in r.arguments]
    assert rules
    for rule in rules:
        for account_id, expected in (("12345", 400), ("999999999999", 404)):
            path = _fill(rule, account_id)
            resp = client.open(path, method=method, json=BODY if method == "POST" else None)
            assert resp.status_code == expected, f"{method} {path}: {resp.status_code} {_message(resp)}"


# --- CORS -------------------------------------------------------------------------

def _cors_header(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("CORS_ORIGINS", raising=False)
    else:
        monkeypatch.setenv("CORS_ORIGINS", value)
    from app import create_app
    from tests.unit.test_internal_api_auth import TestConfig
    resp = create_app(TestConfig).test_client().get("/api/v1/health",
                                                    headers={"Origin": "https://dash.example.com"})
    return resp.headers.get("Access-Control-Allow-Origin")


@pytest.mark.parametrize("value", [None, "", "*", "https://dash.example.com,*"])
def test_cors_is_off_unless_explicit_origins_are_set(monkeypatch, value):
    assert _cors_header(monkeypatch, value) is None


def test_cors_allows_an_explicit_origin(monkeypatch):
    assert _cors_header(monkeypatch, "https://dash.example.com") == "https://dash.example.com"


# --- Cognito groups and deploy ------------------------------------------------------

def test_auth_template_defines_both_groups():
    tpl = load_cfn((REPO / "deploy/cloudformation/templates/05-auth.yaml").read_text())
    groups = {r["Properties"]["GroupName"]: r["Properties"] for r in tpl["Resources"].values()
              if r["Type"] == "AWS::Cognito::UserPoolGroup"}
    assert groups["QuotaWardenAdmins"]["Precedence"] == 1
    assert groups["QuotaWardenViewers"]["Precedence"] == 10
    assert {"AdminsGroupName", "ViewersGroupName"} <= set(tpl["Outputs"])


def test_deploy_adds_admin_to_the_admins_group():
    script = REPO / "deploy/scripts/deploy.sh"
    text = script.read_text()
    section = text[text.index("# 7. Create admin user"):text.index("# 8. ")]
    assert "admin-add-user-to-group" in section and "--group-name QuotaWardenAdmins" in section
    subprocess.run(["bash", "-n", str(script)], check=True)
