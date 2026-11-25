"""The web tier in 04-service.yaml: API Gateway REST API (Regional, TLS 1.2+,
STRICT) with a REQUEST authorizer on every method, the web Lambda function
behind the Lambda Web Adapter, and a regional WAF on the stage."""
from __future__ import annotations

import json

from tests.unit.test_web_tier_isolation import TEMPLATES, _template

STAGE_SOURCE_ARN = "arn:${AWS::Partition}:execute-api:${AWS::Region}:${AWS::AccountId}:${RestApi}/prod/*"


def _svc():
    return _template("04-service.yaml")


def _res():
    return _svc()["Resources"]


def test_rest_api_is_regional_with_the_tls13_policy_and_strict_access():
    api = _res()["RestApi"]["Properties"]
    assert api["EndpointConfiguration"] == {"Types": ["REGIONAL"]}
    assert api["SecurityPolicy"] == "SecurityPolicy_TLS13_1_2_2021_06"
    assert api["EndpointAccessMode"] == "STRICT"
    assert api["DisableExecuteApiEndpoint"] is False


def test_every_method_uses_the_authorizer_and_streams_from_the_alias():
    res = _res()
    methods = {k: r["Properties"] for k, r in res.items() if r["Type"] == "AWS::ApiGateway::Method"}
    assert set(methods) == {"ApiRootMethod", "ApiProxyMethod"}
    for name, m in methods.items():
        assert m["HttpMethod"] == "ANY", name
        assert m["AuthorizationType"] == "CUSTOM", name
        assert m["AuthorizerId"] == "ApiAuthorizer", name
        integ = m["Integration"]
        assert integ["Type"] == "AWS_PROXY" and integ["IntegrationHttpMethod"] == "POST", name
        assert integ["ResponseTransferMode"] == "STREAM", name
        assert "${WebFunctionAlias}" in integ["Uri"], name
        assert integ["Uri"].endswith("/response-streaming-invocations"), name
    assert res["ApiProxyResource"]["Properties"]["PathPart"] == "{proxy+}"


def test_authorizer_runs_on_every_request():
    auth = _res()["ApiAuthorizer"]["Properties"]
    assert auth["Type"] == "REQUEST"
    assert auth["AuthorizerResultTtlInSeconds"] == 0
    # No identity source: requests without a cookie (sign-in, callback) still reach it.
    assert "IdentitySource" not in auth
    assert "${WebAuthorizerFunction.Arn}" in auth["AuthorizerUri"]


def test_authorizer_function_is_private_encrypted_and_limited():
    fn = _res()["WebAuthorizerFunction"]["Properties"]
    assert fn["Role"] == "WebAuthorizerRoleArn"
    assert fn["KmsKeyArn"] == "KmsKeyArn"
    assert fn["ReservedConcurrentExecutions"] == "WebAuthorizerReservedConcurrency"
    assert fn["VpcConfig"][0] == "WebInVpc"
    assert fn["Code"] == {"S3Bucket": "ArtifactsBucket", "S3Key": "WebAuthorizerCodeS3Key"}
    assert fn["Handler"] == "handler.handler" and fn["Runtime"] == "python3.12"
    env = fn["Environment"]["Variables"]
    assert set(env) == {"SESSIONS_TABLE", "STAGE_NAME", "FLASK_SECRET_KEY_SECRET_ARN", "API_KEY_SECRET_ARN"}
    assert env["STAGE_NAME"] == "prod"
    assert _res()["WebAuthorizerLogGroup"]["Properties"]["KmsKeyId"] == "KmsKeyArn"


def test_invoke_permissions_are_scoped_to_this_api():
    res = _res()
    web = res["WebInvokePermission"]["Properties"]
    assert web["FunctionName"] == "WebFunctionAlias"
    assert web["Principal"] == "apigateway.amazonaws.com"
    assert web["SourceArn"] == STAGE_SOURCE_ARN
    auth = res["WebAuthorizerInvokePermission"]["Properties"]
    assert auth["Principal"] == "apigateway.amazonaws.com"
    assert auth["SourceArn"] == ("arn:${AWS::Partition}:execute-api:${AWS::Region}:${AWS::AccountId}:"
                                 "${RestApi}/authorizers/${ApiAuthorizer}")
    assert auth["SourceAccount"] == web["SourceAccount"] == "AWS::AccountId"


def test_gateway_responses_send_pages_to_sign_in_and_api_calls_401():
    res = _res()
    denied = res["ApiAccessDeniedResponse"]["Properties"]
    assert denied["ResponseType"] == "ACCESS_DENIED" and denied["StatusCode"] == "302"
    assert denied["ResponseParameters"]["gatewayresponse.header.Location"] == "'/prod/auth/login'"
    unauth = res["ApiUnauthorizedResponse"]["Properties"]
    assert unauth["ResponseType"] == "UNAUTHORIZED" and unauth["StatusCode"] == "401"
    body = json.loads(unauth["ResponseTemplates"]["application/json"])
    assert body == {"error": {"code": 401, "message": "Authentication required"}}
    for r in (denied, unauth):
        assert r["ResponseParameters"]["gatewayresponse.header.Cache-Control"] == "'no-store'"
    # The deployment is created after the gateway responses.
    assert {"ApiAccessDeniedResponse", "ApiUnauthorizedResponse"} <= set(res["ApiDeploymentV2"]["DependsOn"])


