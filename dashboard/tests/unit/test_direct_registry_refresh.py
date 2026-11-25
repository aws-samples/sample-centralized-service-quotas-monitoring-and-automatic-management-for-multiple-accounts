"""Add a direct account in 1-2 minutes, and image tags that change with the code."""
from __future__ import annotations
import hashlib

import json
import re
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app import direct_scope
from tests.unit.cfn_yaml import load_cfn
from tests.unit.registry_fakes import patch_lambda_registry, patch_registry
from tests.unit.test_lambda_collector import handler  # noqa: F401  (fixture)
from tests.unit.test_rate_quotas_and_event_versions import _REPO

A1, A2, A3 = "111111111111", "222222222222", "333333333333"


def _map(*accounts: str) -> str:
    return json.dumps({a: {"role_arn": f"arn:aws:iam::{a}:role/QuotaWarden-Direct-Collector",
                           "external_id": "ext-id-123456"} for a in accounts})


class _Cfg:
    DIRECT_ROLE_NAME_PREFIX = "QuotaWarden-Direct-"


# --- scheduler: registered IDs re-read from the account registry -----------------------

def _scope_db(row=None):
    db = MagicMock()
    db.get_item.return_value = row
    return db


def test_refresh_picks_up_new_account_and_publishes_ids_only(monkeypatch):
    patch_registry(monkeypatch, _map(A1, A2))
    db = _scope_db({"account_id": "_direct_scope", "account_ids": [A1]})
    ids = direct_scope.refresh_registry(_Cfg(), db)
    assert ids == {A1, A2}
    (table, item), _ = db.put_item.call_args
    assert table == "AccountScope" and item["account_id"] == "_direct_scope"
    assert item["account_ids"] == [A1, A2]
    assert "ext-id" not in json.dumps(item) and "role_arn" not in json.dumps(item)


def test_refresh_publishes_paused_but_not_removed_accounts(monkeypatch):
    patch_registry(monkeypatch, _map(A1, A2, A3), statuses={A2: "paused", A3: "removed"})
    db = _scope_db(None)
    assert direct_scope.refresh_registry(_Cfg(), db) == {A1, A2}
    assert db.put_item.call_args.args[1]["account_ids"] == [A1, A2]


def test_unreadable_registry_keeps_previous_row(monkeypatch, caplog):
    from app import direct_accounts

    def boom(db):
        raise RuntimeError("AccessDenied")
    monkeypatch.setattr(direct_accounts, "registered_ids", boom)
    db = _scope_db({"account_id": "_direct_scope", "account_ids": [A1]})
    assert direct_scope.refresh_registry(_Cfg(), db) is None
    db.put_item.assert_not_called()
    assert "QW_READ_FAILED" in caplog.text


def test_unchanged_registry_does_not_rewrite_the_row(monkeypatch):
    patch_registry(monkeypatch, _map(A1))
    db = _scope_db({"account_id": "_direct_scope", "account_ids": [A1]})
    assert direct_scope.refresh_registry(_Cfg(), db) == {A1}
    db.put_item.assert_not_called()


def test_unchanged_ids_are_not_rewritten():
    db = MagicMock()
    db.get_item.return_value = {"account_id": "_direct_scope", "account_ids": [A2, A1]}
    direct_scope.publish_direct_ids(db, {A1, A2})
    db.put_item.assert_not_called()


def test_read_direct_ids():
    db = MagicMock()
    db.get_item.return_value = None
    assert direct_scope.read_direct_ids(db) is None
    db.get_item.return_value = {"account_ids": [A1, "junk", "12345"]}
    assert direct_scope.read_direct_ids(db) == {A1}


def test_scheduler_refreshes_before_cycle_and_am_requests():
    src = (_REPO / "dashboard/app/services/scheduler.py").read_text()
    cycle = src[src.index("def _run_cycle"):src.index("def _catch_up_dispatch")]
    assert cycle.index("_refresh_direct()") < cycle.index("run_collection_cycle(")
    am = src[src.index("def _run_manual_am_requests"):src.index("def _on_account_done")]
    assert am.index("_refresh_direct()") < am.index("process_pending_am_requests()")
    catch_up = src[src.index("def _catch_up_dispatch"):]
    assert catch_up.index("_refresh_direct()") < catch_up.index("dispatch_all_accounts")


