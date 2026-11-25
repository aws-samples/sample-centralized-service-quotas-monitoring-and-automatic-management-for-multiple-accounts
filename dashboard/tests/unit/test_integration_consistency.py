"""Integration checks across templates, deploy.sh and the code.

These tests pin the seams between templates, deploy.sh and the code: every
parameter deploy.sh passes is declared, the Lambda zip has every collector
module, the KMS option reaches every store with matching IAM, the EMF
metrics match the monitoring stack, and webhooks use https only.
"""
from __future__ import annotations

import json
import re
from unittest.mock import MagicMock, patch

import pytest

from tests.unit import iam_eval
from tests.unit.test_web_tier_isolation import REPO, TEMPLATES, _template

DEPLOY = REPO / "deploy" / "scripts" / "deploy.sh"
BUILD_AND_PUSH = REPO / "deploy" / "scripts" / "build-and-push.sh"
LAMBDA_DIR = REPO / "deploy" / "lambda" / "quota_collector"


def _deploy_calls():
    """(template, [keys]) for every deploy_stack call in deploy.sh."""
    src = DEPLOY.read_text()
    arrays = {}
    for name, body in re.findall(r"^(\w+)=\(\n(.*?)^\)", src, re.S | re.M):
        arrays[name] = re.findall(r'"([A-Za-z0-9]+)=', body)
    for name, body in re.findall(r"^\s*(\w+)\+=\(\n(.*?)^\s*\)", src, re.S | re.M):
        arrays.setdefault(name, []).extend(re.findall(r'"([A-Za-z0-9]+)=', body))
    calls = []
    for m in re.finditer(r'deploy_stack \\\n\s*"\$\{TEMPLATES_DIR\}/([^"]+)" \\\n((?:.*\\\n)*.*\n)', src):
        body = m.group(2)
        keys = re.findall(r'"([A-Za-z0-9]+)=', body)
        for arr in re.findall(r'"\$\{(\w+)\[@\]\}"', body):
            keys += arrays[arr]
        calls.append((m.group(1), keys))
    return calls


def test_every_parameter_deploy_passes_is_declared():
    # deploy.sh drops undeclared keys with "Note: ... not passed."; none may be dropped.
    calls = _deploy_calls()
    assert len(calls) >= 12
    for template, keys in calls:
        declared = set(_template(template)["Parameters"])
        missing = sorted(set(keys) - declared)
        assert not missing, f"{template}: deploy.sh passes undeclared {missing}"


def test_secrets_and_collector_stacks_get_the_kms_key():
    calls = dict((t, k) for t, k in _deploy_calls())
    for template in ("00-database.yaml", "02-ecr.yaml", "03-iam.yaml", "04-service.yaml",
                     "05-lambda-quota-collector.yaml", "06-notifications.yaml", "07-secrets.yaml",
                     "08-artifacts.yaml"):
        assert "KmsKeyArn" in calls[template], template


def _kms_key_variables():
    """[(offset, template, variable passed as KmsKeyArn)] for every deploy_stack call."""
    src = DEPLOY.read_text()
    arrays: dict[str, str] = {}
    for name, body in re.findall(r"^\s*(\w+)\+?=\(\n(.*?)^\s*\)", src, re.S | re.M):
        arrays[name] = arrays.get(name, "") + body
    found = []
    for m in re.finditer(r'deploy_stack \\\n\s*"\$\{TEMPLATES_DIR\}/([^"]+)" \\\n((?:.*\\\n)*.*\n)', src):
        body = m.group(2) + "".join(arrays[a] for a in re.findall(r'"\$\{(\w+)\[@\]\}"', m.group(2)))
        for var in re.findall(r'"KmsKeyArn=\$\{(\w+)\}"', body):
            found.append((m.start(), m.group(1), var))
    return src, found


def test_only_database_and_notifications_get_the_operator_key():
    _src, found = _kms_key_variables()
    operator = sorted({t for _o, t, v in found if v == "KMS_KEY_ARN"})
    assert operator == ["00-database.yaml", "06-notifications.yaml"]
    data = {t for _o, t, v in found if v == "DATA_KMS_KEY_ARN"}
    assert data == {"02-ecr.yaml", "03-iam.yaml", "04-service.yaml", "05-lambda-quota-collector.yaml",
                    "07-secrets.yaml", "08-artifacts.yaml"}
    assert {v for _o, _t, v in found} == {"KMS_KEY_ARN", "DATA_KMS_KEY_ARN"}
    # Both service passes and both artifacts branches get the data key.
    assert [t for _o, t, v in found].count("04-service.yaml") == 2
    assert [t for _o, t, v in found if v == "DATA_KMS_KEY_ARN"].count("08-artifacts.yaml") == 2


