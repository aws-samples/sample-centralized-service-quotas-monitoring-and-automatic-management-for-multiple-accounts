"""SNS topics are always encrypted with a customer managed key (Trivy AWS-0095)."""
from __future__ import annotations

import re

from tests.unit.test_web_tier_isolation import REPO, TEMPLATES, _template

DEPLOY_SRC = (REPO / "deploy" / "scripts" / "deploy.sh").read_text()
NO_VALUE = "AWS::NoValue"


def _all_resources():
    for path in sorted(TEMPLATES.glob("*.yaml")):
        for logical, res in (_template(path.name).get("Resources") or {}).items():
            yield path.name, logical, res


def _statements(doc):
    st = doc["Statement"]
    return [st] if isinstance(st, dict) else st


def _as_list(value):
    return [value] if isinstance(value, str) else list(value)


def test_every_topic_has_a_key_in_both_branches():
    topics = [(t, n, r) for t, n, r in _all_resources() if r.get("Type") == "AWS::SNS::Topic"]
    assert len(topics) >= 3
    for template, name, res in topics:
        key = res["Properties"].get("KmsMasterKeyId")
        assert key, f"{template}:{name} has no KmsMasterKeyId"
        branches = key[1:] if isinstance(key, list) and len(key) == 3 else [key]
        for branch in branches:
            assert branch and branch != NO_VALUE, f"{template}:{name}: unencrypted branch {key}"
            # Never the AWS managed key: CloudWatch alarms cannot use it.
            assert "alias/aws/sns" not in str(branch)
        # No scanner skip for topic encryption is left behind.
        skips = (res.get("Metadata") or {}).get("checkov", {}).get("skip", [])
        assert "CKV_AWS_26" not in [s["id"] for s in skips]


def test_notification_topics_use_kms_key_arn_or_the_stack_key():
    t = _template("06-notifications.yaml")
    assert t["Conditions"]["CreateNotificationsKey"] == ["KmsKeyArn", ""]
    res = t["Resources"]
    for name in ("HealthEventsTopic", "AlertsTopic"):
        assert res[name]["Properties"]["KmsMasterKeyId"] == ["HasKmsKey", "KmsKeyArn", "NotificationsKey.Arn"]
    out = t["Outputs"]["NotificationsKmsKeyArn"]
    assert out["Value"] == ["HasKmsKey", "KmsKeyArn", "NotificationsKey.Arn"]
    assert out["Export"]["Name"] == "${AWS::StackName}-NotificationsKmsKeyArn"
    # The collector DLQ alert topic: the notifications key, passed as
    # NotificationsKmsKeyArn, else that key by its alias. Never the data key.
    collector = _template("05-lambda-quota-collector.yaml")
    dlq = collector["Resources"]["QuotaCollectorDLQAlertTopic"]
    assert dlq["Properties"]["KmsMasterKeyId"] == [
        "HasNotificationsKey", "NotificationsKmsKeyArn", "alias/${StackName}-notifications"]
    assert collector["Conditions"]["HasNotificationsKey"] == [["NotificationsKmsKeyArn", ""]]  # !Not [!Equals]
    param = collector["Parameters"]["NotificationsKmsKeyArn"]
    assert param["Default"] == ""
    assert param["AllowedPattern"] == "^$|^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[0-9a-f-]+$"


def test_notifications_key_is_rotated_retained_and_aliased():
    res = _template("06-notifications.yaml")["Resources"]
    key = res["NotificationsKey"]
    assert key["Condition"] == "CreateNotificationsKey"
    assert key["DeletionPolicy"] == "Retain" and key["UpdateReplacePolicy"] == "Retain"
    assert key["Properties"]["EnableKeyRotation"] is True
    alias = res["NotificationsKeyAlias"]
    assert alias["Condition"] == "CreateNotificationsKey"
    assert alias["Properties"] == {"AliasName": "alias/${StackName}-notifications", "TargetKeyId": "NotificationsKey"}


def test_key_policy_allows_root_and_cloudwatch_alarms_with_source_conditions():
    policy = _template("06-notifications.yaml")["Resources"]["NotificationsKey"]["Properties"]["KeyPolicy"]
    sts = {st["Sid"]: st for st in _statements(policy)}
    assert set(sts) == {"AccountAdministration", "CloudWatchAlarmsPublish"}
    assert all(st["Effect"] == "Allow" for st in sts.values())
    assert sts["AccountAdministration"]["Principal"] == {"AWS": "arn:${AWS::Partition}:iam::${AWS::AccountId}:root"}
    cw = sts["CloudWatchAlarmsPublish"]
    # No EventBridge rule targets the topics, so cloudwatch is the only service.
    assert cw["Principal"] == {"Service": "cloudwatch.amazonaws.com"}
    assert sorted(_as_list(cw["Action"])) == ["kms:Decrypt", "kms:GenerateDataKey*"]
    assert cw["Condition"]["StringEquals"] == {"aws:SourceAccount": "AWS::AccountId"}
    assert cw["Condition"]["ArnLike"] == {
        "aws:SourceArn": "arn:${AWS::Partition}:cloudwatch:${AWS::Region}:${AWS::AccountId}:alarm:${StackName}-*"}


