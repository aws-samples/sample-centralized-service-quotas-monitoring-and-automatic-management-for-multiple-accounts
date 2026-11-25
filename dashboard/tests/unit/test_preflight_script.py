"""preflight.sh check 2: parameter formats and legacy-key warnings, without AWS."""
from __future__ import annotations

import json
import subprocess

import pytest

from tests.unit.test_web_tier_isolation import REPO

PREFLIGHT = REPO / "deploy" / "scripts" / "preflight.sh"
SYS_PATH = "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"
MINIMAL = {"StackName": "qg", "RegionAllowlist": "us-east-1,eu-west-1"}


def _run(tmp_path, extra, region=None):
    params = tmp_path / "p.json"
    params.write_text(json.dumps({**MINIMAL, **extra}))
    env = {"PATH": SYS_PATH}
    if region:
        env["AWS_REGION"] = region
    r = subprocess.run(["bash", str(PREFLIGHT), str(params)], capture_output=True, text=True,
                       env=env)
    return r.returncode, r.stdout + r.stderr


def test_minimal_file_passes(tmp_path):
    rc, out = _run(tmp_path, {})
    assert rc == 0, out
    assert "[FAIL]" not in out and "[WARN]" not in out


def test_full_valid_file_passes(tmp_path):
    rc, out = _run(tmp_path, {
        "AllowedOrgIds": "o-abcdefghij,o-0123456789ab",
        "AllowedOrgPaths": "o-abcdefghij/r-ab12/ou-ab12-11111111/",
        "KmsKeyArn": "arn:aws-us-gov:kms:us-gov-west-1:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab",
        "WafRateLimit": 2000, "LogRetentionDays": "90", "UsePrivateSubnets": True,
        "UseNatGateway": "true", "CreateVpcEndpoints": "false",
        "ReadonlyRootFilesystem": "true", "WebFunctionMemory": "1769", "WebProvisionedConcurrency": 2,
        "WebReservedConcurrency": 50,
        "ReservedConcurrency": 220, "MaximumConcurrency": 200,
        "AlertEmail": "ops@example.com",
    })
    assert rc == 0, out
    assert "[FAIL]" not in out


@pytest.mark.parametrize("extra, message", [
    ({"RegionAllowlist": ""}, "RegionAllowlist is empty"),
    ({"AllowedOrgIds": "o-short"}, "AllowedOrgIds must be organization IDs"),
    ({"AllowedOrgPaths": "r-ab12/ou-x/"}, "AllowedOrgPaths must start with o-<org>/r-<root>/"),
    ({"KmsKeyArn": "alias/aws/sns"}, "KmsKeyArn must be a KMS key ARN"),
    ({"WafRateLimit": 99}, "WafRateLimit must be at least 100"),
    ({"WafRateLimit": "lots"}, "WafRateLimit must be a whole number"),
    ({"LogRetentionDays": 31}, "LogRetentionDays must be one of"),
    ({"UseNatGateway": "yes"}, "UseNatGateway must be true or false"),
    ({"ReadonlyRootFilesystem": "no"}, "ReadonlyRootFilesystem must be true or false"),
    ({"UsePrivateSubnets": "maybe"}, "UsePrivateSubnets must be true or false"),
    ({"CreateVpcEndpoints": "off"}, "CreateVpcEndpoints must be true or false"),
    ({"WebFunctionMemory": 1500}, "WebFunctionMemory must be one of 512, 1024, 1769, 2048, 3008"),
    ({"WebProvisionedConcurrency": 21}, "WebProvisionedConcurrency must be 0 to 20"),
    ({"WebProvisionedConcurrency": 10, "WebReservedConcurrency": 8},
     "WebReservedConcurrency (8) must be at least 5 and at least WebProvisionedConcurrency (10)"),
    ({"ReservedConcurrency": 10, "MaximumConcurrency": 20}, "MaximumConcurrency (20) is above ReservedConcurrency (10)"),
    ({"ReservedConcurrency": 1200, "MaximumConcurrency": 20}, "ReservedConcurrency (1200) is above"),
    ({"AdminEmail": "not an email"}, "AdminEmail is not a single email address"),
    ({"WebReservedConcurrency": 50, "WebAuthorizerReservedConcurrency": 20},
     "WebAuthorizerReservedConcurrency (20) must be at least WebReservedConcurrency (50)"),
    ({"ApiThrottleBurstLimit": 5}, "ApiThrottleBurstLimit must be 10 to 5000"),
    ({"ApiThrottleRateLimit": 0}, "ApiThrottleRateLimit must be 1 to 10000"),
    ({"WebMaxConcurrentExports": 21},
     "WebMaxConcurrentExports (21) must be at most WebReservedConcurrency (120) minus ApiThrottleBurstLimit (100) = 20"),
    ({"WebMaxConcurrentExports": 0}, "WebMaxConcurrentExports must be 1 to 100"),
    ({"WebMaxExportsPerUser": 11}, "WebMaxExportsPerUser must be 1 to 10"),
    ({"WebMaxConcurrentExports": 2, "WebMaxExportsPerUser": 3},
     "WebMaxExportsPerUser (3) must be at most WebMaxConcurrentExports (2)"),
])
def test_bad_values_fail(tmp_path, extra, message):
    rc, out = _run(tmp_path, extra)
    assert rc == 1, out
    assert "[FAIL]" in out and message in out


