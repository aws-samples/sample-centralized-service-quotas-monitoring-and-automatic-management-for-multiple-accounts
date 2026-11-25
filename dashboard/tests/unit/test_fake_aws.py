"""Fake-AWS seam for synthetic load stacks."""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

from app import direct_scope
from app.config import Config
from app.services import fake_aws
from tests.unit.registry_fakes import patch_lambda_registry, patch_registry
from tests.unit.test_lambda_collector import handler  # noqa: F401  (fixture)

SYN1, SYN2 = "900000000001", "900000000002"
REAL = "123456789012"
LOAD_STACK = "qg-load-1"


def _map(*accounts):
    return {a: {"role_arn": f"arn:aws:iam::{a}:role/QuotaWarden-Direct-Collector",
                "external_id": "ext-id-123456"} for a in accounts}


@pytest.fixture
def fake_on(monkeypatch):
    monkeypatch.setenv("QW_FAKE_AWS", "1")
    for knob, value in {"QW_FAKE_THROTTLE_PCT": "0", "QW_FAKE_DENY_SERVICE_PCT": "0",
                        "QW_FAKE_DENY_REGION_PCT": "0", "QW_FAKE_LATENCY_MS": "0"}.items():
        monkeypatch.setenv(knob, value)


# --- guard ----------------------------------------------------------------------------

def test_guard_needs_flag_load_stack_and_synthetic_ids(monkeypatch):
    monkeypatch.delenv("QW_FAKE_AWS", raising=False)
    assert not fake_aws.fake_aws_allowed([SYN1], LOAD_STACK)
    monkeypatch.setenv("QW_FAKE_AWS", "true")  # only exactly "1" counts
    assert not fake_aws.fake_aws_allowed([SYN1], LOAD_STACK)
    monkeypatch.setenv("QW_FAKE_AWS", "1")
    assert fake_aws.fake_aws_allowed([SYN1, SYN2], LOAD_STACK)
    assert not fake_aws.fake_aws_allowed([REAL], LOAD_STACK)
    assert not fake_aws.fake_aws_allowed([SYN1, REAL], LOAD_STACK)
    assert not fake_aws.fake_aws_allowed(["90000000001"], LOAD_STACK)   # 11 digits
    assert not fake_aws.fake_aws_allowed([SYN1], "quotawarden-prod")
    with pytest.raises(RuntimeError, match="QW_FAKE_AWS_REFUSED"):
        fake_aws.assert_allowed([REAL], LOAD_STACK)


# --- orchestrator ----------------------------------------------------------------------

def _orch():
    from app.services.quotawarden_orchestrator import QuotaWardenOrchestrator

    class Cfg:
        AWS_REGION = "us-east-1"
        DIRECT_ROLE_NAME_PREFIX = "QuotaWarden-Direct-"
        DIRECT_ROLE_SESSION_NAME = "quotawarden-direct"

    M = MagicMock
    return QuotaWardenOrchestrator(db_client=M(), config=Cfg, health_event_collector=M(),
                                  happy_path_processor=M(), unhappy_path_processor=M(),
                                  support_level_detector=M())


def _client_names(mock_client):
    return [c.args[0] if c.args else c.kwargs.get("service_name") for c in mock_client.call_args_list]


def test_orchestrator_fake_session_never_calls_sts(monkeypatch, fake_on):
    patch_registry(monkeypatch, _map(SYN1))
    monkeypatch.setattr(Config, "STACK_NAME", LOAD_STACK)
    with patch("app.services.quotawarden_orchestrator.boto3.client") as client:
        session = _orch()._assume_direct_session(SYN1)
    assert isinstance(session, fake_aws.FakeSession)
    assert "sts" not in _client_names(client)
    regions = session.client("ec2").describe_regions(AllRegions=True)["Regions"]
    assert {"RegionName": "us-east-1", "OptInStatus": "opt-in-not-required"} in regions


@pytest.mark.parametrize("account,stack", [(REAL, LOAD_STACK), (SYN1, "quotawarden-prod")])
def test_orchestrator_refusal_never_falls_back_to_sts(monkeypatch, fake_on, account, stack):
    patch_registry(monkeypatch, _map(account))
    monkeypatch.setattr(Config, "STACK_NAME", stack)
    with patch("app.services.quotawarden_orchestrator.boto3.client") as client:
        with pytest.raises(RuntimeError, match="QW_FAKE_AWS_REFUSED"):
            _orch()._get_assumed_session(account)
    assert "sts" not in _client_names(client)


