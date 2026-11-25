"""Secure template defaults."""

from __future__ import annotations

from tests.unit.test_web_tier_isolation import _template


def test_mfa_on_by_default_with_totp_and_token_revocation():
    t = _template("05-auth.yaml")
    # ON by default for a new pool; OPTIONAL stays available.
    assert t["Parameters"]["MfaConfiguration"]["Default"] == "ON"
    assert t["Parameters"]["MfaConfiguration"]["AllowedValues"] == ["ON", "OPTIONAL"]
    pool = t["Resources"]["UserPool"]["Properties"]
    assert pool["MfaConfiguration"] == "MfaConfiguration"
    assert pool["EnabledMfas"] == ["SOFTWARE_TOKEN_MFA"]
    assert pool["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True
    assert t["Resources"]["AppClient"]["Properties"]["EnableTokenRevocation"] is True


def test_nothing_is_open_to_the_world_and_the_task_sg_has_no_ingress():
    resources = _template("01-networking.yaml")["Resources"]
    ingress = [r["Properties"] for r in resources.values() if r.get("Type") == "AWS::EC2::SecurityGroupIngress"]
    assert all(p.get("CidrIp") != "0.0.0.0/0" for p in ingress)
    for r in resources.values():
        if r.get("Type") == "AWS::EC2::SecurityGroup":
            assert all(i.get("CidrIp") != "0.0.0.0/0" for i in r["Properties"].get("SecurityGroupIngress", []))
    task = resources["TaskSecurityGroup"]["Properties"]
    assert "SecurityGroupIngress" not in task
    # Unchanged description: changing it would replace the group.
    assert task["GroupDescription"] == "${StackName} Fargate task - ingress only from ALB"
    assert "AlbSecurityGroup" not in resources


def test_app_sends_security_headers_and_the_stage_has_a_regional_waf():
    from app import create_app
    from tests.unit.test_internal_api_auth import TestConfig
    headers = create_app(TestConfig).test_client().get("/api/v1/health").headers
    assert headers["Strict-Transport-Security"] == "max-age=31536000; includeSubDomains"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    csp = headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in csp and "object-src 'none'" in csp
    t = _template("04-service.yaml")
    resources = t["Resources"]
    assert resources["WebAcl"]["Properties"]["Scope"] == "REGIONAL"
    assert resources["WebAclAssociation"]["Condition"] == "CreateWaf"
    assert t["Conditions"]["CreateWaf"] == ["EnableWaf", "true"]
    assert t["Parameters"]["EnableWaf"]["Default"] == "true"


def test_point_in_time_recovery_on_every_table():
    tables = [r for r in _template("00-database.yaml")["Resources"].values()
              if r.get("Type") == "AWS::DynamoDB::Table"]
    assert len(tables) == 12
    for t in tables:
        assert t["Properties"]["PointInTimeRecoverySpecification"]["PointInTimeRecoveryEnabled"] is True


UNUSED_TABLES = (
    "CustomerAccounts", "AccessSessions", "TrustingRoles", "TAFindings", "Notifications",
    "SecurityPosture", "DownloadAuditLog", "CostSummary", "TrustedAdvisorSummary",
    "TrustedAdvisorCache",
)


def test_unused_tables_are_not_declared():
    from app.models.tables import TABLE_DEFINITIONS
    resources = _template("00-database.yaml")["Resources"]
    for name in UNUSED_TABLES:
        assert name not in resources and name not in TABLE_DEFINITIONS, name


def test_scheduler_role_has_no_customer_api_actions_in_the_central_account():
    """Service Quotas, Health, Support, Config and EC2 calls use the assumed role."""
    doc = _template("03-iam.yaml")["Resources"]["TaskRoleAwsApiPolicy"]["Properties"]["PolicyDocument"]
    actions = [a for s in doc["Statement"] for a in s["Action"]]
    assert sorted(actions) == ["kms:Decrypt", "sts:AssumeRole", "sts:GetCallerIdentity"]



def test_deploy_sh_mfa_default_on_for_new_pools_and_kept_for_existing_ones():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[3] / "deploy/scripts/deploy.sh").read_text()
    auth = src[src.index("# 5. Cognito Auth"):src.index('COGNITO_USER_POOL_ID="$(get_output')]
    existing, new = auth.split("\nelse\n", 1)
    assert "ParameterKey=='MfaConfiguration'" in existing
    assert '"MfaConfiguration=$(get_param_or CognitoMfa "${EXISTING_MFA}")"' in existing
    assert '"MfaConfiguration=$(get_param_or CognitoMfa ON)"' in new
    assert "CognitoMfa OPTIONAL" not in auth


def test_no_non_reserved_example_domains_in_the_dashboard():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "app"
    hits = [str(p) for p in root.rglob("*") if p.suffix in {".js", ".html", ".py"} and "company.com" in p.read_text(errors="ignore")]
    assert hits == []
