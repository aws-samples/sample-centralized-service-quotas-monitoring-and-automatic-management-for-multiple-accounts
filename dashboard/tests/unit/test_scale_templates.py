"""Tables, key, grants and collector sizing in the templates."""

from __future__ import annotations

import pytest

from app.models.tables import TABLE_DEFINITIONS
from tests.unit.test_web_tier_isolation import TEMPLATES as _TEMPLATES, _template


def _db():
    return _template("00-database.yaml")["Resources"]


def _table(logical):
    return _db()[logical]["Properties"]


def _keys(props):
    return [(k["AttributeName"], k["KeyType"]) for k in props["KeySchema"]]


def _gsi(props, name):
    return next(g for g in props["GlobalSecondaryIndexes"] if g["IndexName"] == name)


# --- 00-database: tables ---------------------------------------------------------

NEW_TABLES = {
    "Accounts": [("account_id", "HASH")],
    "Summaries": [("scope", "HASH"), ("kind", "RANGE")],
    "AmRequests": [("request_id", "HASH"), ("target", "RANGE")],
    "Outbox": [("pk", "HASH"), ("sk", "RANGE")],
    "Sessions": [("session_id", "HASH")],
    "ServiceQuotas": [("pk", "HASH"), ("sk", "RANGE")],
}


@pytest.mark.parametrize("logical", sorted(NEW_TABLES))
def test_scale_table_keys_and_policies(logical):
    resource = _db()[logical]
    props = resource["Properties"]
    assert props["TableName"] == f"${{StackName}}-{logical}"
    assert _keys(props) == NEW_TABLES[logical]
    assert props["BillingMode"] == "PAY_PER_REQUEST"
    assert props["PointInTimeRecoverySpecification"] == {"PointInTimeRecoveryEnabled": True}
    assert resource["DeletionPolicy"] == "Retain" and resource["UpdateReplacePolicy"] == "Retain"
    assert {"Key": "Project", "Value": "StackName"} in props["Tags"]
    # The local/moto definitions match the template.
    assert _keys(TABLE_DEFINITIONS[logical]) == NEW_TABLES[logical]


@pytest.mark.parametrize("logical", ["Summaries", "AmRequests", "Outbox", "Sessions", "ServiceQuotas"])
def test_scale_tables_expire_rows(logical):
    assert _table(logical)["TimeToLiveSpecification"] == {"AttributeName": "expires_ttl", "Enabled": True}


def test_accounts_index_projects_only_public_fields():
    gsi = _gsi(_table("Accounts"), "ByStatus")
    assert _keys(gsi) == [("status", "HASH"), ("account_id", "RANGE")]
    assert gsi["Projection"]["ProjectionType"] == "INCLUDE"
    public = ["role_arn", "name", "am_mode", "created_at", "updated_at", "tags"]
    assert gsi["Projection"]["NonKeyAttributes"] == public
    assert not [a for a in gsi["Projection"]["NonKeyAttributes"] if a.startswith("external_id")]
    assert _gsi(TABLE_DEFINITIONS["Accounts"], "ByStatus")["Projection"] == gsi["Projection"]


def test_am_requests_index_by_status_and_time():
    gsi = _gsi(_table("AmRequests"), "ByStatus")
    assert _keys(gsi) == [("status", "HASH"), ("requested_at", "RANGE")]
    assert gsi["Projection"] == {"ProjectionType": "ALL"}


def test_service_quotas_sparse_usage_index():
    props = _table("ServiceQuotas")
    gsi = _gsi(props, "UsageIndex")
    assert _keys(gsi) == [("usage_pk", "HASH"), ("usage_sk", "RANGE")]
    assert gsi["Projection"] == {"ProjectionType": "ALL"}
    attrs = {a["AttributeName"]: a["AttributeType"] for a in props["AttributeDefinitions"]}
    assert attrs == {"pk": "S", "sk": "S", "usage_pk": "S", "usage_sk": "S", "usage_acct": "S"}
    assert _keys(_gsi(TABLE_DEFINITIONS["ServiceQuotas"], "UsageIndex")) == _keys(gsi)
    acct = _gsi(props, "AccountUsageIndex")
    assert _keys(acct) == [("usage_acct", "HASH"), ("sk", "RANGE")]
    assert acct["Projection"] == {"ProjectionType": "ALL"}
    assert _keys(_gsi(TABLE_DEFINITIONS["ServiceQuotas"], "AccountUsageIndex")) == _keys(acct)