def test_stage_logs_tls_details_with_the_data_key():
    res = _res()
    stage = res["ApiStage"]["Properties"]
    assert stage["StageName"] == "prod" and stage["TracingEnabled"] is True
    assert stage["AccessLogSetting"]["DestinationArn"] == "ApiAccessLogGroup.Arn"
    fmt = stage["AccessLogSetting"]["Format"]
    assert "$context.tlsVersion" in fmt and "$context.cipherSuite" in fmt
    json.loads(fmt)
    assert stage["MethodSettings"][0]["DataTraceEnabled"] is False
    assert res["ApiAccessLogGroup"]["Properties"]["KmsKeyId"] == "KmsKeyArn"
    # The account-level logging role is created only when the Region has none, and kept.
    role = res["ApiGatewayCloudWatchRole"]
    assert role["Condition"] == "CreateApiGatewayAccount" and role["DeletionPolicy"] == "Retain"
    (trust,) = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert "Condition" not in trust
    assert res["ApiGatewayAccount"]["Condition"] == "CreateApiGatewayAccount"


def test_regional_waf_with_the_same_rules_on_the_stage():
    res = _res()
    acl = res["WebAcl"]["Properties"]
    assert acl["Scope"] == "REGIONAL"
    assert [r["Name"] for r in acl["Rules"]] == [
        "AWSManagedRulesCommonRuleSet", "AWSManagedRulesKnownBadInputsRuleSet", "RateLimitPerIp"]
    assert acl["Rules"][2]["Statement"]["RateBasedStatement"] == {"Limit": "WafRateLimit", "AggregateKeyType": "IP"}
    assoc = res["WebAclAssociation"]["Properties"]
    assert assoc["ResourceArn"] == "arn:${AWS::Partition}:apigateway:${AWS::Region}::/restapis/${RestApi}/stages/${ApiStage}"


def test_no_cloudfront_alb_or_web_autoscaling_left():
    for path in TEMPLATES.glob("*.yaml"):
        text = path.read_text()
        for gone in ("AWS::CloudFront::", "AWS::ElasticLoadBalancingV2::", "AWS::ApplicationAutoScaling::"):
            assert gone not in text, (path.name, gone)
    services = [k for k, r in _res().items() if r["Type"] == "AWS::ECS::Service"]
    assert services == ["SchedulerService"]
    assert "Condition" not in _res()["SchedulerService"]


def test_web_function_runs_the_image_behind_the_adapter():
    fn = _res()["WebFunction"]["Properties"]
    assert fn["PackageType"] == "Image" and fn["Code"] == {"ImageUri": "ImageUri"}
    assert fn["Role"] == "WebTaskRoleArn"
    assert fn["Timeout"] == 900
    assert fn["KmsKeyArn"] == "KmsKeyArn"
    assert fn["ReservedConcurrentExecutions"] == "WebReservedConcurrency"
    assert fn["VpcConfig"][0] == "WebInVpc"
    env = fn["Environment"]["Variables"]
    assert env["ENABLE_SCHEDULER"] == "false"
    assert env["QW_BASE_PATH"] == "/prod"
    assert env["AWS_LWA_INVOKE_MODE"] == "response_stream"
    assert env["AWS_LWA_PORT"] == env["PORT"] == "5000"
    assert env["AWS_LWA_READINESS_CHECK_PATH"] == "/api/v1/health"
    assert env["DASHBOARD_DOMAIN"] == "${RestApi}.execute-api.${AWS::Region}.${AWS::URLSuffix}"
    for key in ("AWS_REGION", "API_KEY", "FLASK_SECRET_KEY", "CLOUDFRONT_DOMAIN"):
        assert key not in env, key


def test_alias_and_optional_provisioned_concurrency():
    t = _svc()
    alias = t["Resources"]["WebFunctionAlias"]["Properties"]
    assert alias["Name"] == "live"
    assert alias["FunctionVersion"] == "WebFunctionVersion.Version"
    assert alias["ProvisionedConcurrencyConfig"][0] == "HasProvisionedConcurrency"
    assert t["Parameters"]["WebProvisionedConcurrency"]["Default"] == 0
    assert "${WebConfigRevision}" in t["Resources"]["WebFunctionVersion"]["Properties"]["Description"]
    # Lambda only publishes a version when the function itself changed.
    assert "${WebConfigRevision}" in t["Resources"]["WebFunction"]["Properties"]["Description"]


def test_outputs():
    out = _svc()["Outputs"]
    assert out["DashboardUrl"]["Value"].endswith("/prod/")
    for gone in ("CloudFrontDomainName", "ServiceName", "LoadBalancerFullName", "TargetGroupFullName"):
        assert gone not in out
    assert "Condition" not in out["SchedulerServiceName"]


