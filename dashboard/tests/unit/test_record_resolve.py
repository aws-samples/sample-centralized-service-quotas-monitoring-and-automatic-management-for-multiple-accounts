"""Manual 'Mark resolved' on an Action required quota record.

The resolution is stored on QuotaWarden's own record, holds across collection
cycles while AWS returns the same event version, and reopens on a new version.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.services.unhappy_path_processor import UnhappyPathProcessor
from tests.unit.test_internal_api_auth import TestConfig, sign_in

ACCT = "123456789012"
QKEY = "vpc#VPCs per Region#us-east-1"
BASE = f"/api/v1/quotawarden-internal/accounts/{ACCT}/records"


def _event():
    return {
        "event_arn": "arn:aws:health:us-east-1::event/SQ/1",
        "event_type_code": "AWS_SERVICEQUOTAS_APPROACHING_THRESHOLD",
        "status_code": "closed",
        "region": "us-east-1",
        "start_time": "2026-09-02T17:30:21+00:00",
        "affected_entities": [{"service_code": "vpc", "quota_name": "VPCs per Region",
                               "utilization_pct": 100.0, "region": "us-east-1"}],
    }


def _proc(existing):
    db = MagicMock()
    db.get_item.return_value = existing
    proc = UnhappyPathProcessor(db, "https://hooks.slack.com/x", MagicMock())
    proc._send_slack_notification = MagicMock()
    return proc, db


def test_cycle_keeps_a_manual_resolution_for_the_same_event_version():
    proc, _db = _proc({"path_status": "unhappy_path_resolved", "resolved_version": "v1", "notified_version": "v1"})
    rec = proc.process_event(ACCT, _event(), "Acme", notify=False, notified_version="v1")
    assert rec["path_status"] == "unhappy_path_resolved"


def test_cycle_keeps_resolution_and_sends_nothing_even_if_asked_to_notify():
    proc, _db = _proc({"path_status": "unhappy_path_resolved", "resolved_version": "v1", "notified_version": "v1"})
    rec = proc.process_event(ACCT, _event(), "Acme", notify=True, notified_version="v1", channels={"slack", "jira"})
    assert rec["path_status"] == "unhappy_path_resolved"
    proc._send_slack_notification.assert_not_called()


def test_new_event_version_reopens_the_record():
    proc, _db = _proc({"path_status": "unhappy_path_resolved", "resolved_version": "v1", "notified_version": "v1"})
    rec = proc.process_event(ACCT, _event(), "Acme", notify=False, notified_version="v2")
    assert rec["path_status"] == "unhappy_path_alert"
    assert rec["resolved_version"] is None and rec.get("reopened_at")


def test_record_never_resolved_stays_action_required():
    proc, _db = _proc({"path_status": "unhappy_path_alert", "notified_version": "v1"})
    rec = proc.process_event(ACCT, _event(), "Acme", notify=False, notified_version="v1")
    assert rec["path_status"] == "unhappy_path_alert"
    assert "resolved_version" not in rec


# --- API ----------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    from app import create_app
    import app.api.quotawarden as qg

    db = MagicMock()
    monkeypatch.setattr(qg, "_get_db_client", lambda: db)
    monkeypatch.setattr("app.api.guards.registered_account_ids", lambda: frozenset({ACCT}))
    c = sign_in(create_app(TestConfig).test_client())
    c.db = db
    return c


def test_resolve_requires_sign_in():
    from app import create_app
    r = create_app(TestConfig).test_client().post(BASE + "/resolve", json={"quota_key": QKEY})
    assert r.status_code in (302, 401)


def test_resolve_marks_record_and_keeps_event_version(client):
    client.db.get_item.return_value = {"account_id": ACCT, "quota_key": QKEY,
                                       "path_status": "unhappy_path_alert", "notified_version": "v1"}
    r = client.post(BASE + "/resolve", json={"quota_key": QKEY, "note": "Raised to 20 <b>ok</b>\x07"})
    assert r.status_code == 200
    key, update = client.db.merge_item.call_args[0][1], client.db.merge_item.call_args[0][2]
    assert key == {"account_id": ACCT, "quota_key": QKEY}
    assert update["path_status"] == "unhappy_path_resolved"
    assert update["resolved_version"] == "v1"
    assert update["resolved_note"] == "Raised to 20 ok"
    assert update["resolved_by"]


@pytest.mark.parametrize("status", ["unhappy_path_resolved", "happy_path_resolved", "needs_investigation"])
def test_resolve_only_from_action_required(client, status):
    client.db.get_item.return_value = {"path_status": status}
    assert client.post(BASE + "/resolve", json={"quota_key": QKEY}).status_code == 409
    client.db.merge_item.assert_not_called()


@pytest.mark.parametrize("body", [{}, {"quota_key": ""}, {"quota_key": 5}, {"quota_key": QKEY, "note": "x" * 501},
                                  {"quota_key": QKEY, "note": ["a"]}])
def test_resolve_validates_input(client, body):
    assert client.post(BASE + "/resolve", json=body).status_code == 400


def test_resolve_unknown_record_is_404(client):
    client.db.get_item.return_value = None
    assert client.post(BASE + "/resolve", json={"quota_key": QKEY}).status_code == 404


def test_bad_account_id_rejected(client):
    r = client.post("/api/v1/quotawarden-internal/accounts/12/records/resolve", json={"quota_key": QKEY})
    assert r.status_code == 400


def test_reopen_returns_to_action_required(client):
    client.db.get_item.return_value = {"path_status": "unhappy_path_resolved", "resolved_version": "v1"}
    assert client.post(BASE + "/reopen", json={"quota_key": QKEY}).status_code == 200
    update = client.db.merge_item.call_args[0][2]
    assert update["path_status"] == "unhappy_path_alert" and update["resolved_version"] is None


def test_reopen_only_from_resolved(client):
    client.db.get_item.return_value = {"path_status": "unhappy_path_alert"}
    assert client.post(BASE + "/reopen", json={"quota_key": QKEY}).status_code == 409


def test_resolved_record_no_longer_makes_the_account_unhealthy():
    from app.api.quotawarden import compute_portfolio_summary
    cfg = [{"account_id": ACCT}]
    open_ = compute_portfolio_summary([{"account_id": ACCT, "path_status": "unhappy_path_alert"}], cfg)
    done = compute_portfolio_summary([{"account_id": ACCT, "path_status": "unhappy_path_resolved"}], cfg)
    assert open_["healthy_count"] == 0 and done["healthy_count"] == 1


def test_hourly_refresh_fills_username_on_old_sessions(monkeypatch):
    """Sessions from before the username field get it on the next refresh,
    so the audit line names the user instead of "anonymous"."""
    import app.api.cognito_auth as ca
    from app import create_app
    from flask import g

    saved = {}
    old = {"sub": "s-1", "email": "", "refresh_token": "rt", "access_expires_at": 0}  # nosec B105 - test fixture, not a credential

    def fake_load():
        g.qw_session_id, g.qw_user_name, g.qw_user_email = "sid", "", ""
        return old

    monkeypatch.setattr(ca, "load_session", fake_load)
    monkeypatch.setattr(ca, "_refresh_tokens", lambda rt: {"id_token": "x", "expires_in": 3600})  # nosec B105 - test fixture, not a credential
    monkeypatch.setattr(ca, "_verify_id_token", lambda t: {"sub": "s-1", "cognito:username": "admin"})
    monkeypatch.setattr(ca.session_store, "update_access", lambda db, sid, item, exp: saved.update(item))
    monkeypatch.setattr(ca, "_session_db", lambda: None)
    app = create_app(TestConfig)
    with app.test_request_context("/api/v1/quotawarden-internal/summary",
                                  headers={"Cookie": f"{ca.COOKIE_NAME}=sid"}):
        assert ca.cognito_before_request() is None
        assert saved.get("username") == "admin"
        assert g.qw_user_name == "admin"