def test_attribute_definitions_cover_only_key_attributes():
    for logical, resource in _db().items():
        if resource["Type"] != "AWS::DynamoDB::Table":
            continue
        props = resource["Properties"]
        used = {k["AttributeName"] for k in props["KeySchema"]}
        for gsi in props.get("GlobalSecondaryIndexes", []):
            used |= {k["AttributeName"] for k in gsi["KeySchema"]}
        assert {a["AttributeName"] for a in props["AttributeDefinitions"]} == used, logical


# --- 00-database: ExternalId key -------------------------------------------------

def test_external_id_key_rotates_and_denies_the_web_role():
    key = _db()["ExternalIdKey"]
    props = key["Properties"]
    assert props["EnableKeyRotation"] is True
    assert key["DeletionPolicy"] == "Retain"
    stmts = props["KeyPolicy"]["Statement"]
    admin = next(s for s in stmts if s["Effect"] == "Allow")
    assert admin["Principal"]["AWS"] == "arn:${AWS::Partition}:iam::${AWS::AccountId}:root"
    assert admin["Action"] == "kms:*"
    deny = next(s for s in stmts if s["Effect"] == "Deny")
    assert deny["Principal"] == {"AWS": "*"}
    assert deny["Action"] == "kms:Decrypt"
    assert deny["Condition"] == {"ArnLike": {
        "aws:PrincipalArn": "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/${StackName}-web-task-role"}}


def test_external_id_alias_and_outputs():
    db = _template("00-database.yaml")
    alias = db["Resources"]["ExternalIdKeyAlias"]["Properties"]
    assert alias == {"AliasName": "alias/${StackName}-externalid", "TargetKeyId": "ExternalIdKey"}
    outputs = db["Outputs"]
    assert outputs["ExternalIdKeyArn"]["Value"] == ["ExternalIdKey", "Arn"] or \
        outputs["ExternalIdKeyArn"]["Value"] == "ExternalIdKey.Arn"
    assert outputs["ExternalIdKeyArn"]["Export"]["Name"] == "${AWS::StackName}-ExternalIdKeyArn"
    assert outputs["AccountsTableName"]["Value"] == "Accounts"
    assert outputs["AccountsTableName"]["Export"]["Name"] == "${AWS::StackName}-AccountsTableName"


# --- 03-iam / 05-lambda: grants (C2) --------------------------------------------

def _actions(st):
    return [st["Action"]] if isinstance(st["Action"], str) else st["Action"]


def _resources(st):
    return [st["Resource"]] if isinstance(st["Resource"], str) else st["Resource"]


def _task_statements():
    res = _template("03-iam.yaml")["Resources"]
    return [st for r in res.values() if r["Type"] == "AWS::IAM::ManagedPolicy"
            and r["Properties"].get("Roles") == ["TaskRole"]
            for st in r["Properties"]["PolicyDocument"]["Statement"]]


def _web_statements():
    role = _template("03-iam.yaml")["Resources"]["WebTaskRole"]["Properties"]
    # Conditional statements (!If HasKmsKey) are checked in test_kms_integration.py.
    return [st for p in role["Policies"] for st in p["PolicyDocument"]["Statement"]
            if isinstance(st, dict)]


def _lambda():
    return _template("05-lambda-quota-collector.yaml")


def _lambda_statements():
    role = _lambda()["Resources"]["QuotaWardenQuotaCollectorRole"]["Properties"]
    # Skip conditional (!If) entries such as PublishQuotaAlerts.
    return [st for p in role["Policies"] for st in p["PolicyDocument"]["Statement"] if isinstance(st, dict)]