def test_private_subnets_without_nat_warns(tmp_path):
    rc, out = _run(tmp_path, {"UseNatGateway": "false"})
    assert rc == 0, out
    assert "[WARN] UsePrivateSubnets=true with UseNatGateway=false" in out
    rc, out = _run(tmp_path, {"UseNatGateway": "false", "UsePrivateSubnets": "false"})
    assert "UseNatGateway=false" not in out


def test_old_map_checks_are_gone():
    src = PREFLIGHT.read_text()
    assert "DirectRoleAccountMap" not in src
    assert "migrate-account-map" not in src
    assert "entries need role_arn and external_id" not in src


def test_cloudfront_and_domain_checks_are_gone():
    src = PREFLIGHT.read_text()
    for gone in ("OPT_IN_REGIONS", "CustomDomainName", "OriginCertificateArn", "EnableAccessLogs", "WebDesiredCount"):
        assert gone not in src, gone


def test_provisioned_concurrency_warns_about_cost(tmp_path):
    rc, out = _run(tmp_path, {"WebProvisionedConcurrency": 1})
    assert rc == 0, out
    assert "[WARN] WebProvisionedConcurrency=1: billed per hour" in out


@pytest.mark.parametrize("region", ["us-east-1", "eu-west-1", "ap-southeast-2"])
def test_default_regions_pass(tmp_path, region):
    rc, out = _run(tmp_path, {}, region=region)
    assert rc == 0, out
    assert "opt-in Region" not in out


def test_burst_above_web_concurrency_warns(tmp_path):
    rc, out = _run(tmp_path, {"WebReservedConcurrency": 60, "ApiThrottleBurstLimit": 100})
    assert rc == 0, out
    assert "[WARN] ApiThrottleBurstLimit (100) is above WebReservedConcurrency (60)" in out


def test_default_web_concurrency_passes(tmp_path):
    rc, out = _run(tmp_path, {})
    assert "[ OK ] Web concurrency: stage burst 100, web 120, authorizer 120 reserved" in out, out


def test_large_reservations_warn_about_the_account_quota(tmp_path):
    rc, out = _run(tmp_path, {"WebReservedConcurrency": 410, "WebAuthorizerReservedConcurrency": 410,
                              "ReservedConcurrency": 100, "MaximumConcurrency": 50})
    assert rc == 0, out
    assert "[WARN] Reserved Lambda concurrency 920" in out and "at least 1020" in out


def test_default_export_cap_passes(tmp_path):
    rc, out = _run(tmp_path, {})
    assert rc == 0, out
    assert "[ OK ] CSV exports: at most 10 at once, 1 per user" in out