def test_database_is_deployed_before_every_stack_that_gets_the_data_key():
    src, found = _kms_key_variables()
    (database,) = [o for o, t, _v in found if t == "00-database.yaml"]
    read = src.index('DATA_KMS_KEY_ARN="$(get_output "${STACK_PREFIX}-database" DataKmsKeyArn)"')
    assert database < read
    block = src[read:src.index("\nfi\n", read)]
    assert '"${DATA_KMS_KEY_ARN}" == "None"' in block and "exit 1" in block
    users = [o for o, _t, v in found if v == "DATA_KMS_KEY_ARN"]
    assert users and read < min(users)


def test_deploy_skips_ecr_for_an_existing_repository_without_kms():
    src = DEPLOY.read_text()
    query = src.index("'repositories[0].encryptionConfiguration.encryptionType'")
    ecr = src.index('"${TEMPLATES_DIR}/02-ecr.yaml"')
    assert query < ecr
    guard = src[query:ecr]
    assert '"${ECR_ENCRYPTION}" != "KMS"' in guard and "NOTE:" in guard
    assert "docs/deployment.md" in guard


def test_build_and_push_creates_the_database_stack_before_ecr():
    src = BUILD_AND_PUSH.read_text()
    database = src.index("templates/00-database.yaml")
    output = src.index("OutputKey=='DataKmsKeyArn'")
    ecr = src.index("templates/02-ecr.yaml")
    assert database < output < ecr
    assert '"KmsKeyArn=${KMS_KEY_ARN}"' in src[database:output]
    assert "jq -r '.KmsKeyArn // empty'" in src[:database]
    assert '"KmsKeyArn=${DATA_KMS_KEY_ARN}"' in src[ecr:src.index("--no-fail-on-empty-changeset", ecr)]


def _calls_for(template):
    return [keys for t, keys in _deploy_calls() if t == template]


def test_one_networking_call_without_alb_parameters():
    src = DEPLOY.read_text()
    calls = _calls_for("01-networking.yaml")
    assert len(calls) == 1
    assert "AlbListenerPort" not in src and "CloudFrontOriginSecurityGroupId" not in src
    assert "AlbListenerPort" not in _template("01-networking.yaml")["Parameters"]


def test_service_passes_get_the_web_tier_parameters():
    calls = _calls_for("04-service.yaml")
    assert len(calls) == 2
    params = _template("04-service.yaml")["Parameters"]
    for keys in calls:
        for key in ("WebFunctionMemory", "WebProvisionedConcurrency", "ApiGatewayCloudWatchRoleArn",
                    "WebReservedConcurrency", "WebAuthorizerReservedConcurrency", "WebAuthorizerRoleArn",
                    "ArtifactsBucket", "WebAuthorizerCodeS3Key", "WebMaxConcurrentExports",
                    "WebMaxExportsPerUser"):
            assert key in keys, key
            assert key in params, key
        for key in ("AccessLogsBucket", "EnableAccessLogs", "CustomDomainName", "ViewerCertificateArn",
                    "OriginDomainName", "OriginCertificateArn", "AlbSecurityGroupId", "TaskCpu"):
            assert key not in keys, key
            assert key not in params, key
    # The artifacts stack no longer takes EnableAccessLogs (ALB logs only, in the service stack).
    assert all("EnableAccessLogs" not in keys for keys in _calls_for("08-artifacts.yaml"))


def test_dashboard_url_comes_from_the_service_output():
    src = DEPLOY.read_text()
    assert 'DASHBOARD_URL="$(get_output "${STACK_PREFIX}-service" DashboardUrl)"' in src
    assert "CloudFrontDomainName" not in src and "CF_DOMAIN" not in src
    assert src.count('"CallbackUrl=${DASHBOARD_URL}auth/callback"') == 2
    assert src.count('"LogoutUrl=${DASHBOARD_URL}"') == 2
    assert '--callback-urls "${DASHBOARD_URL}auth/callback"' in src
    assert '--logout-urls "${DASHBOARD_URL}"' in src
    url = _template("04-service.yaml")["Outputs"]["DashboardUrl"]["Value"]
    assert url == "https://${RestApi}.execute-api.${AWS::Region}.${AWS::URLSuffix}/prod/"


def test_unmanaged_artifacts_bucket_stops_the_deploy():
    src = DEPLOY.read_text()
    start = src.index('elif aws s3api head-bucket --bucket "${ARTIFACTS_BUCKET}"')
    branch = src[start:src.index("\nelse\n", start)]
    assert "create-change-set --change-set-type IMPORT" in branch
    assert branch.rstrip().endswith("exit 1")