def _sid(stmts, sid):
    return next(st for st in stmts if st.get("Sid") == sid)


PREFIX_ARN = "arn:${AWS::Partition}:iam::*:role/${Prefix}*"


def _check_assume(stmts):
    st = _sid(stmts, "StsDirectAssumeRole")
    assert st["Effect"] == "Allow" and _actions(st) == ["sts:AssumeRole"]
    first, second, third = st["Resource"]
    assert first[0] == PREFIX_ARN and first[1]["Prefix"][0] == 0
    for cond, entry, index in (("HasPrefix2", second, 1), ("HasPrefix3", third, 2)):
        assert entry[0] == cond and entry[2] == "AWS::NoValue"
        assert entry[1][0] == PREFIX_ARN and entry[1][1]["Prefix"][0] == index
    # The org conditions exist only when the parameters are set.
    cond = st["Condition"]
    assert cond[0] == "HasOrgScope" and cond[2] == "AWS::NoValue"
    assert cond[1]["StringEquals"] == ["HasOrgIds", {"aws:ResourceOrgID": [",", "AllowedOrgIds"]}, "AWS::NoValue"]
    assert cond[1]["ForAnyValue:StringLike"] == [
        "HasOrgPaths", {"aws:ResourceOrgPaths": [",", "AllowedOrgPaths"]}, "AWS::NoValue"]


def _check_decrypt(stmts):
    st = _sid(stmts, "ExternalIdDecrypt")
    assert st["Effect"] == "Allow" and _actions(st) == ["kms:Decrypt"]
    assert st["Resource"] == "arn:${AWS::Partition}:kms:${AWS::Region}:${AWS::AccountId}:key/*"
    assert st["Condition"] == {
        "ForAnyValue:StringEquals": {"kms:ResourceAliases": "alias/${StackName}-externalid"},
        "StringEquals": {"kms:EncryptionContext:qw_stack": "StackName"},
    }


@pytest.mark.parametrize("name", ["03-iam.yaml", "05-lambda-quota-collector.yaml"])
def test_prefix_parameters_and_conditions(name):
    t = _template(name)
    params = t["Parameters"]
    assert "DirectAssumeRoleResources" not in params
    assert params["DirectRoleNamePrefix"]["Default"] == "QuotaWarden-Direct-"
    # Empty prefixes are rejected, so the grant can never become role/*.
    assert params["DirectRoleNamePrefix"]["AllowedPattern"] == "^[A-Za-z0-9+=.@_-]+(,[A-Za-z0-9+=.@_-]+){0,2}$"
    assert params["AllowedOrgIds"]["Default"] == "" and params["AllowedOrgPaths"]["Default"] == ""
    for cond in ("HasPrefix2", "HasPrefix3", "HasOrgIds", "HasOrgPaths", "HasOrgScope"):
        assert cond in t["Conditions"], (name, cond)
    assert "UsesDirectAssume" not in t["Conditions"]


def test_task_role_assume_and_decrypt_grants():
    stmts = _task_statements()
    _check_assume(stmts)
    _check_decrypt(stmts)
    assert not [st for st in stmts if any(a.startswith("secretsmanager:") for a in _actions(st))]


def test_lambda_role_assume_and_decrypt_grants():
    stmts = _lambda_statements()
    _check_assume(stmts)
    _check_decrypt(stmts)
    policies = [p["PolicyName"] for p in
                _lambda()["Resources"]["QuotaWardenQuotaCollectorRole"]["Properties"]["Policies"]]
    assert "CustomerAccess" in policies  # always present, not behind an !If