# --- web: IDs from the row, never the map --------------------------------------------

@pytest.fixture()
def web_ids(monkeypatch):
    """Scope the web tier sees with an empty Accounts table (legacy sources only)."""
    from flask import Flask
    from app.api import quotawarden as qg
    from tests import fixtures_scale as fx

    with fx.scale_env(monkeypatch) as res:
        def _ids(row):
            if row:
                fx.put(res, "AccountScope", row)
            app = Flask("t")
            app.config["READ_MODEL"] = fx.read_model(res)
            with app.test_request_context():
                return qg._direct_account_ids()
        yield _ids


def test_web_uses_published_row(web_ids):
    row = {"account_id": "_direct_scope", "account_ids": [A1, A2]}
    assert web_ids(row) == {A1, A2}


def test_web_row_wins_so_removals_apply(web_ids):
    row = {"account_id": "_direct_scope", "account_ids": [A2]}
    assert web_ids(row) == {A2}


def test_web_scope_is_empty_before_first_cycle(web_ids):
    assert web_ids(None) == set()


# --- Lambda: a new account is not refused because of the 5-minute cache ---------------

def test_lambda_rereads_registry_on_miss(handler, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(handler.time, "monotonic", lambda: now[0])
    patch_lambda_registry(monkeypatch, handler, {})
    table = {A1: {"account_id": A1, "status": "active", "external_id_ct": "ct:x",
                  "role_arn": f"arn:aws:iam::{A1}:role/QuotaWarden-Direct-Collector"}}
    reads = []
    monkeypatch.setattr(handler, "_read_registry_item",
                        lambda a: reads.append(a) or table.get(a))
    assert not handler._is_direct(A2)        # t=1000: A2 not added yet
    table[A2] = {**table[A1], "account_id": A2,
                 "role_arn": f"arn:aws:iam::{A2}:role/QuotaWarden-Direct-Collector"}
    now[0] = 1020.0
    assert not handler._is_direct(A2)        # miss cached for 30 s
    now[0] = 1031.0
    assert handler._is_direct(A2)            # one early re-read
    assert reads == [A2, A2]


def test_lambda_miss_reread_is_rate_limited(handler, monkeypatch):
    monkeypatch.setattr(handler.time, "monotonic", lambda: 1010.0)
    reads = patch_lambda_registry(monkeypatch, handler, json.loads(_map(A1, A2)))
    handler._registry_cache[A2] = (None, 1000.0)
    assert not handler._is_direct(A2)        # cached miss, 10 s old: no read
    assert reads == []


def test_lambda_hit_is_cached_for_30_seconds(handler, monkeypatch):
    # A paused or removed account stops being assumed within 30 s.
    now = [1000.0]
    monkeypatch.setattr(handler.time, "monotonic", lambda: now[0])
    reads = patch_lambda_registry(monkeypatch, handler, json.loads(_map(A1)))
    assert handler._is_direct(A1)
    now[0] = 1029.0
    assert handler._is_direct(A1)
    assert reads == [A1]
    now[0] = 1030.0
    assert handler._is_direct(A1)
    assert reads == [A1, A1]


# --- IAM and task definition -----------------------------------------------------------

def _yaml(name):
    return load_cfn((_REPO / "deploy/cloudformation/templates" / name).read_text())


def test_scheduler_role_reads_no_secret_and_decrypts_only_external_ids():
    t = _yaml("03-iam.yaml")
    # TaskRoleKmsPolicy grants the data key (KmsKeyArn) through dynamodb/sqs
    # only (test_integration_consistency.py).
    stmts = [s for r in t["Resources"].values() if r["Type"] in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy")
             and "TaskRole" in (r["Properties"].get("Roles") or [])
             for s in r["Properties"]["PolicyDocument"]["Statement"] if isinstance(s, dict)]
    assert stmts
    assert not [s for s in stmts if "secretsmanager:GetSecretValue" in s.get("Action", [])]
    kms = [s for s in stmts if "kms:Decrypt" in s.get("Action", [])]
    # The SNS topic key, through SNS only (test_sns_encryption.py).
    topic_key = [s for s in kms if s["Resource"] == "NotificationsKmsKeyArn"
                 and s["Condition"] == {"StringEquals": {"kms:ViaService": "sns.${AWS::Region}.amazonaws.com"}}]
    assert len(topic_key) == 1
    # The data key, through DynamoDB and SQS only.
    data_key = [s for s in kms if s["Resource"] == "KmsKeyArn" and s["Condition"] == {"StringEquals": {
        "kms:ViaService": ["dynamodb.${AWS::Region}.amazonaws.com", "sqs.${AWS::Region}.amazonaws.com"]}}]
    assert len(data_key) == 1
    kms = [s for s in kms if s not in topic_key and s not in data_key]
    assert len(kms) == 1
    assert kms[0]["Condition"] == {
        "ForAnyValue:StringEquals": {"kms:ResourceAliases": "alias/${StackName}-externalid"},
        "StringEquals": {"kms:EncryptionContext:qw_stack": "StackName"},
    }


def test_web_role_has_no_secrets_access():
    t = _yaml("03-iam.yaml")
    allowed = [a for p in t["Resources"]["WebTaskRole"]["Properties"]["Policies"]
               for s in p["PolicyDocument"]["Statement"] if s["Effect"] == "Allow"
               for a in s["Action"] if isinstance(s["Action"], list)]
    assert not [a for a in allowed if a.startswith("secretsmanager")]


def test_direct_assume_is_prefix_scoped():
    for name in ("03-iam.yaml", "05-lambda-quota-collector.yaml"):
        src = (_REPO / "deploy/cloudformation/templates" / name).read_text()
        assert "DirectAssumeRoleResources" not in src, name
        assert '"arn:${AWS::Partition}:iam::*:role/${Prefix}*"' in src, name
        assert "role/*\"" not in src and "QuotaWarden-Direct-*" not in src, name


def test_no_task_gets_the_legacy_map_secret():
    src = (_REPO / "deploy/cloudformation/templates/04-service.yaml").read_text()
    assert "DIRECT_ROLE_ACCOUNT_MAP" not in src
    assert "DirectRoleAccountMapSecretArn" not in src


# --- add-direct-account.sh --------------------------------------------------------------

SCRIPT = _REPO / "deploy/scripts/add-direct-account.sh"


def test_script_syntax_and_mode():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
    assert SCRIPT.stat().st_mode & 0o111


LIB = _REPO / "deploy/scripts/lib/direct-accounts.sh"
REMOVE = _REPO / "deploy/scripts/remove-direct-account.sh"


def test_script_keeps_external_id_off_argv():
    src = SCRIPT.read_text()
    assert "QW_EXTERNAL_ID" in src and "read -r -s" in src
    assert "secretsmanager" not in LIB.read_text()
    assert not re.search(r"<external-id>\s*\[", src)


DIRECT_SCRIPTS = sorted(_REPO.glob("deploy/scripts/*direct*.sh")) + sorted(
    p for p in (_REPO / "deploy/scripts/lib").iterdir() if p.is_file())


def test_onboarding_scripts_never_update_stacks():
    """Onboarding writes registry items only: no stack update anywhere."""
    assert len(DIRECT_SCRIPTS) >= 8
    for f in DIRECT_SCRIPTS:
        text = f.read_text()
        assert "cloudformation" not in text.lower(), f.name
        assert "update-stack" not in text and "put-secret-value" not in text, f.name


def test_all_direct_scripts_parse_and_are_executable():
    for f in DIRECT_SCRIPTS:
        if f.suffix == ".sh":
            assert subprocess.run(["/bin/bash", "-n", str(f)]).returncode == 0, f.name
        if f.name != "direct-accounts.sh":
            assert f.stat().st_mode & 0o111, f.name


@pytest.mark.parametrize("args", [
    ["p.json", "12345", "arn:aws:iam::12345:role/QuotaWarden-Direct-X"],
    ["p.json", A1, f"arn:aws:iam::{A2}:role/QuotaWarden-Direct-X"],
    ["p.json", A1, f"arn:aws:iam::{A1}:role/SomethingElse"],
])
def test_script_rejects_bad_input(tmp_path, args):
    params = tmp_path / "p.json"
    params.write_text(json.dumps({"StackName": "qg"}))
    args = [str(params)] + args[1:]
    r = subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "QW_EXTERNAL_ID": "x" * 16})
    assert r.returncode != 0 and "ERROR" in r.stderr
    assert json.loads(params.read_text()) == {"StackName": "qg"}