def test_orchestrator_unregistered_synthetic_account_is_still_refused(monkeypatch, fake_on):
    patch_registry(monkeypatch, _map(SYN1))
    monkeypatch.setattr(Config, "STACK_NAME", LOAD_STACK)
    with pytest.raises(ValueError, match="not registered"):
        _orch()._assume_direct_session(SYN2)


def test_orchestrator_without_flag_uses_real_sts(monkeypatch):
    monkeypatch.delenv("QW_FAKE_AWS", raising=False)
    patch_registry(monkeypatch, _map(SYN1))
    monkeypatch.setattr(Config, "STACK_NAME", LOAD_STACK)
    sts = MagicMock()
    sts.assume_role.return_value = {"Credentials": {"AccessKeyId": "A", "SecretAccessKey": "S",
                                                    "SessionToken": "T"}}
    with patch("app.services.quotawarden_orchestrator.boto3.client", return_value=sts) as client, \
            patch("app.services.quotawarden_orchestrator.boto3.Session", return_value="REAL"):
        assert _orch()._assume_direct_session(SYN1) == "REAL"
    assert "sts" in _client_names(client)
    sts.assume_role.assert_called_once()


# --- scheduler registry refresh -----------------------------------------------------------

def test_mixed_registry_is_refused_at_refresh(monkeypatch, fake_on, caplog):
    patch_registry(monkeypatch, _map(SYN1, REAL))

    class Cfg:
        STACK_NAME = LOAD_STACK

    db = MagicMock()
    db.get_item.return_value = None
    assert direct_scope.refresh_registry(Cfg, db) is None
    db.put_item.assert_not_called()
    assert "QW_FAKE_AWS_REFUSED" in caplog.text


def test_synthetic_registry_is_published(monkeypatch, fake_on):
    patch_registry(monkeypatch, _map(SYN1, SYN2))

    class Cfg:
        STACK_NAME = LOAD_STACK

    db = MagicMock()
    db.get_item.return_value = None
    assert direct_scope.refresh_registry(Cfg, db) == {SYN1, SYN2}
    db.put_item.assert_called_once()


# --- Lambda ------------------------------------------------------------------------------

def test_lambda_refusal_never_calls_sts(handler, monkeypatch, fake_on):
    patch_lambda_registry(monkeypatch, handler, _map(REAL))
    monkeypatch.setattr(handler, "QW_STACK_NAME", LOAD_STACK)
    with patch.object(handler.boto3, "client") as client:
        with pytest.raises(RuntimeError, match="QW_FAKE_AWS_REFUSED"):
            handler.get_direct_session(REAL)
    assert "sts" not in _client_names(client)


def test_lambda_job_with_fake_session_collects_and_writes_rows(handler, monkeypatch, fake_on):
    monkeypatch.setenv("QW_FAKE_SERVICES", "5")
    monkeypatch.setenv("QW_FAKE_QUOTAS_PER_SERVICE", "10")
    patch_lambda_registry(monkeypatch, handler, _map(SYN1))
    monkeypatch.setattr(handler, "QW_STACK_NAME", LOAD_STACK)
    monkeypatch.setattr(handler, "REGION_ALLOWLIST", frozenset({"us-east-1"}))
    monkeypatch.setattr(handler, "AWS_REGION", "us-east-1")
    monkeypatch.setattr(handler, "QUOTA_ALERTS_ENABLED", False)
    monkeypatch.setattr(handler, "_emit_metric", lambda *a, **k: None)
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name="us-east-1")
        ddb.create_table(TableName=handler.DYNAMO_TABLE_QUOTAS, BillingMode="PAY_PER_REQUEST",
                         KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
                                    {"AttributeName": "sk", "KeyType": "RANGE"}],
                         AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                               {"AttributeName": "sk", "AttributeType": "S"}])
        ddb.create_table(TableName=handler.DYNAMO_TABLE_REGION_CONFIG, BillingMode="PAY_PER_REQUEST",
                         KeySchema=[{"AttributeName": "account_id", "KeyType": "HASH"},
                                    {"AttributeName": "region", "KeyType": "RANGE"}],
                         AttributeDefinitions=[{"AttributeName": "account_id", "AttributeType": "S"},
                                               {"AttributeName": "region", "AttributeType": "S"}])
        # The orchestrator creates the region row before any job is dispatched.
        boto3.resource("dynamodb", region_name="us-east-1").Table(
            handler.DYNAMO_TABLE_REGION_CONFIG).put_item(Item={"account_id": SYN1, "region": "us-east-1"})
        clients = []
        real_client = boto3.client
        monkeypatch.setattr(handler.boto3, "client",
                            lambda name, *a, **k: clients.append(name) or real_client(name, *a, **k))
        out = handler.handler({"Records": [{"body": json.dumps(
            {"account_id": SYN1, "region": "us-east-1", "job_id": "j1"})}]}, None)
        assert out["statusCode"] == 200, out
        rows = boto3.resource("dynamodb", region_name="us-east-1").Table(
            handler.DYNAMO_TABLE_QUOTAS).scan()["Items"]
        assert len(rows) == 50
        assert all(r["account_id"] == SYN1 for r in rows)
        assert any(r.get("value") is not None for r in rows)
        region_row = boto3.resource("dynamodb", region_name="us-east-1").Table(
            handler.DYNAMO_TABLE_REGION_CONFIG).get_item(Key={"account_id": SYN1, "region": "us-east-1"})["Item"]
        assert region_row["coverage_status"] == "complete"
    assert "sts" not in clients