def test_lambda_zip_has_every_collector_module():
    line = next(l for l in DEPLOY.read_text().splitlines() if 'code.zip" handler.py' in l)
    packaged = set(re.findall(r"(\w+\.py)", line))
    modules = {p.name for p in LAMBDA_DIR.glob("*.py") if p.name != "__init__.py"}
    assert modules <= packaged, sorted(modules - packaged)


def test_template_stack_name_defaults_are_quotawarden():
    for path in sorted(TEMPLATES.glob("*.yaml")):
        params = _template(path.name).get("Parameters", {})
        if "StackName" in params:
            assert params["StackName"]["Default"] == "quotawarden", path.name
    assert "partner-dashboard" not in "".join(p.read_text() for p in TEMPLATES.glob("*.yaml"))


def test_collector_concurrency_allows_the_sizing_rows_and_matches_deploy():
    params = _template("05-lambda-quota-collector.yaml")["Parameters"]
    for name in ("ReservedConcurrency", "MaximumConcurrency"):
        assert params[name]["MaxValue"] == 1000
    src = DEPLOY.read_text()
    assert f'get_param_or ReservedConcurrency {params["ReservedConcurrency"]["Default"]})' in src
    assert f'get_param_or MaximumConcurrency {params["MaximumConcurrency"]["Default"]})' in src


def test_collector_log_group_has_retention():
    res = _template("05-lambda-quota-collector.yaml")["Resources"]
    assert res["CollectorLogGroup"]["Properties"]["RetentionInDays"] == "LogRetentionDays"
    fn = res["QuotaWardenQuotaCollector"]["Properties"]
    assert fn["LoggingConfig"]["LogGroup"] == "CollectorLogGroup"


def test_admins_group_exists_for_deploy():
    groups = {r["Properties"]["GroupName"] for r in _template("05-auth.yaml")["Resources"].values()
              if r["Type"] == "AWS::Cognito::UserPoolGroup"}
    assert {"QuotaWardenAdmins", "QuotaWardenViewers"} <= groups
    assert "--group-name QuotaWardenAdmins" in DEPLOY.read_text()


# --- KMS data key -------------------------------------------------------------------

DATA_KEY = ["HasKmsKey", "KmsKeyArn", "DataKey.Arn"]
KEY_ARN_PATTERN = "^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[0-9a-f-]+$"
DATA_KEY_TEMPLATES = ("02-ecr.yaml", "03-iam.yaml", "04-service.yaml", "05-lambda-quota-collector.yaml",
                      "07-secrets.yaml", "08-artifacts.yaml")


def test_every_table_uses_the_data_key():
    res = _template("00-database.yaml")["Resources"]
    tables = {k: r for k, r in res.items() if r["Type"] == "AWS::DynamoDB::Table"}
    assert len(tables) == 12
    for name, r in tables.items():
        sse = r["Properties"]["SSESpecification"]
        assert sse == {"SSEEnabled": True, "SSEType": "KMS", "KMSMasterKeyId": DATA_KEY}, name
        assert "checkov" not in (r.get("Metadata") or {}), name


@pytest.mark.parametrize("template", DATA_KEY_TEMPLATES)
def test_consuming_stacks_require_the_data_key(template):
    t = _template(template)
    param = t["Parameters"]["KmsKeyArn"]
    assert "Default" not in param  # deploy.sh must pass it
    assert param["AllowedPattern"] == KEY_ARN_PATTERN
    assert "DataKmsKeyArn output of the database stack" in param["Description"]
    assert "HasKmsKey" not in (t.get("Conditions") or {})


def test_every_secret_uses_the_data_key():
    res = _template("07-secrets.yaml")["Resources"]
    secrets = [r for r in res.values() if r["Type"] == "AWS::SecretsManager::Secret"]
    assert len(secrets) == 5
    for r in secrets:
        assert r["Properties"]["KmsKeyId"] == "KmsKeyArn"
        assert "Metadata" not in r


def test_queues_and_log_groups_use_the_data_key():
    res = _template("05-lambda-quota-collector.yaml")["Resources"]
    for name in ("QuotaWardenQuotaCollection", "QuotaWardenQuotaCollectionDLQ"):
        props = res[name]["Properties"]
        assert "SqsManagedSseEnabled" not in props
        assert props["KmsMasterKeyId"] == "KmsKeyArn"
    assert res["CollectorLogGroup"]["Properties"]["KmsKeyId"] == "KmsKeyArn"
    assert "Metadata" not in res["CollectorLogGroup"]
    log_group = _template("04-service.yaml")["Resources"]["LogGroup"]
    assert log_group["Properties"]["KmsKeyId"] == "KmsKeyArn"
    assert "Metadata" not in log_group