# --- release zip: image tag ------------------------------------------------------------------

def _default_tag(root: Path) -> str:
    src = (_REPO / "deploy/scripts/build-and-push.sh").read_text()
    fn = src[src.index("IMAGE_SOURCES=("):src.index("PARAMS_FILE=\"\"")]
    # The script lives outside root so it does not change the hashed sources.
    with tempfile.TemporaryDirectory() as d:
        script_file = Path(d) / "default_tag.sh"
        script_file.write_text(fn + "\ndefault_tag\n")
        return subprocess.run(["bash", str(script_file)], capture_output=True, text=True,
                              env={"REPO_ROOT": str(root), "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"},
                              check=True).stdout.strip()


def test_no_latest_fallback():
    assert "echo latest" not in (_REPO / "deploy/scripts/build-and-push.sh").read_text()


def test_zip_tag_is_stable_and_changes_with_code(tmp_path):
    for rel in ["deploy/Dockerfile", "deploy/wsgi.py", "dashboard/requirements.txt", "dashboard/app/x.py"]:
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(rel)
    (tmp_path / "dashboard/app/__pycache__").mkdir()
    (tmp_path / "dashboard/app/__pycache__/x.pyc").write_text("noise")
    first = _default_tag(tmp_path)
    assert re.fullmatch(r"src-[0-9a-f]{12}", first)
    (tmp_path / "dashboard/app/__pycache__/x.pyc").write_text("other noise")
    assert _default_tag(tmp_path) == first
    (tmp_path / "dashboard/app/x.py").write_text("changed")
    assert _default_tag(tmp_path) != first