# --- fake clients --------------------------------------------------------------------------

def test_paginators_return_all_pages(fake_on, monkeypatch):
    monkeypatch.setenv("QW_FAKE_SERVICES", "250")
    monkeypatch.setenv("QW_FAKE_QUOTAS_PER_SERVICE", "230")
    session = fake_aws.FakeSession(SYN1, "us-east-1")
    sq = session.client("service-quotas", region_name="us-east-1")
    pages = list(sq.get_paginator("list_services").paginate())
    assert len(pages) == 3 and sum(len(p["Services"]) for p in pages) == 250
    pages = list(sq.get_paginator("list_service_quotas").paginate(ServiceCode="fake007"))
    assert len(pages) == 3 and sum(len(p["Quotas"]) for p in pages) == 230
    cw = session.client("cloudwatch", region_name="us-east-1")
    metrics = [m for p in cw.get_paginator("list_metrics").paginate(Namespace="AWS/Usage")
               for m in p["Metrics"]]
    assert 50 <= len(metrics) <= 200


def test_data_is_deterministic_per_account_and_region(fake_on):
    a = fake_aws.FakeSession(SYN1).client("service-quotas", region_name="eu-west-1")
    b = fake_aws.FakeSession(SYN1).client("service-quotas", region_name="eu-west-1")
    c = fake_aws.FakeSession(SYN2).client("service-quotas", region_name="eu-west-1")
    q = lambda client: client.list_service_quotas(ServiceCode="fake001")["Quotas"]  # noqa: E731
    assert q(a) == q(b) and q(a) != q(c)


def test_usage_metric_values_match_quotas(fake_on):
    session = fake_aws.FakeSession(SYN1)
    cw = session.client("cloudwatch")
    metric = cw.list_metrics(Namespace="AWS/Usage")["Metrics"][0]
    resp = cw.get_metric_data(MetricDataQueries=[{"Id": "q0", "MetricStat": {
        "Metric": metric, "Period": 3600, "Stat": "Maximum"}}])
    (result,) = resp["MetricDataResults"]
    assert result["StatusCode"] == "Complete" and result["Values"]


def test_throttle_rate_within_tolerance(fake_on, monkeypatch):
    monkeypatch.setenv("QW_FAKE_THROTTLE_PCT", "2")
    monkeypatch.setenv("QW_FAKE_SERVICES", "1")
    monkeypatch.setenv("QW_FAKE_QUOTAS_PER_SERVICE", "1")
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import ClientError
    monkeypatch.setattr(fake_aws, "sleep", lambda s: None)

    def throttled_calls(**client_kwargs) -> int:
        sq = fake_aws.FakeSession(SYN1).client("service-quotas", **client_kwargs)
        throttled = 0
        for _ in range(10_000):
            try:
                sq.list_service_quotas(ServiceCode="fake000")
            except ClientError as exc:
                assert exc.response["Error"]["Code"] == "TooManyRequestsException"
                throttled += 1
        return throttled

    # One SDK attempt: 2 % of calls fail.
    assert 120 <= throttled_calls(config=BotoConfig(retries={"max_attempts": 1})) <= 280  # 2 % +/- 0.8
    # The default 3 attempts absorb almost every throttle (0.02 ** 3 per call).
    assert throttled_calls() <= 3


