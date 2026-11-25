"""Bedrock per-model usage against its per-minute quotas.

Bedrock's tokens/requests-per-minute quotas have no Service Quotas usage
metric, so the generic collector stores them without usage. This module reads
the AWS/Bedrock CloudWatch metrics at 1-minute resolution for every model with
traffic and matches each model to its quotas.

Rules (based on field practice for Bedrock quota tracking):
* Models are discovered with ListMetrics (Invocations by ModelId), capped at
  MAX_MODELS. ModelId values are used verbatim in GetMetricData.
* Tokens per minute = max(InputTokenCount + OutputTokenCount,
  EstimatedTPMQuotaUsage) per minute. The estimate covers models whose
  output tokens count more than once against the quota.
* A quota "... for <model>" matches a model when the normalized names are
  equal, and the endpoint type agrees: "Global cross-region" quotas match
  ``global.`` IDs, "Cross-region" quotas match geo-prefixed IDs (``us.``,
  ``eu.``...), "On-demand" quotas match unprefixed IDs.
* Models with traffic but no matched quota are reported, not dropped.

Only reads CloudWatch; the customer role already allows it.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

MAX_MODELS = 20
GEO_PREFIXES = frozenset({"us", "eu", "apac", "jp", "au", "ca", "us-gov", "uk", "sa"})
PROVIDERS = (
    "anthropic", "amazon", "meta", "mistral ai", "ai21 labs", "cohere", "openai",
    "deepseek", "moonshot ai", "writer ai", "writer", "nvidia", "twelve labs", "stability ai",
)
_QUOTA_RE = re.compile(
    r"^(on-demand|cross-region|global cross-region) model inference (tokens|requests) per minute for (.+)$",
    re.IGNORECASE,
)
_ENDPOINT = {"on-demand": "on_demand", "cross-region": "cross_region", "global cross-region": "global"}


def _alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def endpoint_type(model_id: str) -> str:
    first = model_id.split(".", 1)[0]
    if first == "global":
        return "global"
    if first in GEO_PREFIXES:
        return "cross_region"
    return "on_demand"


def model_keys(model_id: str) -> set[str]:
    """Comparable names for a CloudWatch ModelId, e.g.
    ``us.anthropic.claude-3-7-sonnet-20250219-v1:0`` -> {"claude37sonnet", "anthropicclaude37sonnet"}."""
    parts = model_id.split(".")
    if parts and (parts[0] == "global" or parts[0] in GEO_PREFIXES):
        parts = parts[1:]
    if len(parts) < 2:
        return set()
    provider, core = parts[0], ".".join(parts[1:])
    core = re.sub(r":\d+$", "", core)          # ":0"
    core = re.sub(r"-\d{8}(?=-|$)", "", core)  # date stamp
    core = re.sub(r"-v[01]$", "", core)        # v0/v1 is the unnamed default
    return {k for k in (_alnum(core), _alnum(provider + core)) if k}


def parse_quota(name: str) -> tuple[str, str, set[str]] | None:
    """(kind tpm|rpm, endpoint, keys) for a per-minute inference quota, else None."""
    m = _QUOTA_RE.match(name.strip())
    if not m:
        return None
    endpoint = _ENDPOINT[m.group(1).lower()]
    kind = "tpm" if m.group(2).lower() == "tokens" else "rpm"
    model = re.sub(r"\s+v1$", "", m.group(3).strip(), flags=re.IGNORECASE)
    keys = {_alnum(model)}
    lowered = model.lower()
    for provider in PROVIDERS:
        if lowered.startswith(provider + " "):
            keys.add(_alnum(model[len(provider):]))
            break
    return kind, endpoint, {k for k in keys if k}


def match_quotas(model_ids: list[str], quotas: list[dict]) -> tuple[dict[str, dict[str, dict]], list[str]]:
    """{model_id: {"tpm": quota, "rpm": quota}} and the models with no matched quota."""
    parsed = []
    for q in quotas:
        p = parse_quota(q.get("QuotaName", ""))
        if p:
            parsed.append((p, q))
    matched: dict[str, dict[str, dict]] = {}
    unmatched: list[str] = []
    for model_id in model_ids:
        keys, endpoint = model_keys(model_id), endpoint_type(model_id)
        found: dict[str, dict] = {}
        for (kind, q_endpoint, q_keys), q in parsed:
            if q_endpoint == endpoint and keys & q_keys and kind not in found:
                found[kind] = q
        if found:
            matched[model_id] = found
        else:
            unmatched.append(model_id)
    return matched, unmatched


def discover_models(cw_client: Any) -> list[str]:
    ids: set[str] = set()
    paginator = cw_client.get_paginator("list_metrics")
    # Without RecentlyActive, ListMetrics returns metrics with data in the
    # last two weeks, which covers the 7-day window.
    for page in paginator.paginate(Namespace="AWS/Bedrock", MetricName="Invocations"):
        for metric in page.get("Metrics", []):
            for dim in metric.get("Dimensions", []):
                value = dim.get("Value", "")
                if dim.get("Name") == "ModelId" and value and not value.startswith("arn:"):
                    ids.add(value)
    return sorted(ids)[:MAX_MODELS]


def _metric(name: str, model_id: str, period: int, stat: str = "Sum") -> dict:
    return {"Metric": {"Namespace": "AWS/Bedrock", "MetricName": name,
                       "Dimensions": [{"Name": "ModelId", "Value": model_id}]},
            "Period": period, "Stat": stat}


def fetch_model_series(cw_client: Any, model_ids: list[str], hours: int, now) -> dict[str, dict]:
    """Per model: per-minute tokens ("tpm") and requests ("rpm"), and total throttles."""
    from datetime import timedelta
    window = max(60, int(hours) * 3600)
    queries = []
    for n, model_id in enumerate(model_ids):
        queries += [
            {"Id": f"i{n}", "MetricStat": _metric("InputTokenCount", model_id, 60), "ReturnData": False},
            {"Id": f"o{n}", "MetricStat": _metric("OutputTokenCount", model_id, 60), "ReturnData": False},
            {"Id": f"t{n}", "Expression": f"FILL(i{n},0)+FILL(o{n},0)", "ReturnData": True},
            {"Id": f"e{n}", "MetricStat": _metric("EstimatedTPMQuotaUsage", model_id, 60), "ReturnData": True},
            {"Id": f"r{n}", "MetricStat": _metric("Invocations", model_id, 60), "ReturnData": True},
            {"Id": f"x{n}", "MetricStat": _metric("InvocationThrottles", model_id, window), "ReturnData": True},
        ]
    values: dict[str, list[float]] = {}
    for start in range(0, len(queries), 498):  # 500 queries per call
        request = {"MetricDataQueries": queries[start:start + 498],
                   "StartTime": now - timedelta(seconds=window), "EndTime": now}
        for _ in range(200):  # bounded paging (100,800 datapoints per page)
            resp = cw_client.get_metric_data(**request)
            for result in resp.get("MetricDataResults", []):
                values.setdefault(result["Id"], []).extend(float(v) for v in result.get("Values", []))
            token = resp.get("NextToken")
            if not token:
                break
            request["NextToken"] = token
    series = {}
    for n, model_id in enumerate(model_ids):
        tokens, estimate = values.get(f"t{n}", []), values.get(f"e{n}", [])
        series[model_id] = {
            # Per-minute series are compared point by point only through
            # their peaks and minute counts, so ordering does not matter.
            "tpm": tokens if (max(tokens, default=0) >= max(estimate, default=0)) else estimate,
            "rpm": values.get(f"r{n}", []),
            "throttles": int(sum(values.get(f"x{n}", []))),
        }
    return series


def bedrock_usage(cw_client: Any, quotas: list[dict], hours: int, now) -> tuple[dict[str, dict], list[str]]:
    """{quota_code: {peak, minutes_at_limit, throttles, model_id}} and unmatched model IDs."""
    model_ids = discover_models(cw_client)
    if not model_ids:
        return {}, []
    matched, unmatched = match_quotas(model_ids, quotas)
    series = fetch_model_series(cw_client, model_ids, hours, now)
    out: dict[str, dict] = {}
    for model_id, by_kind in matched.items():
        data = series.get(model_id, {})
        for kind, quota in by_kind.items():
            points = data.get(kind, [])
            limit = float(quota.get("Value", 0) or 0)
            code = quota.get("QuotaCode", "")
            entry = {
                "peak": Decimal(str(round(max(points, default=0.0), 2))),
                "minutes_at_limit": sum(1 for v in points if limit > 0 and v >= limit),
                "throttles": data.get("throttles", 0),
                "model_id": model_id,
            }
            previous = out.get(code)
            if previous is None or entry["peak"] > previous["peak"]:
                out[code] = entry  # two IDs of one model share a quota: keep the busier
    return out, unmatched
