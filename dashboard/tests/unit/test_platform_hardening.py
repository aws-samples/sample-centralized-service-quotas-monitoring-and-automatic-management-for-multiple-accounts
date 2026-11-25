"""ECR, SNS, artifacts and access-logs bucket hardening,
optional KmsKeyArn and partition-safe ARNs."""
from __future__ import annotations

import re

from tests.unit.test_web_tier_isolation import TEMPLATES, _template

PLATFORM_TEMPLATES = (
    "01-networking.yaml", "02-ecr.yaml", "04-service.yaml",
    "06-notifications.yaml", "08-artifacts.yaml", "10-monitoring.yaml",
)
KMS_PATTERN = "^$|^arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/[0-9a-f-]+$"


def _artifacts():
    return _template("08-artifacts.yaml")


def _statements(policy_name):
    return _artifacts()["Resources"][policy_name]["Properties"]["PolicyDocument"]["Statement"]


def test_ecr_tags_are_immutable():
    repo = _template("02-ecr.yaml")["Resources"]["EcrRepository"]["Properties"]
    assert repo["ImageTagMutability"] == "IMMUTABLE"
    assert repo["ImageScanningConfiguration"]["ScanOnPush"] is True


def test_sns_topics_use_kms_key_when_set_else_the_stack_key():
    t = _template("06-notifications.yaml")
    assert t["Parameters"]["KmsKeyArn"]["Default"] == ""
    assert t["Parameters"]["KmsKeyArn"]["AllowedPattern"] == KMS_PATTERN
    topics = [r for r in t["Resources"].values() if r["Type"] == "AWS::SNS::Topic"]
    assert len(topics) == 2
    for topic in topics:
        assert topic["Properties"]["KmsMasterKeyId"] == ["HasKmsKey", "KmsKeyArn", "NotificationsKey.Arn"]


def test_artifacts_bucket_uses_the_data_key():
    t = _artifacts()
    param = t["Parameters"]["KmsKeyArn"]
    assert "Default" not in param
    assert param["AllowedPattern"] == KMS_PATTERN.removeprefix("^$|")
    (rule,) = t["Resources"]["ArtifactsBucket"]["Properties"]["BucketEncryption"][
        "ServerSideEncryptionConfiguration"]
    assert rule["ServerSideEncryptionByDefault"] == {"SSEAlgorithm": "aws:kms", "KMSMasterKeyID": "KmsKeyArn"}
    assert rule["BucketKeyEnabled"] is True