def test_ecr_repository_uses_the_data_key():
    repo = _template("02-ecr.yaml")["Resources"]["EcrRepository"]
    assert repo["Properties"]["EncryptionConfiguration"] == {"EncryptionType": "KMS", "KmsKey": "KmsKeyArn"}
    assert "Metadata" not in repo


def _kms_policy(template, logical):
    r = _template(template)["Resources"][logical]
    assert "Condition" not in r
    vias = []
    for st in r["Properties"]["PolicyDocument"]["Statement"]:
        assert st["Effect"] == "Allow" and st["Resource"] == "KmsKeyArn"
        cond = st["Condition"]["StringEquals"]
        if "kms:ViaService" not in cond:
            # Only the web function's own environment (Lambda) may go without a service.
            assert list(cond) == ["kms:EncryptionContext:LambdaFunctionName"]
            continue
        via = cond["kms:ViaService"]
        vias += [via] if isinstance(via, str) else via
    return st, vias


@pytest.mark.parametrize("template,logical,services", [
    ("03-iam.yaml", "TaskRoleKmsPolicy", {"dynamodb", "sqs"}),
    ("03-iam.yaml", "WebTaskRoleKmsPolicy", {"dynamodb", "secretsmanager"}),
    ("03-iam.yaml", "ExecutionRoleKmsPolicy", {"secretsmanager"}),
    ("05-lambda-quota-collector.yaml", "CollectorKmsPolicy", {"dynamodb", "sqs"}),
])
def test_data_key_grants_are_unconditional_and_scoped(template, logical, services):
    _st, via = _kms_policy(template, logical)
    assert {v.split(".")[0] for v in via} == services


def _web_role_kms_statements():
    """The web role's inline statements plus its data-key policy, with the key ARN filled in."""
    res = _template("03-iam.yaml")["Resources"]
    stmts = [st for p in res["WebTaskRole"]["Properties"]["Policies"] for st in p["PolicyDocument"]["Statement"]]
    assert res["WebTaskRoleKmsPolicy"]["Properties"]["Roles"] == ["WebTaskRole"]
    for st in res["WebTaskRoleKmsPolicy"]["Properties"]["PolicyDocument"]["Statement"]:
        stmts.append({**st, "Resource": DATA_KEY_ARN} if st["Resource"] == "KmsKeyArn" else st)
    return stmts


DATA_KEY_ARN = "arn:aws:kms:eu-west-1:111122223333:key/00000000-0000-0000-0000-00000000da7a"
EXTERNAL_ID_KEY_ARN = "arn:aws:kms:eu-west-1:111122223333:key/00000000-0000-0000-0000-0000000e1d00"
VIA_DYNAMODB = "dynamodb.eu-west-1.amazonaws.com"


def test_web_role_decrypts_the_data_key_through_dynamodb_and_secrets_manager_only():
    stmts = _web_role_kms_statements()
    assert iam_eval.allows(stmts, "kms:Decrypt", DATA_KEY_ARN, context={"kms:ViaService": VIA_DYNAMODB})
    assert iam_eval.allows(stmts, "kms:Decrypt", DATA_KEY_ARN,
                           context={"kms:ViaService": "secretsmanager.eu-west-1.amazonaws.com"})
    assert iam_eval.allows(stmts, "kms:Decrypt", DATA_KEY_ARN,
                           context={"kms:EncryptionContext:LambdaFunctionName": "qg-web"})
    assert not iam_eval.allows(stmts, "kms:Decrypt", DATA_KEY_ARN,
                               context={"kms:EncryptionContext:LambdaFunctionName": "other"})
    assert not iam_eval.allows(stmts, "kms:Decrypt", DATA_KEY_ARN,
                               context={"kms:ViaService": "sqs.eu-west-1.amazonaws.com"})
    assert not iam_eval.allows(stmts, "kms:Decrypt", DATA_KEY_ARN)


def test_web_role_is_denied_the_external_id_key():
    stmts = _web_role_kms_statements()
    by_alias = {"kms:ViaService": VIA_DYNAMODB, "kms:ResourceAliases": ["alias/qg-externalid"]}
    by_context = {"kms:ViaService": VIA_DYNAMODB, "kms:EncryptionContext:qw_stack": "qg"}
    for context in (by_alias, by_context):
        assert not iam_eval.allows(stmts, "kms:Decrypt", EXTERNAL_ID_KEY_ARN, context=context)
        # The Deny wins even where the data-key Allow would match the request.
        assert not iam_eval.allows(stmts, "kms:Decrypt", DATA_KEY_ARN, context=context)


