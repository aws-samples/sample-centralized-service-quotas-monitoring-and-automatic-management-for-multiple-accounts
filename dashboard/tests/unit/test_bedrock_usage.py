"""Bedrock per-model tokens/requests per minute, and SageMaker endpoints."""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from tests.unit.test_lambda_collector import handler  # noqa: F401  (fixture)
from tests.unit.test_web_tier_isolation import REPO

NOW = datetime(2026, 9, 2, tzinfo=timezone.utc)


@pytest.fixture
def bu(handler):
    return sys.modules["bedrock_usage"]


def _q(name, code, value):
    return {"QuotaName": name, "QuotaCode": code, "Value": value, "ServiceName": "Amazon Bedrock"}


QUOTAS = [
    _q("On-demand model inference tokens per minute for Anthropic Claude 3.7 Sonnet", "L-OD-T", 1000),
    _q("On-demand model inference requests per minute for Anthropic Claude 3.7 Sonnet", "L-OD-R", 50),
    _q("Cross-region model inference tokens per minute for Anthropic Claude 3.7 Sonnet", "L-CR-T", 2000),
    _q("Global cross-region model inference tokens per minute for Anthropic Claude 3.7 Sonnet", "L-GL-T", 4000),
    _q("On-demand model inference tokens per minute for Anthropic Claude 3.5 Sonnet", "L-35V1", 1000),
    _q("On-demand model inference tokens per minute for Anthropic Claude 3.5 Sonnet V2", "L-35V2", 1000),
    _q("Cross-region model inference tokens per minute for Anthropic Claude Sonnet 4.5 V1", "L-S45", 1000),
    _q("On-demand model inference tokens per minute for Meta Llama 3.1 70B Instruct", "L-LL", 1000),
    _q("On-demand model inference tokens per minute for Amazon Nova Pro", "L-NOVA", 1000),
    _q("On-Demand, latency-optimized model inference tokens per minute for Amazon Nova Pro V1", "L-LAT", 1),
    _q("Batch inference job size (in GB) for Nova Pro V1", "L-BATCH", 1),
    _q("On-demand model inference tokens per minute for Mistral 7B Instruct", "L-M7", 1000),
]


@pytest.mark.parametrize("model_id,expected", [
    ("anthropic.claude-3-7-sonnet-20250219-v1:0", {"tpm": "L-OD-T", "rpm": "L-OD-R"}),
    ("us.anthropic.claude-3-7-sonnet-20250219-v1:0", {"tpm": "L-CR-T"}),
    ("global.anthropic.claude-3-7-sonnet-20250219-v1:0", {"tpm": "L-GL-T"}),
    ("anthropic.claude-3-5-sonnet-20240620-v1:0", {"tpm": "L-35V1"}),
    ("anthropic.claude-3-5-sonnet-20241022-v2:0", {"tpm": "L-35V2"}),
    ("eu.anthropic.claude-sonnet-4-5-20250929-v1:0", {"tpm": "L-S45"}),
    ("meta.llama3-1-70b-instruct-v1:0", {"tpm": "L-LL"}),
    ("amazon.nova-pro-v1:0", {"tpm": "L-NOVA"}),
    ("mistral.mistral-7b-instruct-v0:2", {"tpm": "L-M7"}),
])
def test_matching_follows_sop_rules(bu, model_id, expected):
    matched, unmatched = bu.match_quotas([model_id], QUOTAS)
    assert unmatched == []
    assert {k: q["QuotaCode"] for k, q in matched[model_id].items()} == expected


def test_unmatched_models_are_reported(bu):
    matched, unmatched = bu.match_quotas(["mistral.mistral-large-2402-v1:0", "amazon.nova-pro-v1:0"], QUOTAS)
    assert unmatched == ["mistral.mistral-large-2402-v1:0"]
    assert "amazon.nova-pro-v1:0" in matched


def test_only_per_minute_inference_quotas_parse(bu):
    assert bu.parse_quota("Batch inference job size (in GB) for Nova Pro V1") is None
    assert bu.parse_quota(QUOTAS[9]["QuotaName"]) is None  # latency-optimized
    assert bu.parse_quota(QUOTAS[0]["QuotaName"])[:2] == ("tpm", "on_demand")


