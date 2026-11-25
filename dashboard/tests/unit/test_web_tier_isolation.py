"""The web tier has no customer access; Enable/Disable AM run on the scheduler."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tests.unit.cfn_yaml import load_cfn
from tests.unit.test_orchestrator import _make_orchestrator

REPO = Path(__file__).resolve().parents[3]
TEMPLATES = REPO / "deploy" / "cloudformation" / "templates"


def _template(name):
    return load_cfn((TEMPLATES / name).read_text())


# --- IAM -----------------------------------------------------------------------

def _web_statements():
    role = _template("03-iam.yaml")["Resources"]["WebTaskRole"]["Properties"]
    return [st for p in role["Policies"] for st in p["PolicyDocument"]["Statement"]]


def test_web_role_allows_no_customer_access():
    allows = [a for st in _web_statements() if st["Effect"] == "Allow"
              for a in ([st["Action"]] if isinstance(st["Action"], str) else st["Action"])]
    assert "sts:AssumeRole" not in allows
    assert not [a for a in allows if a.startswith("sqs:")]
    assert not [a for a in allows if a.startswith("servicequotas:")]


def test_web_role_denies_customer_access_explicitly():
    denies = [a for st in _web_statements() if st["Effect"] == "Deny" for a in st["Action"]]
    for action in ("sts:AssumeRole", "servicequotas:StartAutoManagement"):
        assert action in denies


def test_web_function_uses_web_role_and_gets_no_external_ids():
    resources = _template("04-service.yaml")["Resources"]
    web = resources["WebFunction"]["Properties"]
    assert web["Role"] == "WebTaskRoleArn"
    env = web["Environment"]["Variables"]
    for key in ("DIRECT_ROLE_ACCOUNT_MAP", "DIRECT_ACCOUNT_IDS", "AWS_REGION", "API_KEY", "FLASK_SECRET_KEY",
                "COGNITO_APP_CLIENT_SECRET", "SLACK_WEBHOOK_URL", "JIRA_API_TOKEN"):
        assert key not in env, key
    assert env["ENABLE_SCHEDULER"] == "false"
    assert {"API_KEY_SECRET_ARN", "FLASK_SECRET_KEY_SECRET_ARN", "COGNITO_APP_CLIENT_SECRET_ARN"} <= set(env)
    # No ECS web service any more: the only ECS task is the scheduler, on its own role.
    tasks = {k: r for k, r in resources.items() if r.get("Type") == "AWS::ECS::TaskDefinition"}
    assert list(tasks) == ["SchedulerTaskDefinition"]
    assert tasks["SchedulerTaskDefinition"]["Properties"]["TaskRoleArn"] == "TaskRoleArn"


def test_web_role_trusts_only_lambda_and_reads_only_its_three_secrets():
    role = _template("03-iam.yaml")["Resources"]["WebTaskRole"]["Properties"]
    (trust,) = role["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": "lambda.amazonaws.com"}
    assert trust["Action"] == "sts:AssumeRole"
    stmts = {st["Sid"]: st for st in _web_statements()}
    assert stmts["WebSecretsRead"]["Action"] == "secretsmanager:GetSecretValue"
    prefix = "arn:${AWS::Partition}:secretsmanager:${AWS::Region}:${AWS::AccountId}:secret:${StackName}/"
    assert stmts["WebSecretsRead"]["Resource"] == [
        prefix + "api-key-??????", prefix + "flask-secret-key-??????", prefix + "cognito-client-secret-??????"]
    assert [st for st in _web_statements() if "secretsmanager:GetSecretValue" in str(st["Action"])] == [
        stmts["WebSecretsRead"]]


def test_authorizer_role_is_least_privilege():
    res = _template("03-iam.yaml")["Resources"]
    role = res["WebAuthorizerRole"]["Properties"]
    (trust,) = role["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": "lambda.amazonaws.com"}
    stmts = {st["Sid"]: st for p in role["Policies"] for st in p["PolicyDocument"]["Statement"]}
    allows = {sid: st for sid, st in stmts.items() if st["Effect"] == "Allow"}
    assert set(allows) == {"AuthorizerSecretsRead", "SessionLookup", "DataKeyViaServices",
                           "DecryptOwnEnvironment", "XRayTraces"}
    prefix = "arn:${AWS::Partition}:secretsmanager:${AWS::Region}:${AWS::AccountId}:secret:${StackName}/"
    assert allows["AuthorizerSecretsRead"]["Resource"] == [prefix + "flask-secret-key-??????",
                                                           prefix + "api-key-??????"]
    assert allows["SessionLookup"]["Action"] == "dynamodb:GetItem"
    assert allows["SessionLookup"]["Resource"].endswith(":table/${StackName}-Sessions")
    assert allows["DecryptOwnEnvironment"]["Condition"] == {"StringEquals": {
        "kms:EncryptionContext:LambdaFunctionName": "${StackName}-web-authorizer"}}
    actions = {a for st in allows.values() for a in ([st["Action"]] if isinstance(st["Action"], str) else st["Action"])}
    assert not any(a.startswith(("sts:", "servicequotas:", "sqs:", "sns:")) for a in actions)
    assert role["ManagedPolicyArns"] == [
        "arn:${AWS::Partition}:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"]


# --- web routes queue instead of acting ------------------------------------------

ACCT_IN_SCOPE = "123456789012"


@pytest.fixture
def client(monkeypatch):
    from tests import fixtures_scale as fx
    with fx.scale_env(monkeypatch) as resource:
        fx.register(resource, ACCT_IN_SCOPE)
        app = fx.make_app(fx.read_model(resource))
        c = fx.signed_in_client(app)
        c.resource = resource
        yield c


def _requests(resource):
    from tests import fixtures_scale as fx
    return resource.Table(fx.PREFIX + "AmRequests").scan()["Items"]


@pytest.mark.parametrize("action", ["enable", "disable"])
def test_am_routes_queue_and_never_touch_the_customer_account(client, action):
    def _no_aws(*_a, **_k):
        raise AssertionError("web tier must not create AWS clients for customer access")
    with patch("boto3.client", side_effect=_no_aws):
        resp = client.post(f"/api/v1/quotawarden-internal/accounts/{ACCT_IN_SCOPE}/regions/us-east-1/{action}-am")
    assert resp.status_code == 202
    body = resp.get_json()
    assert body["status"] == "pending"
    [item] = _requests(client.resource)
    assert item["request_id"] == body["request_id"] == item["batch_id"]
    assert item["target"] == f"{ACCT_IN_SCOPE}#us-east-1"
    assert item["action"] == action
    assert item["status"] == "pending"
    assert item["requested_by"] == "eng@example.com"
    assert "mode" not in item


def test_am_route_rejects_out_of_scope_account(client):
    resp = client.post("/api/v1/quotawarden-internal/accounts/999999999999/regions/us-east-1/enable-am")
    assert resp.status_code == 404
    assert _requests(client.resource) == []


def test_am_route_repeat_request_gets_its_own_request_id(client):
    """Each click is its own request; the scheduler runs the latest per target."""
    path = f"/api/v1/quotawarden-internal/accounts/{ACCT_IN_SCOPE}/regions/us-east-1/enable-am"
    first, second = client.post(path), client.post(path)
    assert first.status_code == second.status_code == 202
    assert first.get_json()["request_id"] != second.get_json()["request_id"]
    assert len(_requests(client.resource)) == 2


def test_web_api_module_has_no_customer_credential_path():
    source = (REPO / "dashboard" / "app" / "api" / "quotawarden.py").read_text()
    assert "assume_account_session" not in source
    assert "start_auto_management" not in source
    assert "stop_auto_management" not in source


# --- scheduler runs the queued requests ------------------------------------------

def test_scheduler_runs_queued_request_and_records_the_user(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_PAUSED", "false")
    orch, mocks = _make_orchestrator()
    db = mocks["db_client"]
    session, sq = MagicMock(), MagicMock()
    session.client.return_value = sq
    db.get_item.return_value = {}
    with patch("app.services.am_requests.pending_keys", return_value=[("123456789012", "us-east-1")]), \
         patch("app.services.am_requests.claim", return_value={
             "pending_action": "disable", "pending_requested_by": "eng@example.com"}), \
         patch("app.services.am_requests.finish") as finish, \
         patch.object(orch, "_assume_direct_session", return_value=session) as assume:
        assert orch.process_pending_am_requests() == 1
    sq.stop_auto_management.assert_called_once()
    assume.assert_called_once_with("123456789012")
    ok = finish.call_args.args[3]
    assert ok is True
    assert "eng@example.com" in finish.call_args.args[4]


def test_scheduler_refuses_queued_request_when_paused(monkeypatch):
    monkeypatch.setenv("QUOTAWARDEN_PAUSED", "true")
    orch, _ = _make_orchestrator()
    ok, message = orch.apply_manual_am_action("123456789012", "us-east-1", "enable", "eng@example.com")
    assert ok is False and "paused" in message


def test_enable_route_passes_the_requested_mode(client):
    """Enable may name the AM mode; an unknown mode is rejected."""
    ok = client.post(f"/api/v1/quotawarden-internal/accounts/{ACCT_IN_SCOPE}/regions/us-east-1/enable-am",
                     json={"mode": "notify_only"})
    bad = client.post(f"/api/v1/quotawarden-internal/accounts/{ACCT_IN_SCOPE}/regions/us-east-1/enable-am",
                      json={"mode": "everything"})
    assert ok.status_code == 202
    [item] = _requests(client.resource)
    assert (item["action"], item["mode"]) == ("enable", "notify_only")
    assert bad.status_code == 400