def test_web_role_still_cannot_decrypt_external_ids():
    role = _template("03-iam.yaml")["Resources"]["WebTaskRole"]["Properties"]
    stmts = [st for p in role["Policies"] for st in p["PolicyDocument"]["Statement"]]
    denies = {st["Sid"]: st for st in stmts if st["Effect"] == "Deny"}
    assert denies["NoExternalIdDecrypt"]["Condition"]["ForAnyValue:StringEquals"] == {
        "kms:ResourceAliases": "alias/${StackName}-externalid"}
    assert denies["NoExternalIdContextDecrypt"]["Condition"] == {
        "Null": {"kms:EncryptionContext:qw_stack": "false"}}
    # The key policy denies the web role as well.
    key = _template("00-database.yaml")["Resources"]["ExternalIdKey"]["Properties"]["KeyPolicy"]
    assert any(st["Effect"] == "Deny" and st["Action"] == "kms:Decrypt" for st in key["Statement"])


def test_iam_data_templates_have_no_hardcoded_partition():
    for name in ("00-database.yaml", "03-iam.yaml", "05-lambda-quota-collector.yaml", "07-secrets.yaml"):
        assert "arn:aws:" not in (TEMPLATES / name).read_text(), name


# --- EMF metrics --------------------------------------------------------------------

def test_metric_names_match_the_monitoring_stack():
    from app.services import metrics

    params = _template("10-monitoring.yaml")["Parameters"]
    assert params["MetricsNamespace"]["Default"] == metrics.DEFAULT_NAMESPACE
    assert params["DispatchSkippedMetricName"]["Default"] == metrics.DISPATCH_SKIPPED
    assert params["CycleDurationMetricName"]["Default"] == metrics.CYCLE_DURATION


def test_emf_line_shape(capsys):
    from app.services import metrics

    metrics.emit("CycleDurationSeconds", 12.5, "Seconds", stack_name="qg-test")
    doc = json.loads(capsys.readouterr().out.strip())
    (directive,) = doc["_aws"]["CloudWatchMetrics"]
    assert directive["Namespace"] == "QuotaWarden"
    assert directive["Dimensions"] == [["StackName"]]
    assert directive["Metrics"] == [{"Name": "CycleDurationSeconds", "Unit": "Seconds"}]
    assert doc["StackName"] == "qg-test" and doc["CycleDurationSeconds"] == 12.5


def test_dispatch_skipped_only_when_something_was_skipped(capsys):
    from app.services import metrics

    metrics.dispatch_skipped(0)
    assert capsys.readouterr().out == ""
    metrics.dispatch_skipped(3)
    assert json.loads(capsys.readouterr().out)["DispatchSkipped"] == 3


def test_scheduler_and_dispatcher_emit_the_metrics():
    app_dir = REPO / "dashboard" / "app" / "services"
    assert "metrics.cycle_duration(" in (app_dir / "scheduler.py").read_text()
    assert (app_dir / "quota_dispatcher.py").read_text().count("metrics.dispatch_skipped(") == 2


# --- https-only webhooks (bandit B310) -----------------------------------------------

@pytest.mark.parametrize("url", ["http://hooks.example.com/x", "file:///etc/passwd", "ftp://x/y"])
def test_slack_refuses_non_https(url):
    from app.services import unhappy_path_processor as upp

    assert upp._clean_notification_url(url) == ""
    with patch.object(upp.urllib.request, "urlopen") as urlopen:
        assert upp.post_slack(url, {"text": "x"}) is None
        urlopen.assert_not_called()


def test_slack_https_still_posts():
    from app.services import unhappy_path_processor as upp

    resp = MagicMock()
    resp.__enter__.return_value.read.return_value = b"ok"
    with patch.object(upp.urllib.request, "urlopen", return_value=resp) as urlopen:
        assert upp.post_slack("https://hooks.example.com/x", {"text": "x"}) == "ok"
        urlopen.assert_called_once()


@pytest.mark.parametrize("base", ["http://jira.example.com", "file:///tmp"])
def test_jira_refuses_non_https(base):
    from app.clients import jira_client

    client = jira_client.JiraClient.__new__(jira_client.JiraClient)
    client._auth_header = "Basic x"
    with patch.object(jira_client.urllib.request, "urlopen") as urlopen:
        assert client._request("GET", f"{base}/rest/api/3/issue/X-1") is None
        urlopen.assert_not_called()