def test_web_role_cannot_read_account_secrets_or_decrypt():
    stmts = _web_statements()
    deny = _sid(stmts, "NoAccountSecrets")
    assert deny["Effect"] == "Deny"
    assert set(_actions(deny)) == {"dynamodb:GetItem", "dynamodb:BatchGetItem", "dynamodb:Query", "dynamodb:Scan"}
    # Base table only: the ByStatus index (public fields) stays readable.
    assert _resources(deny) == ["arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/${StackName}-Accounts"]
    guard = _sid(stmts, "NoCustomerAccess")
    assert guard["Effect"] == "Deny" and guard["Resource"] == "*"
    # The kms:Decrypt deny is scoped to the ExternalId key (by alias and by
    # its encryption context), so a customer managed KmsKeyArn stays usable.
    assert "kms:Decrypt" not in _actions(guard)
    by_alias = _sid(stmts, "NoExternalIdDecrypt")
    assert by_alias["Effect"] == "Deny" and _actions(by_alias) == ["kms:Decrypt"]
    assert by_alias["Condition"] == {
        "ForAnyValue:StringEquals": {"kms:ResourceAliases": "alias/${StackName}-externalid"}}
    by_context = _sid(stmts, "NoExternalIdContextDecrypt")
    assert by_context["Effect"] == "Deny" and _actions(by_context) == ["kms:Decrypt"]
    assert by_context["Condition"] == {"Null": {"kms:EncryptionContext:qw_stack": "false"}}
    assert not [st for st in stmts if st["Effect"] == "Allow"
                and any(a.startswith("kms:") for a in _actions(st))]


def test_web_role_queues_requests_and_manages_sessions_only():
    stmts = _web_statements()
    put = _sid(stmts, "AmRequestsPut")
    assert set(_actions(put)) == {"dynamodb:PutItem", "dynamodb:BatchWriteItem"}
    assert _resources(put) == ["arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/${StackName}-AmRequests"]
    resolve = _sid(stmts, "RecordsResolve")
    assert _actions(resolve) == ["dynamodb:UpdateItem"]
    assert _resources(resolve) == [
        "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/${StackName}-QuotaWardenRecords"]
    # BatchWriteItem is granted on AmRequests and nowhere else.
    assert [st.get("Sid") for st in stmts if st["Effect"] == "Allow"
            and "dynamodb:BatchWriteItem" in _actions(st)] == ["AmRequestsPut"]
    sessions = _sid(stmts, "SessionsReadWrite")
    assert set(_actions(sessions)) == {"dynamodb:GetItem", "dynamodb:PutItem",
                                       "dynamodb:UpdateItem", "dynamodb:DeleteItem"}
    assert _resources(sessions) == ["arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/${StackName}-Sessions"]