def test_sdk_retry_backs_off_before_the_next_attempt(fake_on, monkeypatch):
    monkeypatch.setenv("QW_FAKE_THROTTLE_PCT", "100")
    monkeypatch.setenv("QW_FAKE_SERVICES", "1")
    monkeypatch.setenv("QW_FAKE_QUOTAS_PER_SERVICE", "1")
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import ClientError
    sleeps = []
    monkeypatch.setattr(fake_aws, "sleep", sleeps.append)
    sq = fake_aws.FakeSession(SYN1).client("service-quotas", config=BotoConfig(retries={"max_attempts": 4}))
    with pytest.raises(ClientError):
        sq.list_service_quotas(ServiceCode="fake000")
    assert len(sleeps) == 3 and all(0 <= s <= 2 ** i for i, s in enumerate(sleeps))


def test_auto_management_state_persists_across_sessions(fake_on):
    a = fake_aws.FakeSession(SYN1).client("service-quotas", region_name="eu-north-1")
    assert a.get_auto_management_configuration()["OptInStatus"] == "NOT_OPTED_IN"
    a.start_auto_management(OptInLevel="ACCOUNT", OptInType="NotifyOnly")
    b = fake_aws.FakeSession(SYN1).client("service-quotas", region_name="eu-north-1")
    assert b.get_auto_management_configuration() == {
        "OptInStatus": "ENABLED", "OptInType": "NotifyOnly", "ExclusionList": {}}
    other = fake_aws.FakeSession(SYN2).client("service-quotas", region_name="eu-north-1")
    assert other.get_auto_management_configuration()["OptInStatus"] == "NOT_OPTED_IN"
    b.stop_auto_management()
    assert a.get_auto_management_configuration()["OptInStatus"] == "NOT_OPTED_IN"


def test_deny_rates_within_tolerance(fake_on, monkeypatch):
    monkeypatch.setenv("QW_FAKE_DENY_SERVICE_PCT", "1")
    monkeypatch.setenv("QW_FAKE_DENY_REGION_PCT", "0")
    monkeypatch.setenv("QW_FAKE_SERVICES", "20")
    monkeypatch.setenv("QW_FAKE_QUOTAS_PER_SERVICE", "1")
    from botocore.exceptions import ClientError
    pairs_with_denial = 0
    for n in range(2000):
        sq = fake_aws.FakeSession(f"9000000{n:05d}").client("service-quotas", region_name="eu-west-1")
        denied = 0
        for s in range(20):
            try:
                sq.list_service_quotas(ServiceCode=f"fake{s:03d}")
            except ClientError as exc:
                assert exc.response["Error"]["Code"] == "AccessDeniedException"
                denied += 1
        assert denied <= 1  # at most one denied service per (account, region)
        pairs_with_denial += denied
    assert 8 <= pairs_with_denial <= 36  # 1 % of 2,000 pairs, +/- 0.7 %
    monkeypatch.setenv("QW_FAKE_DENY_SERVICE_PCT", "0")
    monkeypatch.setenv("QW_FAKE_DENY_REGION_PCT", "0.5")
    denied_regions = 0
    for n in range(10_000):
        try:
            fake_aws.FakeSession(f"9000000{n % 100000:05d}").client(
                "service-quotas", region_name=f"r{n // 100000}-{n}").list_services()
        except ClientError:
            denied_regions += 1
    assert 20 <= denied_regions <= 90  # 0.5 % +/- 0.35


def test_latency_knob_is_honoured(fake_on, monkeypatch):
    monkeypatch.setenv("QW_FAKE_LATENCY_MS", "100")
    sleeps = []
    monkeypatch.setattr(fake_aws, "sleep", sleeps.append)
    ec2 = fake_aws.FakeSession(SYN1).client("ec2")
    for _ in range(200):
        ec2.describe_regions()
    assert len(sleeps) == 200
    assert all(0.05 <= s <= 0.15 for s in sleeps)
    assert 0.09 <= sum(sleeps) / len(sleeps) <= 0.11


def test_unknown_client_is_an_error(fake_on):
    with pytest.raises(RuntimeError, match="no sts client"):
        fake_aws.FakeSession(SYN1).client("sts")
