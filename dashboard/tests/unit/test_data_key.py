"""The data key in 00-database.yaml: one stack-owned customer managed key for
the tables, secrets, queues, log groups, image repository and artifacts bucket
(CKV_AWS_119 / 149 / 136 / 158, trivy AWS-0096)."""
from __future__ import annotations

from tests.unit.test_web_tier_isolation import _template

LOG_GROUP_ARN = "arn:${AWS::Partition}:logs:${AWS::Region}:${AWS::AccountId}:log-group:"


def _database():
    return _template("00-database.yaml")


def _key_policy():
    return {st["Sid"]: st for st in _database()["Resources"]["DataKey"]["Properties"]["KeyPolicy"]["Statement"]}


def test_key_is_created_only_without_an_operator_key():
    t = _database()
    assert t["Parameters"]["KmsKeyArn"]["Default"] == ""
    assert t["Conditions"]["CreateDataKey"] == ["KmsKeyArn", ""]
    assert t["Resources"]["DataKey"]["Condition"] == "CreateDataKey"
    assert t["Resources"]["DataKeyAlias"]["Condition"] == "CreateDataKey"


def test_key_is_rotated_retained_and_tagged():
    key = _database()["Resources"]["DataKey"]
    assert key["Type"] == "AWS::KMS::Key"
    assert key["DeletionPolicy"] == "Retain" and key["UpdateReplacePolicy"] == "Retain"
    props = key["Properties"]
    assert props["EnableKeyRotation"] is True
    assert {"Key": "Project", "Value": "StackName"} in props["Tags"]


def test_alias():
    alias = _database()["Resources"]["DataKeyAlias"]
    assert alias["Type"] == "AWS::KMS::Alias"
    assert alias["Properties"] == {"AliasName": "alias/${StackName}-data", "TargetKeyId": "DataKey"}


def test_key_policy_is_root_plus_logs_for_exactly_the_stack_log_groups():
    sts = _key_policy()
    assert set(sts) == {"AccountAdministration", "CloudWatchLogsUse"}
    assert all(st["Effect"] == "Allow" for st in sts.values())
    root = sts["AccountAdministration"]
    assert root["Principal"] == {"AWS": "arn:${AWS::Partition}:iam::${AWS::AccountId}:root"}
    assert root["Action"] == "kms:*"
    logs = sts["CloudWatchLogsUse"]
    assert logs["Principal"] == {"Service": "logs.${AWS::Region}.amazonaws.com"}
    assert sorted(logs["Action"]) == sorted(
        ["kms:Encrypt*", "kms:Decrypt*", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:Describe*"])
    assert logs["Condition"] == {"ArnEquals": {"kms:EncryptionContext:aws:logs:arn": [
        LOG_GROUP_ARN + "/ecs/${StackName}",
        LOG_GROUP_ARN + "/aws/lambda/${StackName}-QuotaCollector-logs",
        LOG_GROUP_ARN + "/aws/lambda/${StackName}-web",
        LOG_GROUP_ARN + "/aws/lambda/${StackName}-web-authorizer",
        LOG_GROUP_ARN + "/aws/apigateway/${StackName}-dashboard",
    ]}}


def test_the_log_group_arns_are_the_log_groups_that_use_the_key():
    res = _template("04-service.yaml")["Resources"]
    groups = [res[n]["Properties"] for n in ("LogGroup", "WebLogGroup", "WebAuthorizerLogGroup", "ApiAccessLogGroup")]
    groups.append(_template("05-lambda-quota-collector.yaml")["Resources"]["CollectorLogGroup"]["Properties"])
    for log_group in groups:
        assert log_group["KmsKeyId"] == "KmsKeyArn"
    names = {g["LogGroupName"] for g in groups}
    arns = _key_policy()["CloudWatchLogsUse"]["Condition"]["ArnEquals"]["kms:EncryptionContext:aws:logs:arn"]
    assert {LOG_GROUP_ARN + name for name in names} == set(arns)


def test_no_other_service_principal_or_wildcard_principal():
    principals = [st["Principal"] for st in _key_policy().values()]
    services = [p["Service"] for p in principals if "Service" in p]
    assert services == ["logs.${AWS::Region}.amazonaws.com"]
    assert all(p.get("AWS") != "*" for p in principals)


def test_output_and_export_carry_the_key_in_use():
    out = _database()["Outputs"]["DataKmsKeyArn"]
    assert out["Value"] == ["HasKmsKey", "KmsKeyArn", "DataKey.Arn"]
    assert out["Export"]["Name"] == "${AWS::StackName}-DataKmsKeyArn"


def test_external_id_key_stays_separate():
    res = _database()["Resources"]
    assert res["ExternalIdKeyAlias"]["Properties"]["AliasName"] == "alias/${StackName}-externalid"
    assert "Condition" not in res["ExternalIdKey"]
    assert _database()["Outputs"]["ExternalIdKeyArn"]["Value"] == "ExternalIdKey.Arn"