def test_lambda_dynamodb_grants():
    stmts = _lambda_statements()
    quotas = _sid(stmts, "WriteServiceQuotas")
    assert set(_actions(quotas)) == {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:BatchWriteItem",
                                     "dynamodb:BatchGetItem", "dynamodb:GetItem", "dynamodb:Query"}
    assert any(r.endswith("${DynamoTableQuotas}/index/*") for r in _resources(quotas))
    region = _sid(stmts, "WriteRegionCoverage")
    assert _actions(region) == ["dynamodb:UpdateItem"]
    assert region["Condition"]["ForAllValues:StringLike"]["dynamodb:Attributes"] == [
        "account_id", "region", "coverage_*", "last_completed_at", "in_flight_until"]
    registry = _sid(stmts, "ReadAccountRegistry")
    assert _actions(registry) == ["dynamodb:GetItem"]
    assert _resources(registry)[0].endswith(":table/${StackName}-Accounts")
    assert set(_actions(_sid(stmts, "WriteSummaries"))) == {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query"}
    assert _actions(_sid(stmts, "WriteOutbox")) == ["dynamodb:PutItem"]
    assessment = _sid(stmts, "WriteAssessmentStatus")
    assert _resources(assessment)[0].endswith(":table/${StackName}-QuotaWardenAccountConfig")
    assert assessment["Condition"]["ForAllValues:StringLike"]["dynamodb:Attributes"] == [
        "account_id", "assessment_*", "last_assessment_date"]
    assert set(_actions(_sid(stmts, "WriteAssessments"))) == {"dynamodb:PutItem", "dynamodb:BatchWriteItem"}
    send = _sid(stmts, "SendFollowUps")
    assert _actions(send) == ["sqs:SendMessage"]
    assert send["Resource"] in (["QuotaWardenQuotaCollection", "Arn"], "QuotaWardenQuotaCollection.Arn")


def test_lambda_has_no_secret_log_group_or_metric_grants():
    actions = [a for st in _lambda_statements() for a in _actions(st)]
    for banned in ("secretsmanager:GetSecretValue", "logs:CreateLogGroup", "cloudwatch:PutMetricData"):
        assert banned not in actions
    for name in ("03-iam.yaml", "05-lambda-quota-collector.yaml"):
        assert "DirectAssumeRoleResources" not in (_TEMPLATES / name).read_text()


def test_lambda_log_group_and_env():
    t = _lambda()
    res = t["Resources"]
    group = res["CollectorLogGroup"]["Properties"]
    assert group["LogGroupName"] == "/aws/lambda/${StackName}-QuotaCollector-logs"
    assert group["RetentionInDays"] == "LogRetentionDays"
    assert t["Parameters"]["LogRetentionDays"]["Default"] == 30
    logs = _sid(_lambda_statements(), "WriteLogs")
    assert set(_actions(logs)) == {"logs:CreateLogStream", "logs:PutLogEvents"}
    fn = res["QuotaWardenQuotaCollector"]["Properties"]
    assert fn["LoggingConfig"]["LogGroup"] == "CollectorLogGroup"
    env = fn["Environment"]["Variables"]
    assert "DIRECT_ROLE_ACCOUNT_MAP_SECRET_ARN" not in env
    assert env["QW_STACK_NAME"] == "StackName"
    for var, table in (("TABLE_ACCOUNTS", "Accounts"), ("TABLE_SUMMARIES", "Summaries"),
                       ("TABLE_OUTBOX", "Outbox"), ("TABLE_ACCOUNT_CONFIG", "QuotaWardenAccountConfig"),
                       ("TABLE_ASSESSMENTS", "QuotaWardenAssessments")):
        assert env[var] == f"${{StackName}}-{table}"
    assert env["USAGE_INDEX_NAME"] == "UsageIndex"
    assert env["QUEUE_URL"] == "QuotaWardenQuotaCollection"
    assert env["QW_FAKE_AWS"] == ["LoadTestFakeAwsOn", "1", "0"]
    assert t["Parameters"]["LoadTestFakeAws"]["Default"] == "false"


def test_lambda_concurrency_and_queue_sizing():
    t = _lambda()
    params = t["Parameters"]
    assert params["ReservedConcurrency"]["Default"] == 60 and params["ReservedConcurrency"]["MaxValue"] == 1000
    assert params["MaximumConcurrency"]["Default"] == 50 and params["MaximumConcurrency"]["MaxValue"] == 1000
    queue = t["Resources"]["QuotaWardenQuotaCollection"]["Properties"]
    assert queue["VisibilityTimeout"] == 1000
    assert queue["RedrivePolicy"]["maxReceiveCount"] == 3


def test_no_account_map_secret():
    """Accounts live only in the Accounts table: no map secret, no migration script."""
    t = _template("07-secrets.yaml")
    assert "DirectRoleAccountMapSecret" not in t["Resources"]
    assert "DirectRoleAccountMapSecretArn" not in t["Outputs"]
    assert not (_TEMPLATES.parents[1] / "scripts" / "migrate-account-map.sh").exists()


# --- Every DynamoDB call the web read model makes is allowed ---------------------

_READ_MODEL = _TEMPLATES.parents[2] / "dashboard" / "app" / "read_model.py"
_OP_ACTIONS = {
    "get_item": "dynamodb:GetItem",
    "batch_get_item": "dynamodb:BatchGetItem",
    "query": "dynamodb:Query",
    "batch_write_item": "dynamodb:BatchWriteItem",
}
_HELPER_OPS = {"get_row": "get_item", "batch_get": "batch_get_item",
               "_query_all": "query", "_stream": "query"}
from tests.unit import iam_eval  # noqa: E402

_table_arn = iam_eval.table_arn


def _web_allows(action, arn, stmts=None, attributes=None):
    """IAM evaluation of the web role, conditions included (see iam_eval)."""
    stmts = _web_statements() if stmts is None else stmts
    return iam_eval.allows(stmts, action, arn, attributes=attributes)


# Attributes of one AmRequests item, as actions_api.request_items writes it.
_AM_REQUEST_ATTRIBUTES = {"request_id", "target", "batch_id", "action", "mode", "status",
                          "requested_by", "requested_at", "expires_ttl"}


def _read_model_calls():
    """(logical table, boto3 op, uses IndexName) for every DynamoDB call in read_model.py."""
    import ast

    tree = ast.parse(_READ_MODEL.read_text())
    calls, ops = set(), set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        name = node.func.attr
        if name == "_call" and len(node.args) >= 2 and isinstance(node.args[1], ast.Attribute):
            op = node.args[1].attr
            ops.add(op)
            src = node.args[0]
            if isinstance(src, ast.Constant) and isinstance(src.value, str):
                calls.add((src.value, op, False))
        elif name in _HELPER_OPS:
            pos = 1 if name == "_stream" else 0
            if len(node.args) > pos and isinstance(node.args[pos], ast.Constant):
                indexed = any(k.arg == "IndexName" for k in node.keywords)
                calls.add((node.args[pos].value, _HELPER_OPS[name], indexed))
    return calls, ops


def test_web_role_allows_every_read_model_dynamodb_call():
    calls, ops = _read_model_calls()
    # A new boto3 operation in the read model must be mapped (and granted).
    assert ops <= set(_OP_ACTIONS), ops - set(_OP_ACTIONS)
    assert ("AmRequests", "batch_write_item", False) in calls
    tables = {t for t, _, _ in calls}
    assert {"Accounts", "AccountScope", "Summaries", "ServiceQuotas", "QuotaWardenRecords",
            "QuotaWardenRegionConfig", "QuotaWardenAccountConfig", "AmRequests"} <= tables
    for table, op, indexed in sorted(calls):
        action = _OP_ACTIONS[op]
        if table == "Accounts":
            # The base table holds ExternalId ciphertexts: index reads only.
            assert op == "query" and indexed, (table, op)
            assert _web_allows(action, _table_arn(table, "ByStatus"))
            assert not _web_allows(action, _table_arn(table))
            continue
        # Without a visible IndexName the call may hit the table or an index.
        targets = [_table_arn(table, "AnyIndex")] if indexed else [_table_arn(table), _table_arn(table, "AnyIndex")]
        if op != "query":
            targets = [_table_arn(table)]
        attributes = _AM_REQUEST_ATTRIBUTES if op == "batch_write_item" else None
        for arn in targets:
            assert _web_allows(action, arn, attributes=attributes), (table, op, arn)


def test_web_role_allows_record_resolution_and_nothing_wider():
    resolve = {"account_id", "quota_key", "path_status", "resolved_by", "resolved_at",
               "resolved_note", "resolved_version", "last_updated"}
    assert _web_allows("dynamodb:UpdateItem", _table_arn("QuotaWardenRecords"), attributes=resolve)
    # Any other record attribute (here the notification state) is refused.
    assert not _web_allows("dynamodb:UpdateItem", _table_arn("QuotaWardenRecords"),
                           attributes=resolve | {"notified_version"})
    for action in ("dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"):
        assert not _web_allows(action, _table_arn("QuotaWardenRecords")), action
    for table in ("Accounts", "AccountScope", "ServiceQuotas", "Summaries"):
        for action in ("dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:BatchWriteItem"):
            assert not _web_allows(action, _table_arn(table)), (table, action)