def test_no_eventbridge_rule_targets_the_topics():
    types = {r.get("Type") for _t, _n, r in _all_resources()}
    assert "AWS::Events::Rule" not in types and "AWS::Scheduler::Schedule" not in types


def test_alarms_with_topic_actions_match_the_key_policy_source_arn():
    # The key policy admits alarms named <StackName>-*.
    for template, name, res in _all_resources():
        if res.get("Type") != "AWS::CloudWatch::Alarm":
            continue
        if not res["Properties"].get("AlarmActions") and not res["Properties"].get("OKActions"):
            continue
        assert str(res["Properties"]["AlarmName"]).startswith("${StackName}-"), f"{template}:{name}"


def _publishers():
    """(template, logical id of the policy or role, roles) for every sns:Publish grant."""
    found = []
    for template, logical, res in _all_resources():
        props = res.get("Properties") or {}
        if res.get("Type") == "AWS::IAM::Role":
            docs = [p["PolicyDocument"] for p in props.get("Policies", [])]
            roles = [logical]
        elif res.get("Type") in ("AWS::IAM::ManagedPolicy", "AWS::IAM::Policy"):
            docs = [props["PolicyDocument"]]
            roles = props.get("Roles", [])
        else:
            continue
        for doc in docs:
            for st in _statements(doc):
                if st["Effect"] == "Allow" and "sns:Publish" in _as_list(st["Action"]):
                    found.append((template, logical, roles))
    return found


def test_only_the_scheduler_role_publishes():
    assert [(t, roles) for t, _l, roles in _publishers()] == [("03-iam.yaml", ["TaskRole"])]


def test_publishing_role_has_kms_grant_on_exactly_the_topic_key():
    t = _template("03-iam.yaml")
    param = t["Parameters"]["NotificationsKmsKeyArn"]
    assert "Default" not in param  # deploy.sh must pass it
    policy = t["Resources"]["TaskRoleNotificationsKmsPolicy"]
    assert "Condition" not in policy
    assert policy["Properties"]["Roles"] == ["TaskRole"]
    (st,) = _statements(policy["Properties"]["PolicyDocument"])
    assert st["Effect"] == "Allow"
    assert sorted(_as_list(st["Action"])) == ["kms:Decrypt", "kms:GenerateDataKey*"]
    assert st["Resource"] == "NotificationsKmsKeyArn"
    assert st["Condition"] == {"StringEquals": {"kms:ViaService": "sns.${AWS::Region}.amazonaws.com"}}
    # Nothing else in the IAM stack references the topic key.
    others = [n for n, r in t["Resources"].items()
              if n != "TaskRoleNotificationsKmsPolicy" and "NotificationsKmsKeyArn" in str(r)]
    assert others == []
    # The scheduler's data-key grant does not go through SNS: the topics use
    # the notifications key above.
    (data,) = _statements(t["Resources"]["TaskRoleKmsPolicy"]["Properties"]["PolicyDocument"])
    assert data["Resource"] == "KmsKeyArn"
    assert not [v for v in _as_list(data["Condition"]["StringEquals"]["kms:ViaService"]) if v.startswith("sns.")]


def test_deploy_creates_the_topic_key_before_iam_and_passes_it_on():
    notifications = DEPLOY_SRC.index('"${TEMPLATES_DIR}/06-notifications.yaml"')
    iam = DEPLOY_SRC.index('"${TEMPLATES_DIR}/03-iam.yaml"')
    # The collector's DLQ alert topic uses the key by its alias, so the
    # notifications stack must exist before the collector stack.
    collector = DEPLOY_SRC.index('"${TEMPLATES_DIR}/05-lambda-quota-collector.yaml"')
    output = DEPLOY_SRC.index('get_output "${STACK_PREFIX}-notifications" NotificationsKmsKeyArn')
    assert notifications < output < iam < collector
    for start in (iam, collector):
        block = DEPLOY_SRC[start:DEPLOY_SRC.index("\n\n", start)]
        assert re.search(r'"NotificationsKmsKeyArn=\$\{SNS_KMS_KEY_ARN\}"', block)