def test_scheduler_task_keeps_a_read_only_root_and_a_tmp_volume():
    props = _res()["SchedulerTaskDefinition"]["Properties"]
    assert props["Volumes"] == [{"Name": "tmp"}]
    (c,) = props["ContainerDefinitions"]
    assert c["ReadonlyRootFilesystem"] == ["ReadOnlyRoot", True, False]
    (mount,) = c["MountPoints"]
    assert mount["SourceVolume"] == "tmp" and mount["ReadOnly"] is False
    assert mount["ContainerPath"] == "/" + mount["SourceVolume"]


def test_ecr_repository_lets_only_this_stacks_functions_pull():
    (st,) = _template("02-ecr.yaml")["Resources"]["EcrRepository"]["Properties"]["RepositoryPolicyText"]["Statement"]
    assert st["Principal"] == {"Service": "lambda.amazonaws.com"}
    assert sorted(st["Action"]) == ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    assert st["Condition"]["StringLike"]["aws:sourceArn"] == (
        "arn:${AWS::Partition}:lambda:${AWS::Region}:${AWS::AccountId}:function:${StackName}-*")


def test_streaming_methods_and_function_outlast_the_export_budget():
    """Defect 1: the 29 s integration timeout cut the quotas export silently.
    Integration timeout 900 s (streaming maximum), Lambda timeout 900 s, and
    the app's export budget (840 s) below both, so the app always writes its
    #truncated line before either limit closes the stream."""
    res = _res()
    fn = res["WebFunction"]["Properties"]
    budget = float(fn["Environment"]["Variables"]["QW_EXPORT_DEADLINE_SECONDS"])
    for name in ("ApiRootMethod", "ApiProxyMethod"):
        timeout_ms = res[name]["Properties"]["Integration"]["TimeoutInMillis"]
        assert timeout_ms == 900000, name
        assert fn["Timeout"] * 1000 >= timeout_ms, name
        assert budget + 30 <= timeout_ms / 1000, name
    from app.read_model import MAX_EXPORT_DEADLINE_SECONDS
    assert budget <= MAX_EXPORT_DEADLINE_SECONDS < fn["Timeout"]


def test_authorizer_throttles_and_failures_answer_429_not_500():
    """Defect 2: a throttled authorizer (Lambda 429) surfaced as HTTP 500
    (AUTHORIZER_CONFIGURATION_ERROR). Both authorizer error types and the stage
    throttle answer 429 with Retry-After; none of them lets a request through."""
    res = _res()
    by_type = {r["Properties"]["ResponseType"]: r["Properties"] for r in res.values()
               if r["Type"] == "AWS::ApiGateway::GatewayResponse"}
    for kind in ("AUTHORIZER_CONFIGURATION_ERROR", "AUTHORIZER_FAILURE", "THROTTLED"):
        r = by_type[kind]
        assert r["StatusCode"] == "429", kind
        params = r["ResponseParameters"]
        assert params["gatewayresponse.header.Retry-After"] in ("'1'", "'2'"), kind
        assert params["gatewayresponse.header.Cache-Control"] == "'no-store'", kind
        assert "Location" not in " ".join(params), kind
        body = json.loads(r["ResponseTemplates"]["application/json"])
        assert body["error"]["code"] == 429, kind
    deps = set(res["ApiDeploymentV2"]["DependsOn"])
    assert {"ApiAuthorizerConfigurationErrorResponse", "ApiAuthorizerFailureResponse",
            "ApiThrottledResponse"} <= deps
    assert "ApiDeployment" not in res


def test_stage_throttle_is_below_both_reserved_concurrencies():
    t = _svc()
    params = t["Parameters"]
    (ms,) = t["Resources"]["ApiStage"]["Properties"]["MethodSettings"]
    assert ms["ThrottlingBurstLimit"] == "ApiThrottleBurstLimit"
    assert ms["ThrottlingRateLimit"] == "ApiThrottleRateLimit"
    burst = params["ApiThrottleBurstLimit"]["Default"]
    web = params["WebReservedConcurrency"]["Default"]
    auth = params["WebAuthorizerReservedConcurrency"]["Default"]
    assert (burst, params["ApiThrottleRateLimit"]["Default"], web, auth) == (100, 100, 120, 120)
    # 80 simultaneous requests fit under the burst; the authorizer has at least
    # the web function's concurrency; the web function keeps room for exports.
    assert 80 <= burst < web <= auth


def test_export_cap_leaves_the_burst_room_in_the_web_reservation():
    t = _svc()
    params = t["Parameters"]
    exports = params["WebMaxConcurrentExports"]["Default"]
    per_user = params["WebMaxExportsPerUser"]["Default"]
    web = params["WebReservedConcurrency"]["Default"]
    burst = params["ApiThrottleBurstLimit"]["Default"]
    assert (exports, per_user) == (10, 1)
    assert 1 <= per_user <= exports <= web - burst
    env = t["Resources"]["WebFunction"]["Properties"]["Environment"]["Variables"]
    assert env["QW_MAX_CONCURRENT_EXPORTS"] == "WebMaxConcurrentExports"
    assert env["QW_MAX_EXPORTS_PER_USER"] == "WebMaxExportsPerUser"