def _cw(models, results, pages=1):
    cw = MagicMock()
    cw.get_paginator.return_value.paginate.return_value = [{"Metrics": [
        {"Dimensions": [{"Name": "ModelId", "Value": m}]} for m in models
    ] + [{"Dimensions": [{"Name": "ModelId", "Value": "arn:aws:bedrock:us-east-1:111122223333:provisioned-model/x"}]}]}]
    calls = {"n": 0}

    def gmd(**kw):
        calls["n"] += 1
        ids = [q["Id"] for q in kw["MetricDataQueries"] if q.get("ReturnData", True)]
        out = {"MetricDataResults": [{"Id": i, "Values": results.get(i, [])} for i in ids]}
        if calls["n"] < pages:
            out["NextToken"] = "more"
        return out
    cw.get_metric_data.side_effect = gmd
    return cw


def test_usage_takes_peak_minutes_and_throttles(bu):
    model = "anthropic.claude-3-7-sonnet-20250219-v1:0"
    cw = _cw([model], {"t0": [100, 1200, 900], "e0": [50], "r0": [10, 60, 55], "x0": [3]})
    usage, unmatched = bu.bedrock_usage(cw, QUOTAS, 168, NOW)
    assert unmatched == []
    assert usage["L-OD-T"] == {"peak": Decimal("1200.0"), "minutes_at_limit": 1, "throttles": 3, "model_id": model}
    assert usage["L-OD-R"]["peak"] == Decimal("60.0") and usage["L-OD-R"]["minutes_at_limit"] == 2
    queries = cw.get_metric_data.call_args.kwargs["MetricDataQueries"]
    assert all(q["MetricStat"]["Metric"]["Dimensions"][0]["Value"] == model for q in queries if "MetricStat" in q)
    assert {q["MetricStat"]["Period"] for q in queries if q["Id"].startswith(("i", "o", "e", "r"))} == {60}


def test_estimated_tpm_wins_when_higher(bu):
    model = "anthropic.claude-3-7-sonnet-20250219-v1:0"
    cw = _cw([model], {"t0": [100], "e0": [700]})
    usage, _ = bu.bedrock_usage(cw, QUOTAS, 168, NOW)
    assert usage["L-OD-T"]["peak"] == Decimal("700.0")


def test_pages_are_merged(bu):
    model = "amazon.nova-pro-v1:0"
    cw = _cw([model], {"t0": [10]}, pages=3)
    bu.bedrock_usage(cw, QUOTAS, 168, NOW)
    assert cw.get_metric_data.call_count == 3
    assert cw.get_metric_data.call_args.kwargs["NextToken"] == "more"


def test_no_traffic_means_no_metric_calls(bu):
    cw = MagicMock()
    cw.get_paginator.return_value.paginate.return_value = [{"Metrics": []}]
    assert bu.bedrock_usage(cw, QUOTAS, 168, NOW) == ({}, [])
    cw.get_metric_data.assert_not_called()


# --- Lambda integration ----------------------------------------------------------------

def _collect(handler, cw, previous=None):
    sq = MagicMock()
    sq.get_paginator.side_effect = lambda name: MagicMock(paginate=MagicMock(return_value=(
        [{"Services": [{"ServiceCode": "bedrock"}]}] if name == "list_services" else [{"Quotas": QUOTAS[:2]}])))
    session = MagicMock()
    session.client.side_effect = lambda svc, **kw: sq if svc == "service-quotas" else cw
    resource = MagicMock()
    resource.batch_get_item.return_value = {
        "Responses": {handler.DYNAMO_TABLE_QUOTAS: [previous] if previous else []}, "UnprocessedKeys": {}}
    table = resource.Table.return_value
    writer = table.batch_writer.return_value.__enter__.return_value
    with patch.object(handler.boto3, "resource", return_value=resource), \
            patch.object(handler.boto3, "client", return_value=MagicMock()), \
            patch.object(handler, "_emit_metric"):
        handler.collect_account_quotas(session, "111111111111", ["us-east-1"],
                                       region_row={"coverage_updated_at": "t"})
    outbox = [c.kwargs["Item"] for c in table.put_item.call_args_list
              if c.kwargs["Item"].get("pk") == "channel#sns"]
    items = {c.kwargs["Item"]["quota_key"].split("#")[1]: c.kwargs["Item"] for c in writer.put_item.call_args_list}
    cov = [c for c in table.update_item.call_args_list if "region" in c.kwargs["Key"]][0]
    cov = {k[1:]: v for k, v in cov.kwargs["ExpressionAttributeValues"].items()}
    return items, cov, outbox


