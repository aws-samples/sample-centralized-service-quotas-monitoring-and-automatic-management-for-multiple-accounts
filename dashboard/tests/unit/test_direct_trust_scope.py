"""Direct-onboarding trust is pinned to QuotaWarden's roles; ExternalIds stay secret."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests.unit.test_web_tier_isolation import _template

REPO = Path(__file__).resolve().parents[3]
CFN = REPO / "deploy" / "cloudformation"


def _customer_trust():
    from tests.unit.cfn_yaml import load_cfn

    t = load_cfn((CFN / "customer-trusting-role-direct.yaml").read_text())
    return t, t["Resources"]["QuotaWardenDirectTrustingRole"]["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]


def test_customer_role_trusts_only_quotawarden_roles():
    template, stmt = _customer_trust()
    arns = stmt["Condition"]["ArnEquals"]["aws:PrincipalArn"]
    assert any(a.endswith("-task-role") for a in arns)
    assert any(a.endswith("-quota-collector-role") for a in arns)
    assert stmt["Condition"]["StringEquals"]["sts:ExternalId"] == "ExternalId"
    assert "PartnerQuotaWardenStackName" in template["Parameters"]


def _env(task_def):
    return {e["Name"]: e.get("Value") for e in task_def["ContainerDefinitions"][0].get("Environment", [])}


def _secret_names(task_def):
    out = []
    for s in task_def["ContainerDefinitions"][0].get("Secrets", []):
        if isinstance(s, dict):
            out.append(s["Name"])
        elif isinstance(s, list):  # !If [cond, NoValue, {...}]
            out += [x["Name"] for x in s if isinstance(x, dict)]
    return out


def test_no_external_ids_in_task_definitions_or_lambda_env():
    resources = _template("04-service.yaml")["Resources"]
    for name, r in resources.items():
        if r.get("Type") == "AWS::ECS::TaskDefinition":
            assert "DIRECT_ROLE_ACCOUNT_MAP" not in _env(r["Properties"]), name
    scheduler = next(r["Properties"] for k, r in resources.items()
                     if r.get("Type") == "AWS::ECS::TaskDefinition" and "Scheduler" in k)
    # The legacy map secret is no longer injected anywhere: accounts and
    # their (encrypted) ExternalIds live only in the Accounts table.
    assert "DIRECT_ROLE_ACCOUNT_MAP" not in _secret_names(scheduler)

    lam = _template("05-lambda-quota-collector.yaml")
    params = lam["Parameters"]
    assert "DirectRoleAccountMap" not in params
    fn = next(r["Properties"] for r in lam["Resources"].values() if r.get("Type") == "AWS::Lambda::Function")
    env = fn["Environment"]["Variables"]
    assert "DIRECT_ROLE_ACCOUNT_MAP" not in env
    # The Lambda reads the account registry, not the map secret.
    assert "DIRECT_ROLE_ACCOUNT_MAP_SECRET_ARN" not in env
    assert "DirectRoleAccountMapSecretArn" not in params
    assert "DirectRoleAccountMap" not in _template("04-service.yaml")["Parameters"]


def test_no_account_map_secret_or_parameter():
    t = _template("07-secrets.yaml")
    assert "DirectRoleAccountMapValue" not in t["Parameters"]
    assert "DirectRoleAccountMapSecret" not in t["Resources"]
    deploy = (REPO / "deploy" / "scripts" / "deploy.sh").read_text()
    assert "DirectRoleAccountMap" not in deploy and "DirectAssumeRoleResources" not in deploy


def test_docs_have_no_account_wildcard_example():
    text = (REPO / "docs" / "direct-onboarding.md").read_text()
    assert '"DirectAssumeRoleResources": "arn:aws:iam::*' not in text


@pytest.fixture
def handler(monkeypatch):
    import importlib
    import sys

    sys.path.insert(0, str(REPO / "deploy" / "lambda" / "quota_collector"))
    import handler as h  # noqa: E402

    importlib.reload(h)
    return h


STACK = "qg-test"
LACCT = "111122223333"
LROLE = f"arn:aws:iam::{LACCT}:role/QuotaWarden-Direct-Collector"


@pytest.fixture
def lambda_registry(handler, monkeypatch):
    """moto KMS key + Accounts table, and the handler pointed at them."""
    import boto3
    from moto import mock_aws
    from app.models.tables import TABLE_DEFINITIONS
    monkeypatch.setattr(handler, "QW_STACK_NAME", STACK)
    monkeypatch.setattr(handler, "TABLE_ACCOUNTS", "Accounts")
    monkeypatch.setattr(handler, "AWS_REGION", "us-east-1")
    handler._registry_cache.clear()
    with mock_aws():
        kms = boto3.client("kms", region_name="us-east-1")
        key_id = kms.create_key()["KeyMetadata"]["KeyId"]
        kms.create_alias(AliasName=f"alias/{STACK}-externalid", TargetKeyId=key_id)
        d = TABLE_DEFINITIONS["Accounts"]
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName="Accounts", KeySchema=d["KeySchema"],
            AttributeDefinitions=d["AttributeDefinitions"],
            GlobalSecondaryIndexes=d["GlobalSecondaryIndexes"], BillingMode="PAY_PER_REQUEST",
        )
        table = boto3.resource("dynamodb", region_name="us-east-1").Table("Accounts")

        def put(status="active", external_id="ext-current-123", prev=None, account_id=LACCT):
            import base64

            def ct(value):
                blob = kms.encrypt(KeyId=f"alias/{STACK}-externalid", Plaintext=value.encode(),
                                   EncryptionContext={"qw_stack": STACK, "account_id": account_id})
                return base64.b64encode(blob["CiphertextBlob"]).decode()
            item = {"account_id": account_id, "status": status,
                    "role_arn": f"arn:aws:iam::{account_id}:role/QuotaWarden-Direct-Collector",
                    "external_id_ct": ct(external_id)}
            if prev:
                item["external_id_prev_ct"] = ct(prev)
            table.put_item(Item=item)
            handler._registry_cache.clear()
        yield put


def test_lambda_reads_registry_and_decrypts_with_context(handler, lambda_registry):
    lambda_registry()
    assert handler._is_direct(LACCT)
    entry = handler._registry_entry(LACCT)
    assert entry.role_arn == LROLE and entry.external_id == "ext-current-123"
    assert entry.external_id_prev == ""


@pytest.mark.parametrize("status", ["missing", "paused", "removed"])
def test_lambda_refuses_inactive_account_before_sts(handler, lambda_registry, monkeypatch, status):
    if status != "missing":
        lambda_registry(status=status)
    real_client = handler.boto3.client
    clients = []
    monkeypatch.setattr(handler.boto3, "client",
                        lambda name, *a, **k: clients.append(name) or real_client(name, *a, **k))
    assert not handler._is_direct(LACCT)
    with pytest.raises(RuntimeError, match="not registered in the account registry"):
        handler.get_direct_session(LACCT)
    assert "sts" not in clients


def test_lambda_kms_failure_refuses_the_account(handler, lambda_registry, monkeypatch):
    lambda_registry()
    monkeypatch.setattr(handler, "QW_STACK_NAME", "other-stack")  # wrong context
    clients = []
    real_client = handler.boto3.client
    monkeypatch.setattr(handler.boto3, "client",
                        lambda name, *a, **k: clients.append(name) or real_client(name, *a, **k))
    with pytest.raises(RuntimeError, match="Could not decrypt") as exc:
        handler.get_direct_session(LACCT)
    assert "ext-current-123" not in str(exc.value)
    assert "sts" not in clients


def test_lambda_rotation_falls_back_only_after_access_denied(handler, lambda_registry, monkeypatch, caplog):
    from unittest.mock import MagicMock
    from botocore.exceptions import ClientError
    lambda_registry(external_id="ext-new-456", prev="ext-current-123")
    sts = MagicMock()
    sts.assume_role.side_effect = [
        ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "AssumeRole"),
        {"Credentials": {"AccessKeyId": "A", "SecretAccessKey": "S", "SessionToken": "T"}},
    ]
    real_client = handler.boto3.client
    monkeypatch.setattr(handler.boto3, "client",
                        lambda name, *a, **k: sts if name == "sts" else real_client(name, *a, **k))
    handler.get_direct_session(LACCT)
    used = [c.kwargs["ExternalId"] for c in sts.assume_role.call_args_list]
    assert used == ["ext-new-456", "ext-current-123"]
    assert f"QW_EXTERNAL_ID_FALLBACK account={LACCT}" in caplog.text
    assert "ext-new-456" not in caplog.text and "ext-current-123" not in caplog.text


def test_lambda_no_fallback_for_other_errors(handler, lambda_registry, monkeypatch):
    from unittest.mock import MagicMock
    from botocore.exceptions import ClientError
    lambda_registry(external_id="ext-new-456", prev="ext-current-123")
    sts = MagicMock()
    sts.assume_role.side_effect = ClientError(
        {"Error": {"Code": "Throttling", "Message": "slow"}}, "AssumeRole")
    real_client = handler.boto3.client
    monkeypatch.setattr(handler.boto3, "client",
                        lambda name, *a, **k: sts if name == "sts" else real_client(name, *a, **k))
    with pytest.raises(RuntimeError, match="Failed to assume"):
        handler.get_direct_session(LACCT)
    assert sts.assume_role.call_count == 1


def test_lambda_has_no_secret_map_code(handler):
    for name in ("DIRECT_ROLE_ACCOUNT_MAP", "_direct_role_map", "_direct_map_cache",
                 "DIRECT_ROLE_ACCOUNT_MAP_SECRET_ARN"):
        assert not hasattr(handler, name), name