# --- audit identity: users without an email are named by username ---------------------

def test_session_stores_username():
    from tests.unit.test_internal_api_auth import InMemorySessionDB
    from app.services import session_store
    db = InMemorySessionDB()
    sid = session_store.create(db, refresh_token="r", sub="s", email="", username="admin",  # nosec B106 - test fixture, not a credential
                               access_expires_at=0)
    assert session_store.get(db, sid)["username"] == "admin"


def test_requests_use_username_when_no_email_and_audit_logs_only_the_sub(caplog):
    from tests.unit.test_internal_api_auth import SESSION_DB, TestConfig
    from itsdangerous import URLSafeTimedSerializer
    import logging
    import time
    from app import create_app
    from app.services import session_store
    sid = session_store.create(SESSION_DB, refresh_token="r", sub="user-sub", email="",  # nosec B106 - test fixture, not a credential
                               username="admin", access_expires_at=int(time.time()) + 3600,
                               groups=["QuotaWardenAdmins"])
    cookie = URLSafeTimedSerializer("test-flask-secret", salt="qw-session", signer_kwargs={"digest_method": hashlib.sha256}).dumps({"s": sid})
    client = create_app(TestConfig).test_client()
    from app.api.cognito_auth import COOKIE_NAME
    from tests.unit.test_internal_api_auth import csrf_for_cookie
    client.set_cookie(COOKIE_NAME, cookie)
    from app.api import quotawarden as qg
    with caplog.at_level(logging.INFO, logger="app.api.cognito_auth"), \
            patch.object(qg, "_queue_am_action", side_effect=lambda *a: (qg._current_user(), 202)):
        resp = client.post("/api/v1/quotawarden-internal/accounts/123456789012/regions/us-east-1/disable-am",
                           headers={"X-QW-CSRF": csrf_for_cookie(cookie)})
    assert resp.status_code == 202
    assert resp.get_data(as_text=True) == "admin"
    audit = [r.getMessage() for r in caplog.records if r.getMessage().startswith("audit:")]
    assert audit and "by sub=user-sub " in audit[-1]
    assert "admin" not in audit[-1].split(" by ", 1)[1]