def test_lambda_stores_bedrock_usage_and_throttles_are_critical(handler):
    model = "anthropic.claude-3-7-sonnet-20250219-v1:0"
    cw = _cw([model, "mistral.mistral-large-2402-v1:0"], {"t0": [400], "r0": [10], "x0": [2]})
    items, cov, outbox = _collect(handler, cw)
    tpm = items["L-OD-T"]
    assert tpm["usage_source"] == "bedrock" and tpm["value"] == Decimal("400.0")
    assert tpm["model_id"] == model and tpm["throttles"] == 2
    assert tpm["level"] == "critical"  # 40% but throttled
    assert [o["kind"] for o in outbox] == ["quota_alert"]
    assert cov["coverage_bedrock_models"] == 2
    assert cov["coverage_bedrock_unmatched_models"] == ["mistral.mistral-large-2402-v1:0"]
    assert cov["coverage_bedrock_error"] == ""


def test_lambda_bedrock_failure_never_fails_the_job(handler):
    cw = MagicMock()
    cw.get_paginator.return_value.paginate.side_effect = RuntimeError("cw down")
    items, cov, _ = _collect(handler, cw)
    assert items["L-OD-T"]["level"] == "unknown"
    assert "cw down" in cov["coverage_bedrock_error"]
    assert cov["coverage_errors"] == 0


def test_lambda_bedrock_can_be_disabled(handler):
    cw = _cw(["amazon.nova-pro-v1:0"], {})
    with patch.object(handler, "BEDROCK_CHECK_ENABLED", False):
        _collect(handler, cw)
    cw.get_metric_data.assert_not_called()


def test_bedrock_module_is_packaged_and_configurable():
    deploy = (REPO / "deploy" / "scripts" / "deploy.sh").read_text()
    assert "quota_insights.py bedrock_usage.py" in deploy and "BedrockCheckEnabled=" in deploy
    # Every collector module is in the zip (test_integration_consistency.py).
    tpl = (REPO / "deploy" / "cloudformation" / "templates" / "05-lambda-quota-collector.yaml").read_text()
    assert "BEDROCK_CHECK_ENABLED: !Ref BedrockCheckEnabled" in tpl


# --- SageMaker: generic path -----------------------------------------------------------

def test_sagemaker_endpoint_quotas_use_their_usage_metric(handler):
    metric = {"MetricNamespace": "AWS/Usage", "MetricName": "ResourceCount",
              "MetricDimensions": {"Class": "None", "Resource": "endpoint/ml.g5.xlarge",
                                   "Service": "SageMaker", "Type": "Resource"}}
    spec = handler.usage_query_spec("sagemaker", metric)
    assert spec["namespace"] == "AWS/Usage" and spec["stat"] == "Maximum"
    assert {"Name": "Resource", "Value": "endpoint/ml.g5.xlarge"} in spec["dimensions"]


# --- API -------------------------------------------------------------------------------

def test_api_marks_throttled_quota_critical():
    from app.api.quotawarden import _insight_row
    from app import quota_insights as qi
    row = _insight_row("123456789012", {
        "quota_key": "bedrock#L-OD-T#us-east-1", "service_code": "bedrock", "region": "us-east-1",
        "value": Decimal("400"), "limit": Decimal("1000"), "throttles": Decimal("2"),
        "minutes_at_limit": Decimal("0"), "usage_source": "bedrock", "model_id": "m"}, qi.DEFAULT_THRESHOLDS)
    assert row["level"] == "critical" and row["throttles"] == 2
    assert row["recommendation"]["action"] == "request_increase"