def test_access_logs_bucket_always_exists_private_and_expires():
    t = _artifacts()
    # EnableAccessLogs now lives in the service stack (ALB logs only).
    assert "EnableAccessLogs" not in t["Parameters"]
    assert "Conditions" not in t or "CreateAccessLogs" not in t["Conditions"]
    assert t["Parameters"]["AccessLogRetentionDays"]["Default"] == 90
    bucket = t["Resources"]["AccessLogsBucket"]
    assert "Condition" not in bucket
    assert "Condition" not in t["Resources"]["AccessLogsBucketPolicy"]
    assert bucket["DeletionPolicy"] == "Retain"
    # The access-log bucket logs its own access into s3/access-logs/, so no
    # bucket needs a logging suppression.
    assert "guard" not in bucket["Metadata"]
    assert "CKV_AWS_18" not in {s["id"] for s in bucket["Metadata"]["checkov"]["skip"]}
    props = bucket["Properties"]
    assert props["LoggingConfiguration"] == {"LogFilePrefix": "s3/access-logs/"}
    assert props["BucketName"] == "${StackName}-access-logs-${AWS::AccountId}"
    assert props["VersioningConfiguration"] == {"Status": "Enabled"}
    sse = props["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]
    assert sse["ServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256"
    # Only S3 server access logs arrive (bucket policy, no ACLs).
    assert props["OwnershipControls"]["Rules"] == [{"ObjectOwnership": "BucketOwnerEnforced"}]
    rules = props["LifecycleConfiguration"]["Rules"]
    expiry = [r for r in rules if "ExpirationInDays" in r]
    assert expiry and expiry[0]["ExpirationInDays"] == "AccessLogRetentionDays"
    # No prefix filter: the expiry also covers the self-logs in s3/access-logs/.
    assert "Prefix" not in expiry[0] and "Filter" not in expiry[0]
    assert expiry[0]["NoncurrentVersionExpiration"] == {"NoncurrentDays": 1}
    assert any(r.get("ExpiredObjectDeleteMarker") is True for r in rules)
    output = t["Outputs"]["AccessLogsBucketName"]
    assert "Condition" not in output and output["Value"] == "AccessLogsBucket"
def test_artifacts_bucket_writes_server_access_logs():
    bucket = _artifacts()["Resources"]["ArtifactsBucket"]
    assert bucket["Properties"]["LoggingConfiguration"] == {
        "DestinationBucketName": "AccessLogsBucket", "LogFilePrefix": "s3/artifacts/"}
    assert bucket["DependsOn"] == "AccessLogsBucketPolicy"
    assert "checkov" not in bucket.get("Metadata", {})


def test_both_buckets_block_all_public_access():
    resources = _artifacts()["Resources"]
    for name in ("ArtifactsBucket", "AccessLogsBucket"):
        pab = resources[name]["Properties"]["PublicAccessBlockConfiguration"]
        assert pab == {
            "BlockPublicAcls": True, "BlockPublicPolicy": True,
            "IgnorePublicAcls": True, "RestrictPublicBuckets": True,
        }, name


def test_bucket_policies_deny_insecure_transport_and_grant_no_public_access():
    for policy in ("ArtifactsBucketPolicy", "AccessLogsBucketPolicy"):
        statements = _statements(policy)
        deny = [s for s in statements if s["Sid"] == "DenyInsecureTransport"]
        assert deny and deny[0]["Effect"] == "Deny"
        # A YAML boolean: the Guard rule S3_BUCKET_SSL_REQUESTS_ONLY compares to false.
        assert deny[0]["Condition"]["Bool"]["aws:SecureTransport"] is False
        for s in statements:
            if s["Effect"] == "Allow":
                assert s["Principal"] != "*" and "AWS" not in s["Principal"], policy


def test_log_delivery_is_scoped_to_this_account():
    statements = {s["Sid"]: s for s in _statements("AccessLogsBucketPolicy")}
    assert "AllowAlbLogDelivery" not in statements
    assert all(s.get("Principal") != {"Service": "logdelivery.elasticloadbalancing.amazonaws.com"}
               for s in statements.values())
    s3 = statements["AllowS3ServerAccessLogs"]
    assert s3["Principal"] == {"Service": "logging.s3.amazonaws.com"}
    assert s3["Action"] == "s3:PutObject"
    assert s3["Resource"] == "${AccessLogsBucket.Arn}/s3/artifacts/*"
    assert s3["Condition"] == {
        "ArnLike": {"aws:SourceArn": "arn:${AWS::Partition}:s3:::${StackName}-artifacts-${AWS::AccountId}"},
        "StringEquals": {"aws:SourceAccount": "AWS::AccountId"},
    }
    own = statements["AllowS3ServerAccessLogsSelf"]
    assert own["Principal"] == {"Service": "logging.s3.amazonaws.com"}
    assert own["Action"] == "s3:PutObject"
    assert own["Resource"] == "${AccessLogsBucket.Arn}/s3/access-logs/*"
    assert own["Condition"] == {
        "ArnLike": {"aws:SourceArn": "AccessLogsBucket.Arn"},
        "StringEquals": {"aws:SourceAccount": "AWS::AccountId"},
    }
    # Only S3 server access logs (no ALB or CloudFront delivery any more).
    assert set(statements) == {"DenyInsecureTransport", "AllowS3ServerAccessLogs", "AllowS3ServerAccessLogsSelf"}
def test_platform_templates_have_no_hardcoded_aws_partition():
    for name in PLATFORM_TEMPLATES:
        assert "arn:aws:" not in (TEMPLATES / name).read_text(), name


def test_arn_patterns_accept_other_partitions():
    samples = {
        "kms": "arn:{p}:kms:us-gov-west-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab",
        "sns": "arn:{p}:sns:cn-north-1:123456789012:qg-alerts",
        "secretsmanager": "arn:{p}:secretsmanager:us-east-1:123456789012:secret:qg-x",
    }
    checked = 0
    for name in PLATFORM_TEMPLATES:
        for param in _template(name).get("Parameters", {}).values():
            pattern = param.get("AllowedPattern", "")
            for svc, sample in samples.items():
                if f":{svc}:" in pattern:
                    for partition in ("aws", "aws-us-gov", "aws-cn"):
                        assert re.fullmatch(pattern, sample.format(p=partition)), (name, pattern)
                    checked += 1
    assert checked >= 6