def test_manual_disable_updates_status_text():
    from tests.unit.test_health_event_wording import _orch
    from app.services import am_policy
    orch = _orch()
    orch._db_client.get_item.return_value = {}
    session = MagicMock()
    with patch.object(orch, "_assume_direct_session", return_value=session), \
            patch.object(am_policy, "manual_changes_blocked", return_value=""), \
            patch.object(orch, "_update_region_config") as upd:
        ok, msg = orch.apply_manual_am_action(A1, "us-east-1", "disable", "admin")
    assert ok and msg == "AM disabled by admin"
    session.client.return_value.stop_auto_management.assert_called_once()
    assert upd.call_args.kwargs["compliance_annotation"] == "AM disabled by admin"
    assert upd.call_args.kwargs["enforce"] is False


# --- remove-direct-account.sh ---------------------------------------------------------

def _run(script, params, *args):
    return subprocess.run(["bash", str(script), str(params), *args], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"})


def test_remove_script_syntax_and_mode():
    for f in (REMOVE, LIB):
        assert subprocess.run(["bash", "-n", str(f)]).returncode == 0
    assert REMOVE.stat().st_mode & 0o111


@pytest.mark.parametrize("args", [["12345"], [], [A1, A2, "p", "extra"]])
def test_remove_rejects_bad_input_before_any_aws_call(tmp_path, args):
    params = tmp_path / "p.json"
    params.write_text(json.dumps({"StackName": "qg"}))
    r = _run(REMOVE, params, *args)
    assert r.returncode != 0 and "ERROR" in r.stderr


def test_remove_does_not_touch_the_customer_account():
    src = REMOVE.read_text()
    assert "qw_registry remove" in src
    assert "stop_auto_management" not in src and "delete-item" not in src


# --- faster deploy.sh ------------------------------------------------------------------

DEPLOY = _REPO / "deploy/scripts/deploy.sh"


def test_deploy_skips_only_identical_stable_stacks():
    src = DEPLOY.read_text()
    fn = src[src.index("stack_unchanged() {"):src.index("get_output() {")]
    assert '("CREATE_COMPLETE", "UPDATE_COMPLETE")' in fn
    assert 'have == "****"' in fn          # NoEcho parameters always deploy
    assert "--template-stage Original" in fn
    assert 'QW_FORCE_DEPLOY:-}" != "1"' in src


def test_build_reuses_image_only_for_default_tag():
    src = (_REPO / "deploy/scripts/build-and-push.sh").read_text()
    assert 'TAG_DEFAULTED:-0}" == "1" && "${QW_FORCE_BUILD:-}" != "1"' in src
    assert '-direct"' not in src


# --- alert email and admin email -------------------------------------------------------

def test_alert_email_subscribes_both_topics():
    t = _yaml("06-notifications.yaml")
    subs = [r for r in t["Resources"].values() if r["Type"] == "AWS::SNS::Subscription"]
    assert len(subs) == 2 and all(r["Condition"] == "HasAlertEmail" for r in subs)
    src = DEPLOY.read_text()
    assert '"AlertEmail=$(get_param AlertEmail)"' in src
    assert '"AlarmEmail=$(get_param AlertEmail)"' in src


def test_admin_email_is_verified_and_no_invitation_is_sent():
    src = DEPLOY.read_text()
    assert "Name=email_verified,Value=true" in src
    assert "--message-action SUPPRESS" in src
    auth = _yaml("05-auth.yaml")
    rec = auth["Resources"]["UserPool"]["Properties"]["AccountRecoverySetting"]["RecoveryMechanisms"]
    assert [m["Name"] for m in rec] == ["verified_email"]


def test_preflight_checks_both_emails():
    src = (_REPO / "deploy/scripts/preflight.sh").read_text()
    assert '("AlertEmail", "AdminEmail")' in src
