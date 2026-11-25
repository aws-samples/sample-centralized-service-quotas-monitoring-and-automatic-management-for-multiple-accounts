"""Lambda worker handler for SQS-triggered quota collection.

Processes a single customer account+region quota-utilization collection.
Triggered by SQS messages containing an account_id and region.

Region-level fan-out: Each Lambda invocation handles exactly one
(account, region) pair. The region must be present in the message and in
REGION_ALLOWLIST; region-less messages are rejected.

Credential chain:
  1. The account must be active in the account registry (TABLE_ACCOUNTS).
  2. Its ExternalId is decrypted with KMS (encryption context qw_stack +
     account_id), then sts:AssumeRole into its customer role with it.
  3. Customer session → Service Quotas + CloudWatch APIs

Environment variables:
  TABLE_ACCOUNTS               — account registry table (defaults to Accounts)
  QW_STACK_NAME                — stack name (KMS key alias and encryption context)
  DYNAMO_TABLE_QUOTAS          — defaults to ServiceQuotas (pk "<account>#<region>",
                                 sk "<svc>#<code>", sparse UsageIndex, 30-day TTL)
  DYNAMO_TABLE_REGION_CONFIG   — defaults to QuotaWardenRegionConfig
  AWS_REGION                   — defaults to us-east-1
  CW_WORKERS                   — parallel GetMetricStatistics calls in the fallback path
  USAGE_LOOKBACK_HOURS         — usage window; the stored value is the peak over it (default 168 = 7 days)
  QUOTA_WARNING_PCT / QUOTA_CRITICAL_PCT / QUOTA_WATCH_PCT — level thresholds (80 / 95 / warning-10)
  QUOTA_ALERTS_ENABLED         — queue an Outbox alert when a quota rises to Warning/Critical (default true)
  ALERTS_TOPIC_ARN             — unused by the collector (the scheduler's digest sends the Outbox)
  TABLE_SUMMARIES / TABLE_OUTBOX / TABLE_ACCOUNT_CONFIG / TABLE_ASSESSMENTS — scale tables
  QUEUE_URL                    — collection queue (follow-up jobs)
  SERVICE_API_ATTEMPTS         — bounded per-service ListServiceQuotas retry (default 5, max 5)
  REGION_ALLOWLIST             — comma-separated allowed regions (fail-closed)
"""

from __future__ import annotations

import base64
import dataclasses
import json
import logging
import math
import os
import random
import time
import traceback
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)

# direct_role_mapping.py is bundled alongside handler.py in the Lambda zip
# (see deploy/scripts/deploy.sh), so it is importable as a top-level module.
from direct_role_mapping import (
    DirectRoleMappingError,
    validate_entry,
)
from bedrock_usage import bedrock_usage
from quota_insights import (
    ALERT_LEVELS,
    ASSESSMENT_SCENARIOS,
    LEVEL_RANK,
    classify_quota,
    level_for,
    thresholds_from,
    to_decimal,
    trend,
    update_history,
    utilization_pct,
)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Fails closed (empty => nothing is processed).
REGION_ALLOWLIST = frozenset(
    value.strip()
    for value in os.getenv("REGION_ALLOWLIST", "").split(",")
    if value.strip()
)
# Account registry: only active accounts are collected, by assuming their
# customer role with a mandatory ExternalId (KMS-encrypted in the item).
TABLE_ACCOUNTS = os.getenv("TABLE_ACCOUNTS", "") or "Accounts"
QW_STACK_NAME = os.getenv("QW_STACK_NAME", "")
# A paused or removed account stops being assumed within 30 s: hits are
# cached no longer than misses. (A job runs for minutes, so a longer cache
# saved almost no reads.)
_REGISTRY_TTL_SECONDS = 30
# An account that is not active in the cached view is re-read at most every
# 30 s, so a newly added account is collected on the next Collect Now.
_REGISTRY_MISS_REFRESH_SECONDS = 30
_registry_cache: dict[str, tuple[dict | None, float]] = {}


def _read_registry_item(account_id: str) -> dict | None:
    """GetItem on the account registry (base table; holds the ciphertext)."""
    table = boto3.resource("dynamodb", region_name=AWS_REGION).Table(TABLE_ACCOUNTS)
    return table.get_item(Key={"account_id": account_id}, ConsistentRead=True).get("Item")


def _usable(account_id: str, item: dict | None) -> bool:
    """Active, has a ciphertext, and its role ARN passes validation."""
    if not item or item.get("status") != "active" or not item.get("external_id_ct"):
        return False
    try:
        # The ExternalId is checked after decryption; a placeholder
        # validates the account, role ARN and name prefix here.
        validate_entry(account_id, item.get("role_arn"), "-", DIRECT_ROLE_NAME_PREFIX)
    except DirectRoleMappingError:
        return False
    return True


def _registry_item(account_id: str) -> dict | None:
    """Cached registry item for an active, valid account, else None.

    Hits and misses are re-read at most every 30 s.
    """
    now = time.monotonic()
    cached = _registry_cache.get(account_id)
    if cached is not None:
        item, loaded_at = cached
        age = now - loaded_at
        if item is not None and age < _REGISTRY_TTL_SECONDS:
            return item
        if item is None and age < _REGISTRY_MISS_REFRESH_SECONDS:
            return None
    raw = _read_registry_item(account_id)
    item = raw if _usable(account_id, raw) else None
    _registry_cache[account_id] = (item, now)
    return item


def _is_direct(account_id: str) -> bool:
    """True when *account_id* is active and valid in the account registry."""
    return _registry_item(account_id) is not None


def _decrypt_external_id(account_id: str, ciphertext: Any, label: str) -> str:
    """Decrypt one ExternalId; any failure refuses the account (no value logged)."""
    try:
        resp = boto3.client("kms", region_name=AWS_REGION).decrypt(
            CiphertextBlob=base64.b64decode(str(ciphertext), validate=True),
            EncryptionContext={"qw_stack": QW_STACK_NAME, "account_id": account_id},
            KeyId=f"alias/{QW_STACK_NAME}-externalid",
        )
        return resp["Plaintext"].decode("utf-8").strip()
    except Exception as exc:  # noqa: BLE001 - fail closed
        raise DirectRoleMappingError(
            f"Could not decrypt the {label} for account {account_id} "
            f"({type(exc).__name__})"
        ) from None


def _registry_entry(account_id: str):
    """Validated, decrypted DirectRoleEntry for an active account."""
    item = _registry_item(account_id)
    if item is None:
        raise DirectRoleMappingError(
            f"Account {account_id} is not registered in the account registry"
        )
    entry = validate_entry(
        account_id,
        item.get("role_arn"),
        _decrypt_external_id(account_id, item["external_id_ct"], "ExternalId"),
        DIRECT_ROLE_NAME_PREFIX,
    )
    if item.get("external_id_prev_ct"):
        previous = _decrypt_external_id(
            account_id, item["external_id_prev_ct"], "previous ExternalId"
        )
        entry = dataclasses.replace(entry, external_id_prev=previous)
    return entry


# Empty (e.g. a blank CloudFormation parameter) means the default: STS
# rejects an empty RoleSessionName.
DIRECT_ROLE_NAME_PREFIX = os.getenv("DIRECT_ROLE_NAME_PREFIX", "").strip() or "QuotaWarden-Direct-"
DIRECT_ROLE_SESSION_NAME = os.getenv("DIRECT_ROLE_SESSION_NAME", "").strip() or "quotawarden-direct"
DYNAMO_TABLE_QUOTAS = os.getenv("DYNAMO_TABLE_QUOTAS", "ServiceQuotas")
DYNAMO_TABLE_REGION_CONFIG = os.getenv("DYNAMO_TABLE_REGION_CONFIG", "QuotaWardenRegionConfig")
AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
# Scale tables (00-database.yaml); full names come from the template env.
TABLE_SUMMARIES = os.getenv("TABLE_SUMMARIES", "") or "Summaries"
TABLE_OUTBOX = os.getenv("TABLE_OUTBOX", "") or "Outbox"
TABLE_ACCOUNT_CONFIG = os.getenv("TABLE_ACCOUNT_CONFIG", "") or "QuotaWardenAccountConfig"
TABLE_ASSESSMENTS = os.getenv("TABLE_ASSESSMENTS", "") or "QuotaWardenAssessments"
USAGE_INDEX_NAME = os.getenv("USAGE_INDEX_NAME", "") or "UsageIndex"
# The collection queue (follow-up messages for transiently failed services).
QUEUE_URL = os.getenv("QUEUE_URL", "")
# Failed services kept per region for the Scan Coverage drill-down.
FAILED_SERVICES_KEPT = 20
# Parallel GetMetricStatistics calls when GetMetricData isn't allowed.
CW_WORKERS = max(1, min(int(os.getenv("CW_WORKERS", "5")), 10))
# Usage is the PEAK over this window, not the latest datapoint, so
# weekly or short spikes are not missed. 168 h = 7 days.
try:
    USAGE_LOOKBACK_HOURS = max(1, min(int(os.getenv("USAGE_LOOKBACK_HOURS", "168")), 24 * 14))
except ValueError:
    USAGE_LOOKBACK_HOURS = 168
# Levels, trends and alerts from QuotaWarden's own usage data.
THRESHOLDS = thresholds_from(os.environ)
QUOTA_ALERTS_ENABLED = os.getenv("QUOTA_ALERTS_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
ALERTS_TOPIC_ARN = os.getenv("ALERTS_TOPIC_ARN", "")
# Per-model Bedrock tokens/requests per minute (CloudWatch, 1-minute data).
BEDROCK_CHECK_ENABLED = os.getenv("BEDROCK_CHECK_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")

# Quotas behind most outages. A region is flagged when one of these is
# missing from the collected quotas although its service was discovered there
# (paging or permission problems would otherwise hide it silently).
KEY_QUOTAS = {
    ("ec2", "L-1216C47A"): "EC2 Running On-Demand Standard instances (vCPUs)",
    ("lambda", "L-B99A9384"): "Lambda concurrent executions",
    ("vpc", "L-F678F1CE"): "VPCs per Region",
    ("dynamodb", "L-F98FE922"): "DynamoDB tables",
    ("rds", "L-7B6409FD"): "RDS DB instances",
    ("elasticloadbalancing", "L-53DA6B97"): "Application Load Balancers per Region",
}
# Quotas whose usage is read as an exact count from the service API
# instead of CloudWatch (no usage metric, or the metric lags). Needs the
# customer role update (ec2:DescribeVpcs, iam:GetAccountSummary); until then
# AccessDenied falls back to CloudWatch and the region shows "needs role update".
DIRECT_COUNTS = {
    ("vpc", "L-F678F1CE"): ("ec2", "Vpcs"),       # VPCs per Region
    ("iam", "L-FE177D64"): ("iam", "Roles"),      # Roles per account
    ("iam", "L-E95E4862"): ("iam", "Policies"),   # Customer managed policies per account
}
ACCESS_DENIED_CODES = frozenset({
    "AccessDenied", "AccessDeniedException", "UnauthorizedOperation", "UnauthorizedException",
})


class DirectCounter:
    """Exact resource counts for DIRECT_COUNTS, one API call per source per region.

    Never raises: a failure returns None so the collector falls back to the
    CloudWatch value. ``needs_role_update`` lists the permissions the customer
    role is missing.
    """

    def __init__(self, session: Any):
        self._session = session
        self._cache: dict[tuple[str, str], dict | None] = {}
        self.needs_role_update: set[str] = set()
        self.errors: list[str] = []

    def _load(self, source: str, region: str) -> dict | None:
        if source == "ec2":
            client = self._session.client("ec2", region_name=region)
            total = 0
            for page in client.get_paginator("describe_vpcs").paginate():
                total += len(page.get("Vpcs", []))
            return {"Vpcs": total}
        if source == "iam":
            # IAM is global; Service Quotas lists it in us-east-1 only.
            client = self._session.client("iam", region_name="us-east-1")
            return client.get_account_summary().get("SummaryMap", {})
        return None

    def count(self, service_code: str, quota_code: str, region: str) -> Decimal | None:
        entry = DIRECT_COUNTS.get((service_code, quota_code))
        if not entry:
            return None
        source, field = entry
        key = (source, "global" if source == "iam" else region)
        if key not in self._cache:
            try:
                self._cache[key] = self._load(source, region)
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code in ACCESS_DENIED_CODES:
                    self.needs_role_update.add(
                        "ec2:DescribeVpcs" if source == "ec2" else "iam:GetAccountSummary"
                    )
                else:
                    self.errors.append(f"{source} count failed in {region}: {code}")
                self._cache[key] = None
            except Exception as exc:  # noqa: BLE001 - extra data, never fails the job
                self.errors.append(f"{source} count failed in {region}: {type(exc).__name__}")
                self._cache[key] = None
        data = self._cache[key]
        if not data or field not in data:
            return None
        try:
            return Decimal(str(int(data[field])))
        except (TypeError, ValueError):
            return None


# Error classes. Permanent errors are recorded in coverage and the job is
# acknowledged; transient ones get one follow-up message for the failed
# services only; anything else raises (SQS retry).
PERMANENT_ERROR_CODES = frozenset({
    "UnauthorizedOperation", "UnauthorizedException", "OptInRequired",
    "NoSuchResourceException", "ValidationException",
    "UnrecognizedClientException", "AuthFailure",
})
TRANSIENT_ERROR_CODES = frozenset({
    "ThrottlingException", "TooManyRequestsException", "Throttling", "RequestLimitExceeded",
    "InternalFailure", "InternalServerError", "ServiceUnavailable", "ServiceException",
})
_TRANSIENT_EXCEPTIONS = (EndpointConnectionError, ReadTimeoutError, ConnectTimeoutError)
# Follow-ups per job (the first follow-up is attempt 1).
FOLLOWUP_MAX_ATTEMPTS = 3


def classify_error(exc: BaseException) -> str:
    """'permanent', 'transient' or 'unknown' for an AWS call failure."""
    if isinstance(exc, _TRANSIENT_EXCEPTIONS):
        return "transient"
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "") or ""
        if code.startswith("AccessDenied") or code in PERMANENT_ERROR_CODES:
            return "permanent"
        if code in TRANSIENT_ERROR_CODES:
            return "transient"
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0
        if isinstance(status, int) and status >= 500:
            return "transient"
    return "unknown"


def _failure_label(exc: BaseException) -> str:
    """Short reason for coverage_failed_services ("AccessDenied", "throttled")."""
    code = _error_code(exc) if isinstance(exc, ClientError) else ""
    if code.startswith("AccessDenied"):
        return "AccessDenied"
    if code in ("ThrottlingException", "TooManyRequestsException", "Throttling", "RequestLimitExceeded"):
        return "throttled"
    return code or type(exc).__name__


# Bounded per-service retry for ListServiceQuotas throttling.
SERVICE_API_ATTEMPTS = min(max(int(os.getenv("SERVICE_API_ATTEMPTS", "5")), 1), 5)

KEY_SERVICES = None  # Dynamic — discovered via service-quotas:ListServices


def _discover_services(sq_client) -> list[str]:
    """Discover every service that has quotas using ListServices.

    Discovery is a completeness boundary. Returning a short static
    fallback list would make a partial collection look successful, so any API
    failure or empty response raises. A permanent failure (denied by an SCP,
    region not opted in) marks the region ``failed`` and the job is
    acknowledged; anything else fails the job and SQS retries it.
    """
    services = []
    paginator = sq_client.get_paginator("list_services")
    for page in paginator.paginate():
        for svc in page.get("Services", []):
            code = svc.get("ServiceCode", "")
            if code:
                services.append(code)
    if not services:
        raise RuntimeError("ListServices returned no services")
    return services

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# CloudWatch Metrics Helper
# ---------------------------------------------------------------------------

def _emit_metric(metric_name: str, account_id: str) -> None:
    """One CloudWatch embedded-metric-format log line.

    No PutMetricData call and no AccountId dimension (one metric per account
    would not scale): the metric has the empty dimension set, and AccountId
    is a log property for Logs Insights.
    """
    try:
        print(json.dumps({
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [{
                    "Namespace": "QuotaWarden",
                    "Dimensions": [[]],
                    "Metrics": [{"Name": metric_name, "Unit": "Count"}],
                }],
            },
            metric_name: 1,
            "AccountId": account_id,
        }), flush=True)
    except Exception as exc:  # noqa: BLE001 - metrics never fail the job
        logger.warning("Failed to emit metric %s for %s: %s", metric_name, account_id, exc)


# ---------------------------------------------------------------------------
# Customer Account Credential Acquisition
# ---------------------------------------------------------------------------

class AccessMissingError(RuntimeError):
    """The customer's role or trust is gone.

    A direct role that can no longer be assumed (removed, or its trust or
    ExternalId changed). Not a configuration error, and retrying
    for hours doesn't help: the job is acknowledged and logged as
    QW_ACCESS_MISSING, and the scheduler pauses dispatch for the account.
    """


_ACCESS_DENIED_CODES = frozenset({
    "AccessDenied", "AccessDeniedException", "ExpiredToken", "ExpiredTokenException",
    "ResourceNotFoundException", "UnauthorizedException",
})


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None) or {}
    return str((response.get("Error") or {}).get("Code", ""))


def get_direct_session(account_id: str) -> boto3.Session:
    """Get credentials by assuming the customer's registered role DIRECTLY.

    The account must be active in the account registry; its ExternalId is
    decrypted from the item and always passed on ``sts:AssumeRole``. During
    a two-phase rotation an AccessDenied with the current ExternalId is
    retried once with the previous one (``QW_EXTERNAL_ID_FALLBACK``).

    Raises:
        RuntimeError: If the account is not a valid registration (raised
            before any STS call).
        AccessMissingError: If the role can't be assumed.
    """
    try:
        entry = _registry_entry(account_id)
    except DirectRoleMappingError as exc:
        raise RuntimeError(
            f"Direct onboarding misconfigured for account {account_id}: {exc}"
        ) from None

    # Synthetic load-test stacks only (fake_aws.py is imported only here, so
    # the production package doesn't need it). A refused guard raises
    # QW_FAKE_AWS_REFUSED and never falls back to STS.
    if os.getenv("QW_FAKE_AWS") == "1":
        import fake_aws
        fake_aws.assert_allowed([account_id], QW_STACK_NAME)
        return fake_aws.FakeSession(account_id, AWS_REGION)

    def _assume(sts_client, external_id: str) -> dict:
        return sts_client.assume_role(
            RoleArn=entry.role_arn,
            RoleSessionName=DIRECT_ROLE_SESSION_NAME,
            ExternalId=external_id,  # MANDATORY
            DurationSeconds=3600,
        )

    try:
        sts_client = boto3.client(
            "sts",
            region_name=AWS_REGION,
            config=BotoConfig(
                connect_timeout=10,
                read_timeout=30,
                retries={"max_attempts": 3},
            ),
        )
        try:
            response = _assume(sts_client, entry.external_id)
        except Exception as exc:
            if not entry.external_id_prev or _error_code(exc) not in ("AccessDenied", "AccessDeniedException"):
                raise
            logger.warning("QW_EXTERNAL_ID_FALLBACK account=%s", account_id)
            response = _assume(sts_client, entry.external_id_prev)
    except Exception as exc:
        if _error_code(exc) in _ACCESS_DENIED_CODES:
            raise AccessMissingError(
                f"Direct role for {account_id} can't be assumed ({_error_code(exc)}): "
                "role removed, or its trust or ExternalId changed"
            ) from exc
        raise RuntimeError(
            f"Failed to assume direct role for account {account_id}: {exc}"
        ) from exc
    creds = response["Credentials"]
    return boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=AWS_REGION,
    )



# ---------------------------------------------------------------------------
# Usage metrics
# ---------------------------------------------------------------------------

# GetMetricData accepts at most 500 queries per call.
GET_METRIC_DATA_MAX_QUERIES = 500
# 1-hour resolution: 168 datapoints per query over 7 days, so 500 queries stay
# under the ~100,800-datapoint response limit.
USAGE_PERIOD_SECONDS = 3600
_ALLOWED_STATS = {"Maximum", "Minimum", "Average", "Sum", "SampleCount"}

_PERIOD_UNIT_SECONDS = {
    "MICROSECOND": 1e-6, "MILLISECOND": 1e-3, "SECOND": 1, "MINUTE": 60,
    "HOUR": 3600, "DAY": 86400, "WEEK": 604800,
}


def quota_period_seconds(quota: dict) -> float | None:
    """The quota's own period in seconds (``Period`` from Service Quotas), or None."""
    period = quota.get("Period") or {}
    try:
        value = float(period.get("PeriodValue"))
    except (TypeError, ValueError):
        return None
    unit = _PERIOD_UNIT_SECONDS.get(str(period.get("PeriodUnit", "")).upper())
    if unit is None or value <= 0:
        return None
    return value * unit


# Statistics that add up events over a period: only these depend on the period.
_ACCUMULATING_STATS = {"Sum", "SampleCount"}

# A Sum/SampleCount usage metric on a quota without a Period is read per
# minute, as Service Quotas graphs it. An hourly Sum of per-minute
# ResourceCount datapoints over-counted up to ~60x.
USAGE_MINUTE_PERIOD_SECONDS = 60
# A quota Period the CloudWatch query can follow exactly.
_FOLLOWED_QUOTA_PERIODS = (60, 3600)
# Datapoint limits: GetMetricData returns at most 100,800 per call,
# GetMetricStatistics at most 1,440.
GET_METRIC_DATA_MAX_DATAPOINTS = 100_800
GET_METRIC_STATISTICS_MAX_DATAPOINTS = 1440


def usage_query_period(stat: str, quota: dict | None) -> int:
    """CloudWatch period (seconds) for reading a quota's usage.

    * Gauge stats (Maximum/Average/Minimum): USAGE_PERIOD_SECONDS (1 hour);
      the peak is the same whatever the bucket size.
    * Sum/SampleCount, quota without Period: 60 seconds, then the max over the
      lookback window (the peak per-minute total).
    * Sum/SampleCount, quota Period of 1 minute or 1 hour: that period.
    * Any other quota Period: USAGE_PERIOD_SECONDS; ``usage_comparable`` then
      returns False and no utilization is computed.
    """
    if stat not in _ACCUMULATING_STATS:
        return USAGE_PERIOD_SECONDS
    seconds = quota_period_seconds(quota or {})
    if seconds is None:
        return USAGE_MINUTE_PERIOD_SECONDS
    if seconds in _FOLLOWED_QUOTA_PERIODS:
        return int(seconds)
    return USAGE_PERIOD_SECONDS


def spec_period(spec: dict | None) -> int:
    """The query period of a ``usage_query_spec`` (older specs: 1 hour)."""
    try:
        return int((spec or {}).get("period") or USAGE_PERIOD_SECONDS)
    except (TypeError, ValueError):
        return USAGE_PERIOD_SECONDS


def usage_comparable(quota: dict, spec: dict | None = None) -> bool:
    """Whether usage can be compared with the limit.

    A rate quota (for example SES messages per second) limits usage per
    ``Period``. The value read with the spec's query period can only be
    compared with the limit when the quota has no period or the same
    period. Otherwise utilization is not computed: an hourly total says
    nothing about the per-second peak, and dividing it would only give an
    average.

    A gauge read with Maximum/Average/Minimum (for example AWS/Usage
    ResourceCount, which Service Quotas lists with a 5-minute period) is the
    same value whatever the bucket size, so it stays comparable.
    """
    if spec is not None and spec.get("stat") not in _ACCUMULATING_STATS:
        return True
    seconds = quota_period_seconds(quota)
    return seconds is None or seconds == spec_period(spec)


def usage_query_spec(service_code: str, usage_metric: dict | None, quota: dict | None = None) -> dict | None:
    """Return the CloudWatch query for a quota's usage, or None to skip it.

    Skipped (no CloudWatch lookup, stored as no usage):
    * quotas without a usage metric;
    * API-rate quotas (usage metric dimension ``Type == "API"``). Their call
      counts are noisy, rarely actionable, and include QuotaWarden's own calls;
    * the Service Quotas API's own rate metrics.

    ``period`` is the CloudWatch query period from ``usage_query_period``;
    pass the quota so it can follow the quota's own Period.
    """
    if not usage_metric:
        return None
    namespace = usage_metric.get("MetricNamespace", "")
    metric_name = usage_metric.get("MetricName", "")
    if not namespace or not metric_name:
        return None
    dims = usage_metric.get("MetricDimensions", {}) or {}
    if str(dims.get("Type", "")).upper() == "API":
        return None
    if namespace == "AWS/Usage" and service_code == "servicequotas":
        return None
    stat = usage_metric.get("MetricStatisticRecommendation") or "Maximum"
    if stat not in _ALLOWED_STATS:
        stat = "Maximum"
    return {
        "namespace": namespace,
        "metric_name": metric_name,
        "dimensions": [{"Name": k, "Value": v} for k, v in sorted(dims.items())],
        "stat": stat,
        "period": usage_query_period(stat, quota),
    }


def fetch_usage_peaks(
    cw_client: Any, specs: dict[str, dict], lookback_hours: int = USAGE_LOOKBACK_HOURS
) -> dict[str, Decimal | None]:
    """Return the peak value per quota over the lookback window.

    ``specs`` maps a caller key (quota code) to a ``usage_query_spec``. Uses
    batched ``GetMetricData``, following ``NextToken``. Queries are grouped
    by period; a batch holds at most 500 queries and at most as many as fit
    in the 100,800-datapoint response limit (500 hourly queries, 10
    per-minute queries over 7 days). A key maps to None when CloudWatch
    returned no datapoints.

    Raises RuntimeError if CloudWatch fails or a query does not complete, so
    a failed lookup never becomes a stored zero.
    """
    if not specs:
        return {}
    end_time = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start_time = end_time - timedelta(hours=lookback_hours)
    by_period: dict[int, list[str]] = {}
    for key, spec in specs.items():
        by_period.setdefault(spec_period(spec), []).append(key)
    chunks: list[list[str]] = []
    for period, keys in sorted(by_period.items(), reverse=True):
        points = max(1, math.ceil(lookback_hours * 3600 / period))
        size = max(1, min(GET_METRIC_DATA_MAX_QUERIES, GET_METRIC_DATA_MAX_DATAPOINTS // points))
        chunks.extend(keys[i:i + size] for i in range(0, len(keys), size))
    peaks: dict[str, Decimal | None] = {}
    for chunk in chunks:
        ids = {f"q{i}": key for i, key in enumerate(chunk)}
        queries = [
            {
                "Id": qid,
                "MetricStat": {
                    "Metric": {
                        "Namespace": specs[key]["namespace"],
                        "MetricName": specs[key]["metric_name"],
                        "Dimensions": specs[key]["dimensions"],
                    },
                    "Period": spec_period(specs[key]),
                    "Stat": specs[key]["stat"],
                },
                "ReturnData": True,
            }
            for qid, key in ids.items()
        ]
        values: dict[str, list[float]] = {qid: [] for qid in ids}
        status: dict[str, str] = {}
        request: dict[str, Any] = {
            "MetricDataQueries": queries,
            "StartTime": start_time,
            "EndTime": end_time,
        }
        while True:
            response = cw_client.get_metric_data(**request)
            for result in response.get("MetricDataResults", []):
                qid = result.get("Id")
                if qid in values:
                    values[qid].extend(result.get("Values", []))
                    status[qid] = result.get("StatusCode", "Complete")
            token = response.get("NextToken")
            if not isinstance(token, str) or not token or token == request.get("NextToken"):
                break
            request["NextToken"] = token
        incomplete = [ids[q] for q, st in status.items() if st not in ("Complete",)]
        missing = [ids[q] for q in ids if q not in status]
        if incomplete or missing:
            raise RuntimeError(
                "CloudWatch GetMetricData did not complete for "
                f"{len(incomplete) + len(missing)} quota(s), e.g. {(incomplete + missing)[0]}"
            )
        for qid, key in ids.items():
            peaks[key] = Decimal(str(max(values[qid]))) if values[qid] else None
    return peaks



def _metric_key(namespace: str, metric_name: str, dimensions: list[dict]) -> tuple:
    return (namespace, metric_name,
            frozenset((d.get("Name", ""), d.get("Value", "")) for d in dimensions or []))


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code", "")
    return ""


class UsageReader:
    """Usage peaks for one account and region.

    * Only metrics that exist are queried. ListMetrics (one paginated call per
      namespace, results for the last two weeks) tells which usage metrics
      have data; the others have no datapoints in the 7-day window, so they
      are None without a CloudWatch query. Most quotas have no usage, so this
      removes almost all metric requests (GetMetricData is billed per metric).
      If ListMetrics is denied or fails, every metric is queried as before.
    * Older customer roles may allow GetMetricStatistics
      but not GetMetricData. On AccessDenied the reader switches to
      GetMetricStatistics for the rest of the job and reports
      ``cloudwatch:GetMetricData`` under "needs role update".
    A failed lookup still raises, so it never becomes a stored zero.
    """

    def __init__(self, cw_client: Any, workers: int = 5):
        self._cw = cw_client
        self._workers = max(1, workers)
        self._listed: dict[str, set | None] = {}
        self.use_statistics = False
        self.needs_role_update: set[str] = set()
        self.metrics_requested = 0

    def _existing(self, namespace: str) -> set | None:
        if namespace not in self._listed:
            found: set | None = set()
            try:
                for page in self._cw.get_paginator("list_metrics").paginate(Namespace=namespace):
                    for m in page.get("Metrics", []):
                        found.add(_metric_key(namespace, m.get("MetricName", ""), m.get("Dimensions", [])))
            except Exception as exc:  # noqa: BLE001 - optimisation only
                if _error_code(exc) in ACCESS_DENIED_CODES:
                    self.needs_role_update.add("cloudwatch:ListMetrics")
                logger.warning("ListMetrics %s failed (%s); querying every usage metric",
                               namespace, _error_code(exc) or type(exc).__name__)
                found = None
            self._listed[namespace] = found
        return self._listed[namespace]

    def peaks(self, specs: dict[str, dict], lookback_hours: int = USAGE_LOOKBACK_HOURS
              ) -> dict[str, Decimal | None]:
        result: dict[str, Decimal | None] = {}
        to_query: dict[str, dict] = {}
        for key, spec in specs.items():
            existing = self._existing(spec["namespace"])
            if existing is not None and _metric_key(
                    spec["namespace"], spec["metric_name"], spec["dimensions"]) not in existing:
                result[key] = None
            else:
                to_query[key] = spec
        if not to_query:
            return result
        self.metrics_requested += len(to_query)
        if not self.use_statistics:
            try:
                result.update(fetch_usage_peaks(self._cw, to_query, lookback_hours))
                return result
            except ClientError as exc:
                if _error_code(exc) not in ACCESS_DENIED_CODES:
                    raise
                self.use_statistics = True
                self.needs_role_update.add("cloudwatch:GetMetricData")
                logger.warning("GetMetricData denied; using GetMetricStatistics for this job")
        result.update(fetch_usage_peaks_statistics(self._cw, to_query, lookback_hours, self._workers))
        return result


def fetch_usage_peaks_statistics(
    cw_client: Any, specs: dict[str, dict], lookback_hours: int = USAGE_LOOKBACK_HOURS, workers: int = 5,
) -> dict[str, Decimal | None]:
    """Same result as ``fetch_usage_peaks`` with GetMetricStatistics (for
    customer roles without GetMetricData). One call per quota, or one call per 1,440 datapoints (one
    day) for per-minute queries. Raises if any lookup fails."""
    from concurrent.futures import ThreadPoolExecutor

    end_time = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start_time = end_time - timedelta(hours=lookback_hours)

    def _one(item: tuple[str, dict]) -> tuple[str, Decimal | None]:
        key, spec = item
        period = spec_period(spec)
        step = timedelta(seconds=period * GET_METRIC_STATISTICS_MAX_DATAPOINTS)
        values: list[float] = []
        window_start = start_time
        while window_start < end_time:
            window_end = min(window_start + step, end_time)
            response = cw_client.get_metric_statistics(
                Namespace=spec["namespace"], MetricName=spec["metric_name"],
                Dimensions=spec["dimensions"], StartTime=window_start, EndTime=window_end,
                Period=period, Statistics=[spec["stat"]],
            )
            values.extend(p[spec["stat"]] for p in response.get("Datapoints", []) if spec["stat"] in p)
            window_start = window_end
        return key, (Decimal(str(max(values))) if values else None)

    if not specs:
        return {}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(specs)))) as pool:
        return dict(pool.map(_one, specs.items()))


def load_previous(dynamodb: Any, account_id: str, region: str, sks: list[str]) -> dict[str, dict]:
    """Previous records (history, alerted level) for these sort keys.

    Keys are ``{pk: "<account>#<region>", sk: "<svc>#<code>"}``; the result
    maps sk to the stored row. BatchGetItem, 100 keys per call, retrying
    unprocessed keys. Raises if keys stay unprocessed, so the service is
    retried rather than written without its history.
    """
    pk = quota_pk(account_id, region)
    found: dict[str, dict] = {}
    for offset in range(0, len(sks), 100):
        pending: dict[str, Any] = {DYNAMO_TABLE_QUOTAS: {
            "Keys": [{"pk": pk, "sk": k} for k in sks[offset:offset + 100]],
        }}
        for attempt in range(5):
            response = dynamodb.batch_get_item(RequestItems=pending)
            rows = (response.get("Responses") or {}).get(DYNAMO_TABLE_QUOTAS) or []
            if isinstance(rows, list):
                for row in rows:
                    sk = row.get("sk") or "#".join(str(row.get("quota_key", "")).split("#")[:2])
                    found[sk] = row
            pending = response.get("UnprocessedKeys") or {}
            if not isinstance(pending, dict) or not pending:
                break
            time.sleep(min(2 ** attempt * 0.1, 2))
        else:
            raise RuntimeError("DynamoDB BatchGetItem left keys unprocessed")
    return found


# ServiceQuotas key, sparse usage index and retention.
QUOTA_TTL_DAYS = 30
USAGE_INDEX_LEVELS = ("watch", "warning", "critical")


def quota_pk(account_id: str, region: str) -> str:
    return f"{account_id}#{region}"


def usage_sort_key(pct: Any, account_id: str, region: str, service_code: str, quota_code: str) -> str:
    """UsageIndex sort key: ascending order is descending utilization.

    ``999.999 - pct`` zero-padded to 7.3, so a plain string sort puts the
    most used quota first (pct above 100 sorts first; None sorts last).
    """
    try:
        value = float(pct) if pct is not None else 0.0
    except (TypeError, ValueError):
        value = 0.0
    value = max(0.0, min(value, 999.999))
    return f"{999.999 - value:07.3f}#{account_id}#{region}#{service_code}#{quota_code}"


def apply_storage_keys(item: dict, now_iso: str) -> dict:
    """Set the expires_ttl and the sparse UsageIndex/AccountUsageIndex attributes on *item*.

    ``usage_pk`` (the level), ``usage_sk`` and ``usage_acct`` (the pk) are
    set only when the quota is in use (value > 0) or at watch/warning/critical;
    otherwise all are absent, so the full put removes a row from both indexes
    when usage drops.
    """
    item["expires_ttl"] = int(datetime.fromisoformat(now_iso).timestamp()) + QUOTA_TTL_DAYS * 86400
    level = item.get("level") or "unknown"
    try:
        in_use = float(item.get("value") or 0) > 0
    except (TypeError, ValueError):
        in_use = False
    item.pop("usage_pk", None)
    item.pop("usage_sk", None)
    item.pop("usage_acct", None)
    if in_use or level in USAGE_INDEX_LEVELS:
        # In use without a computable utilization (no limit) is listed as ok.
        item["usage_pk"] = level if level in USAGE_INDEX_LEVELS else "ok"
        item["usage_acct"] = item["pk"]
        item["usage_sk"] = usage_sort_key(
            item.get("utilization_pct"), item["account_id"], item["region"],
            item["service_code"], item["sk"].split("#", 1)[1],
        )
    return item


# Rewriting every quota row every cycle would be most of the DynamoDB cost. A row whose content didn't change is
# skipped, and still rewritten at least every QUOTA_REWRITE_DAYS so its
# last_updated stays recent.
QUOTA_REWRITE_DAYS = max(1, int(os.getenv("QUOTA_REWRITE_DAYS", "7") or 7))


def row_unchanged(item: dict, previous: dict | None, now_iso: str,
                  threshold_seconds: float | None = None) -> bool:
    """True when *item* equals the stored row (ignoring last_updated and
    expires_ttl, which follows it) and the
    stored row is younger than QUOTA_REWRITE_DAYS."""
    if not previous:
        return False
    stored = str(previous.get("last_updated", ""))
    try:
        age = datetime.fromisoformat(now_iso) - datetime.fromisoformat(stored)
    except ValueError:
        return False
    if threshold_seconds is None:
        threshold_seconds = QUOTA_REWRITE_DAYS * 86400
    if age.total_seconds() >= threshold_seconds:
        return False
    keys = (set(item) | set(previous)) - {"last_updated", "expires_ttl"}
    return all(item.get(k) == previous.get(k) for k in keys)


# Fields that change without the quota changing (not part of the hash).
_HASH_EXCLUDED = frozenset({
    "last_updated", "history", "trend", "daily_growth", "days_to_breach",
    "alerted_level", "expires_ttl",
})


def _canonical(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    return value


def service_content_hash(rows: list[dict]) -> str:
    """sha256[:16] of the canonical JSON of a service's static rows."""
    import hashlib
    canonical = sorted(
        (json.dumps(_canonical({k: v for k, v in r.items() if k not in _HASH_EXCLUDED}),
                    sort_keys=True, default=str)
         for r in rows),
    )
    return hashlib.sha256("\n".join(canonical).encode("utf-8")).hexdigest()[:16]


def rewrite_jitter(account_id: str, region: str, service_code: str) -> int:
    """0 .. QUOTA_REWRITE_DAYS/2 days, stable per (account, region, service),
    so rewrites spread over days instead of all landing on day 7."""
    import hashlib
    digest = hashlib.sha256(f"{account_id}#{region}#{service_code}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % max(1, QUOTA_REWRITE_DAYS * 86400 // 2)


# CloudWatch query period stored on CloudWatch-sourced records. Rows
# without this marker were read with the 1-hour period.
USAGE_QUERY_PERIOD_FIELD = "usage_query_period_seconds"


def reset_on_method_change(item: dict, previous: dict | None) -> dict | None:
    """Drop the previous record when usage was read differently.

    Rows without the period marker for Sum quotas without a Period hold hourly sums
    (up to ~60x too high). Keeping their history would give a wrong trend
    and daily growth, and their alerted level would hold back a new alert,
    so the history and alerted level restart. Returns None in that case,
    else ``previous`` unchanged.
    """
    if not previous or USAGE_QUERY_PERIOD_FIELD not in item:
        return previous
    try:
        before = int(previous.get(USAGE_QUERY_PERIOD_FIELD) or USAGE_PERIOD_SECONDS)
    except (TypeError, ValueError):
        before = None
    if before != int(item[USAGE_QUERY_PERIOD_FIELD]):
        return None
    return previous


def apply_insights(item: dict, spec: dict | None, peak: Decimal | None, previous: dict | None, today) -> str | None:
    """Add level, history and trend to a quota record.

    Returns the level to alert on (warning/critical) when the quota has
    risen above the level it was last alerted at, else None. The record's
    ``alerted_level`` is carried over unchanged here and only raised after
    the alert is sent (see publish_quota_alerts), so a failed send retries.
    """
    previous = previous or {}
    history = previous.get("history") or []
    alerted = previous.get("alerted_level") or ""
    if spec and peak is not None:
        pct = utilization_pct(peak, item["limit"])
        level = level_for(pct, THRESHOLDS)
        history = update_history(history, today, peak)
        item["utilization_pct"] = to_decimal(pct)
    else:
        level = "unknown"
    item["level"] = level
    if history:
        item["history"] = history
        t = trend(history, item["limit"])
        item["trend"] = t["trend"]
        if t["daily_growth"] is not None:
            item["daily_growth"] = to_decimal(t["daily_growth"])
        if t["days_to_breach"] is not None:
            item["days_to_breach"] = to_decimal(t["days_to_breach"])
    # Back to OK/Watch resets the alert, so a later rise alerts again.
    if level in ("ok", "watch"):
        alerted = ""
    item["alerted_level"] = alerted
    if level in ALERT_LEVELS and LEVEL_RANK[level] > LEVEL_RANK.get(alerted or "ok", 1):
        return level
    return None


def apply_throttles(item: dict, alert_level: str | None) -> str | None:
    """Bedrock: any throttled request in the window makes the quota Critical."""
    if int(item.get("throttles") or 0) <= 0 or item.get("level") == "critical":
        return alert_level
    item["level"] = "critical"
    alerted = item.get("alerted_level") or ""
    if LEVEL_RANK["critical"] > LEVEL_RANK.get(alerted or "ok", 1):
        return "critical"
    return alert_level


OUTBOX_TTL_DAYS = 7
SUMMARY_TTL_DAYS = 30
SUMMARY_TOP = 20
SUMMARY_FAILED_SERVICES = 50
OUTBOX_MAX_ALERTS = 50
SUMMARY_LEVELS = ("critical", "warning", "watch", "ok")


def _alert_row(a: dict) -> dict:
    row = {
        "service_code": a.get("service_code", ""),
        "service_name": a.get("service_name", ""),
        "quota_code": str(a.get("sk", "#")).split("#", 1)[1],
        "quota_name": a.get("quota_name", ""),
        "value": a.get("value"),
        "limit": a.get("limit"),
        "utilization_pct": a.get("utilization_pct"),
        "level": a.get("level", ""),
    }
    if a.get("days_to_breach") is not None:
        row["days_to_breach"] = a["days_to_breach"]
    return row


def enqueue_outbox(kind: str, account_id: str, region: str, severity: str, payload: dict) -> bool:
    """One Outbox item on the SNS channel; the hourly digest sends it."""
    import uuid
    now = datetime.now(timezone.utc)
    item = {
        "pk": "channel#sns",
        "sk": f"{now.isoformat()}#{uuid.uuid4()}",
        "severity": severity,
        "account_id": account_id,
        "region": region,
        "kind": kind,
        "payload": payload,
        "sent": False,
        "expires_ttl": int(now.timestamp()) + OUTBOX_TTL_DAYS * 86400,
    }
    try:
        boto3.resource("dynamodb", region_name=AWS_REGION).Table(TABLE_OUTBOX).put_item(Item=item)
    except Exception:
        logger.exception("Outbox %s enqueue failed for %s %s; will retry next run", kind, account_id, region)
        _emit_metric("QuotaAlertPublishFailed", account_id)
        return False
    return True


def publish_quota_alerts(account_id: str, region: str, alerts: list[dict]) -> bool:
    """Enqueue one ``quota_alert`` Outbox item per job for newly raised quotas.

    The collector never publishes to SNS: the scheduler's hourly digest
    sends the Outbox items. True only when the item was written, so the
    quotas are marked alerted only then and a failure retries next run.
    """
    if not alerts or not QUOTA_ALERTS_ENABLED:
        return False
    alerts = sorted(alerts, key=lambda a: (-LEVEL_RANK[a["level"]], -float(a.get("utilization_pct") or 0)))
    payload = {
        "topic": "alerts",
        "total": len(alerts),
        "alerts": [_alert_row(a) for a in alerts[:OUTBOX_MAX_ALERTS]],
    }
    return enqueue_outbox("quota_alert", account_id, region, alerts[0]["level"], payload)


def _bucket(level: str) -> str:
    return level if level in SUMMARY_LEVELS else "no_data"


def _top_row(item: dict) -> dict:
    row = {
        "service_code": item.get("service_code", ""),
        "quota_code": str(item.get("sk", "#")).split("#", 1)[1],
        "quota_name": item.get("quota_name", ""),
        "value": item.get("value"),
        "limit": item.get("limit"),
        "utilization_pct": item.get("utilization_pct"),
        "level": item.get("level", ""),
    }
    if item.get("days_to_breach") is not None:
        row["breach_days"] = item["days_to_breach"]
    return row


def _top(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda r: (-float(r.get("utilization_pct") or 0),
                                       r.get("service_code", ""), r.get("quota_code", "")))[:SUMMARY_TOP]


def _worst(counts: dict) -> str:
    for level in SUMMARY_LEVELS:
        if int(counts.get(level) or 0) > 0:
            return level
    return "no_data"


def write_summaries(account_id: str, region: str, *, counts: dict, top: list[dict],
                    services_total: int, services_ok: int, failed_services: list[str],
                    coverage_status: str, now_iso: str, merge: bool = False) -> None:
    """Summaries items: ``acct#<id>`` / ``region#<r>``, then the
    ``account`` roll-up from the account's region items in REGION_ALLOWLIST.

    ``merge`` (follow-up jobs) adds this run's counts and top rows to the
    stored region item. Never fails the job.
    """
    from boto3.dynamodb.conditions import Key
    scope = f"acct#{account_id}"
    try:
        table = boto3.resource("dynamodb", region_name=AWS_REGION).Table(TABLE_SUMMARIES)
        items = table.query(
            KeyConditionExpression=Key("scope").eq(scope) & Key("kind").begins_with("region#"),
        ).get("Items", [])
        items = [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []
        stored = next((i for i in items if i.get("kind") == f"region#{region}"), None)
        counts = {k: int(counts.get(k) or 0) for k in (*SUMMARY_LEVELS, "no_data")}
        if merge and stored:
            for k in counts:
                counts[k] += int((stored.get("counts") or {}).get(k) or 0)
            top = _top(list(stored.get("top") or []) + top)
        ttl = int(datetime.fromisoformat(now_iso).timestamp()) + SUMMARY_TTL_DAYS * 86400
        region_item = {
            "scope": scope,
            "kind": f"region#{region}",
            "account_id": account_id,
            "region": region,
            "counts": counts,
            "top": _top(top),
            "services_total": int(services_total),
            "services_ok": int(services_ok),
            "failed_services": list(failed_services)[:SUMMARY_FAILED_SERVICES],
            "coverage_status": coverage_status,
            "last_collected_at": now_iso,
            "expires_ttl": ttl,
        }
        table.put_item(Item=region_item)
        regions = {i.get("kind"): i for i in items}
        regions[region_item["kind"]] = region_item
        rows = [i for k, i in regions.items() if str(k).split("#", 1)[-1] in REGION_ALLOWLIST]
        total = {k: sum(int((i.get("counts") or {}).get(k) or 0) for i in rows)
                 for k in (*SUMMARY_LEVELS, "no_data")}
        table.put_item(Item={
            "scope": scope,
            "kind": "account",
            "account_id": account_id,
            "counts": total,
            "worst_level": _worst(total),
            "last_collected_at": max((str(i.get("last_collected_at") or "") for i in rows), default=now_iso),
            "regions_complete": sum(1 for i in rows if i.get("coverage_status") == "complete"),
            "regions_total": len(rows),
            "expires_ttl": ttl,
        })
    except Exception:
        logger.warning("QW_SUMMARY_WRITE_FAILED account_id=%s region=%s", account_id, region, exc_info=True)


# ---------------------------------------------------------------------------
# AM-coverage assessment (monthly, in the collector)
# ---------------------------------------------------------------------------

ASSESSMENT_INTERVAL_DAYS = 30


def assessment_region() -> str | None:
    """The one region per account whose job runs the assessment."""
    if AWS_REGION in REGION_ALLOWLIST:
        return AWS_REGION
    return min(REGION_ALLOWLIST) if REGION_ALLOWLIST else None


def assessment_due(region: str, stored_row: dict | None, followup: bool, now_iso: str) -> bool:
    """Due in the assessment region when the last one is missing or >= 30 days old.

    Follow-ups never assess; an unreadable region row (None) doesn't either.
    """
    if followup or not isinstance(stored_row, dict) or region != assessment_region():
        return False
    last = stored_row.get("coverage_assessed_at")
    if not last:
        return True
    try:
        age = datetime.fromisoformat(now_iso) - datetime.fromisoformat(str(last))
    except ValueError:
        return True
    return age.total_seconds() >= ASSESSMENT_INTERVAL_DAYS * 86400


def services_with_usage(cw_client: Any) -> set[str] | None:
    """Lower-cased services with AWS/Usage metrics, or None when unreadable."""
    try:
        found: set[str] = set()
        for page in cw_client.get_paginator("list_metrics").paginate(Namespace="AWS/Usage"):
            for metric in page.get("Metrics", []):
                for dim in metric.get("Dimensions", []):
                    if dim.get("Name") == "Service" and dim.get("Value"):
                        found.add(str(dim["Value"]).lower())
        return found
    except Exception:
        logger.warning("AWS/Usage ListMetrics failed; usage unknown for the assessment", exc_info=True)
        return None


def run_assessment(account_id: str, cw_client: Any, quotas: list[tuple[str, dict]],
                   failed_services: list[str], am_status: str, am_mode: str, now_iso: str) -> bool:
    """Classify the listed quotas, store them and the account totals.

    Same item shape as the dashboard's QuotaAssessor. Failed services or an
    unknown usage list make the result ``partial`` (the date is still
    recorded; the next one is in 30 days). Returns True when written.
    """
    usage = services_with_usage(cw_client)
    counts = {name: 0 for name in ASSESSMENT_SCENARIOS}
    try:
        dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
        with dynamodb.Table(TABLE_ASSESSMENTS).batch_writer(overwrite_by_pkeys=["account_id", "quota_key"]) as batch:
            for svc_code, q in quotas:
                has_metric = bool(q.get("UsageMetric"))
                adjustable = bool(q.get("Adjustable", False))
                scenario = classify_quota(has_metric, adjustable, am_status, am_mode, svc_code, usage)
                counts[scenario] += 1
                batch.put_item(Item={
                    "account_id": account_id,
                    "quota_key": f"{svc_code}#{q.get('QuotaCode', '')}",
                    "service_code": svc_code,
                    "service_name": q.get("ServiceName", ""),
                    "quota_name": q.get("QuotaName", ""),
                    "quota_code": q.get("QuotaCode", ""),
                    "has_usage_metric": has_metric,
                    "is_adjustable": adjustable,
                    "scenario": scenario,
                    "last_assessed": now_iso,
                    "am_status": am_status,
                    "am_mode": am_mode,
                })
        problems = []
        if failed_services:
            problems.append(f"{len(failed_services)} service error(s)")
        if usage is None:
            problems.append("CloudWatch usage list unavailable")
        unmanaged = counts["unmanaged_in_use"] + counts["unmanaged_unused"] + counts["unmanaged_usage_unknown"]
        fields = {
            "assessment_status": "partial" if problems else "complete",
            "assessment_issues": "; ".join(problems)[:300],
            "last_assessment_date": now_iso,
            "assessment_total": str(len(quotas)),
            "assessment_managed_auto_adjust": str(counts["managed_auto_adjust"]),
            "assessment_managed_notify_only": str(counts["managed_notify_only"]),
            "assessment_unmanaged": str(unmanaged),
            "assessment_unmanaged_in_use": str(counts["unmanaged_in_use"]),
            "assessment_unmanaged_unused": str(counts["unmanaged_unused"]),
        }
        dynamodb.Table(TABLE_ACCOUNT_CONFIG).update_item(
            Key={"account_id": account_id},
            UpdateExpression="SET " + ", ".join(f"{k} = :{k}" for k in fields),
            ExpressionAttributeValues={f":{k}": v for k, v in fields.items()},
            ConditionExpression="attribute_exists(account_id)",
        )
    except Exception:
        logger.warning("QW_ASSESSMENT_FAILED account_id=%s", account_id, exc_info=True)
        return False
    if problems:
        logger.warning("QW_ASSESSMENT_PARTIAL: account %s: %s", account_id, "; ".join(problems))
    logger.info("Account %s assessment: %d quotas %s", account_id, len(quotas), counts)
    return True


# ---------------------------------------------------------------------------
# Quota Collection
# ---------------------------------------------------------------------------

_UNSET: Any = object()


def collect_account_quotas(
    customer_session: boto3.Session,
    account_id: str,
    regions: list[str],
    job_id: str = "",
    region_row: Any = _UNSET,
    services: list[str] | None = None,
    attempt: int = 0,
) -> dict[str, Any]:
    """Collect quotas for specified regions.

    When called with a single region (region-level fan-out), processes
    only that region. When called with multiple regions (legacy path),
    processes them sequentially.

    Usage is the peak over USAGE_LOOKBACK_HOURS, fetched per service with
    batched CloudWatch GetMetricData calls.

    Args:
        customer_session: Session assumed into customer account.
        account_id: Customer account ID.
        regions: List of regions to collect (typically 1 for region fan-out).
        job_id: The job id (recorded once the job is acknowledged).
        region_row: The stored RegionConfig row (``read_region_row``) for a
            single region; read here when not passed. None = unknown.
        services: Follow-up job: only these services (no ListServices), and
            the coverage is merged with the stored row.
        attempt: Follow-up number (0 for the dispatched job).

    Returns:
        dict with records_collected, errors, regions_processed, and timing details.
    """
    now = datetime.now(timezone.utc).isoformat()
    dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
    quotas_table = dynamodb.Table(DYNAMO_TABLE_QUOTAS)

    total_count = 0
    all_errors: list[str] = []
    followups: list[dict] = []
    # Unclassified failures re-raise after the coverage write (SQS retry).
    raise_after: BaseException | None = None
    today = datetime.now(timezone.utc).date()
    # One counter per account so the global IAM summary is read once.
    counter = DirectCounter(customer_session)

    for region in regions:
        region_start = time.time()
        stored_row = (region_row if region_row is not _UNSET and len(regions) == 1
                      else read_region_row(account_id, region))
        if services is not None and stored_row is None:
            raise RuntimeError(
                f"Follow-up for {account_id} {region}: the stored coverage could not be read"
            )
        region_count = 0
        region_errors: list[str] = []
        metrics_checked = 0
        metrics_with_data = 0
        metric_errors = 0
        # Per-service outcome counters expose partial refreshes
        services_succeeded = 0
        services_unsupported = 0
        services_access_denied = 0
        services_throttled = 0
        region_services: list[str] = []
        pending_alerts: list[dict] = []
        written_keys: set[tuple[str, str]] = set()
        quotas_unchanged = 0
        quotas_without_data = 0
        bedrock_unmatched: list[str] = []
        bedrock_models = 0
        bedrock_error = ""
        usage_reader = None
        # Which services failed and why ("ec2: AccessDenied"), for the
        # Scan Coverage drill-down. Capped so the region row stays small.
        failed_services: list[str] = []
        # Services that failed transiently (follow-up message) and a
        # permanent region-level failure (SCP-denied or not opted in).
        retry_services: list[str] = []
        region_failed = False
        # Per-service content hashes "<hash>|<rewritten epoch>".
        stored_hashes = dict((stored_row or {}).get("coverage_service_hashes") or {})
        new_hashes: dict[str, str] = {}
        now_ts = int(datetime.fromisoformat(now).timestamp())
        static_skipped = 0
        rewrite_after = QUOTA_REWRITE_DAYS * 86400
        # The monthly AM-coverage assessment reuses this job's quota lists.
        assess = assessment_due(region, stored_row, services is not None, now)
        assessment_quotas: list[tuple[str, dict]] = []
        cw_client = None
        # Summaries: level counts and the most used quotas.
        level_counts = {k: 0 for k in (*SUMMARY_LEVELS, "no_data")}
        top_rows: list[dict] = []

        try:
            sq_client = customer_session.client(
                "service-quotas",
                region_name=region,
                config=BotoConfig(retries={"max_attempts": 3, "mode": "adaptive"}),
            )
            cw_client = customer_session.client(
                "cloudwatch",
                region_name=region,
                # Metric failures fail the job (F5), so absorb transient
                # throttling here with more adaptive retries before giving up.
                config=BotoConfig(retries={"max_attempts": 8, "mode": "adaptive"}),
            )
            # Queries only metrics that exist, and falls back to
            # GetMetricStatistics where GetMetricData isn't allowed.
            usage_reader = UsageReader(cw_client, CW_WORKERS)

            if services is not None:
                # Follow-up: only the services that failed transiently.
                region_services = [str(s) for s in services if s]
            else:
                try:
                    region_services = _discover_services(sq_client)
                except Exception as exc:
                    if classify_error(exc) != "permanent":
                        raise
                    region_failed = True
                    region_services = []
                    failed_services.append(f"all services: {_failure_label(exc)}")
                    region_errors.append(
                        f"Listing services failed for {account_id} in {region}: {_error_code(exc)}"
                    )
            logger.info(
                "account_id=%s region=%s services_discovered=%d followup_attempt=%d",
                account_id, region, len(region_services), attempt,
            )

            for svc_idx, svc_code in enumerate(region_services):
                svc_start = time.time()
                svc_name = svc_code
                svc_quota_count = 0

                try:
                    # Bounded per-service retry on throttling so a
                    # transient ThrottlingException does not silently skip a
                    # service. On final exhaustion we re-raise to fail the job.
                    quotas: list[dict] = []
                    for service_attempt in range(1, SERVICE_API_ATTEMPTS + 1):
                        try:
                            paginator = sq_client.get_paginator("list_service_quotas")
                            for page in paginator.paginate(ServiceCode=svc_code):
                                quotas.extend(page.get("Quotas", []))
                            break
                        except ClientError as exc:
                            error_code = exc.response.get("Error", {}).get("Code", "")
                            if error_code not in (
                                "TooManyRequestsException",
                                "ThrottlingException",
                            ):
                                raise
                            quotas.clear()
                            if service_attempt == SERVICE_API_ATTEMPTS:
                                services_throttled += 1
                                raise
                            # Exponential backoff (1, 2, 4, 8s) plus jitter so
                            # parallel region jobs don't retry in lockstep.
                            # B311 reviewed: retry jitter, not security.
                            delay = 2 ** (service_attempt - 1) + random.uniform(0, 1)  # nosec B311
                            logger.warning(
                                "ListServiceQuotas account=%s region=%s service=%s "
                                "throttled on attempt %d/%d; retrying in %.1fs",
                                account_id, region, svc_code,
                                service_attempt, SERVICE_API_ATTEMPTS, delay,
                            )
                            time.sleep(delay)

                    list_duration_ms = int((time.time() - svc_start) * 1000)
                    if assess:
                        assessment_quotas.extend((svc_code, q) for q in quotas)

                    # One batched GetMetricData lookup per service; the
                    # stored value is the peak over USAGE_LOOKBACK_HOURS.
                    cw_start = time.time()
                    items_to_write: list[dict] = []
                    svc_metric_failed = False
                    specs = {}
                    rate_quotas: dict[str, float] = {}
                    for q in quotas:
                        spec = usage_query_spec(svc_code, q.get("UsageMetric"), q)
                        if spec and not usage_comparable(q, spec):
                            # No utilization for rate quotas whose
                            # period differs from the metric period.
                            rate_quotas[q.get("QuotaCode", "")] = quota_period_seconds(q) or 0
                            continue
                        if spec:
                            specs[q.get("QuotaCode", "")] = spec
                    metrics_checked += len(specs)
                    try:
                        peaks = usage_reader.peaks(specs)
                    except Exception as metric_exc:
                        # A failed lookup must not become a
                        # stored zero-usage record. Nothing is written for this
                        # service; it is retried in a follow-up unless the
                        # error is permanent.
                        metric_errors += len(specs) or 1
                        svc_metric_failed = True
                        if classify_error(metric_exc) != "permanent":
                            retry_services.append(svc_code)
                        failed_services.append(
                            f"{svc_code}: CloudWatch {_error_code(metric_exc) or type(metric_exc).__name__}")
                        region_errors.append(
                            f"CloudWatch lookup failed for {svc_code} in {region}: {metric_exc}"
                        )
                        peaks = None

                    # Exact counts from the service API where known.
                    direct: dict[str, Decimal] = {}
                    for q in quotas:
                        code = q.get("QuotaCode", "")
                        if (svc_code, code) in DIRECT_COUNTS:
                            counted = counter.count(svc_code, code, region)
                            if counted is not None:
                                direct[code] = counted

                    # Bedrock tokens/requests per minute per model.
                    bedrock: dict[str, dict] = {}
                    if (svc_code == "bedrock" and BEDROCK_CHECK_ENABLED and peaks is not None
                            and usage_reader.use_statistics):
                        bedrock_error = "skipped: the customer role needs cloudwatch:GetMetricData"
                    elif svc_code == "bedrock" and BEDROCK_CHECK_ENABLED and peaks is not None:
                        try:
                            bedrock, unmatched = bedrock_usage(
                                cw_client, quotas, min(USAGE_LOOKBACK_HOURS, 168),
                                datetime.now(timezone.utc),
                            )
                            bedrock_unmatched.extend(unmatched)
                            bedrock_models += len({b["model_id"] for b in bedrock.values()}) + len(unmatched)
                        except Exception as exc:  # noqa: BLE001 - extra check, never fails the job
                            bedrock_error = f"{type(exc).__name__}: {exc}"[:300]
                            logger.warning("Bedrock check failed for %s %s", account_id, region, exc_info=True)
                        for code, entry in bedrock.items():
                            direct[code] = entry["peak"]

                    # Build the rows first; "static" rows (no usage value)
                    # of a service whose content hash is unchanged are neither
                    # read nor written until their jittered rewrite is due.
                    previous: dict[str, dict] = {}
                    usage_rows: list[tuple[dict, dict | None, Any]] = []
                    static_rows: list[tuple[dict, dict | None, Any]] = []
                    skip_static = False
                    if peaks is not None:
                        metrics_with_data += sum(1 for v in peaks.values() if v is not None)
                        for q in quotas:
                            quota_code = q.get("QuotaCode", "")
                            spec = specs.get(quota_code)
                            peak = peaks.get(quota_code) if spec else None
                            source = "cloudwatch" if spec else ""
                            if quota_code in direct:
                                spec = {"stat": "api_count"}
                                peak = direct[quota_code]
                                source = "api"
                            if quota_code in bedrock:
                                spec = {"stat": "max_per_minute"}
                                source = "bedrock"
                            item = {
                                "pk": quota_pk(account_id, region),
                                "sk": f"{svc_code}#{quota_code}",
                                "account_id": account_id,
                                # Legacy key, kept for existing readers.
                                "quota_key": f"{svc_code}#{quota_code}#{region}",
                                "quota_arn": q.get("QuotaArn", ""),
                                "quota_name": q.get("QuotaName", ""),
                                "service_code": svc_code,
                                "service_name": q.get("ServiceName") or svc_code,
                                "region": region,
                                "value": peak if peak is not None else Decimal("0"),
                                "limit": Decimal(str(q.get("Value", 0))),
                                "unit": q.get("Unit", "None"),
                                "is_adjustable": q.get("Adjustable", True),
                                "last_updated": now,
                                # How the value was measured.
                                "usage_window_hours": USAGE_LOOKBACK_HOURS if source == "cloudwatch" else 0,
                                "usage_statistic": spec["stat"] if spec else "",
                                "usage_source": source,
                            }
                            if source == "cloudwatch":
                                # How usage was read (see reset_on_method_change).
                                item[USAGE_QUERY_PERIOD_FIELD] = spec_period(spec)
                            if source == "bedrock":
                                b = bedrock[quota_code]
                                item["usage_window_hours"] = min(USAGE_LOOKBACK_HOURS, 168)
                                item["model_id"] = b["model_id"]
                                item["minutes_at_limit"] = b["minutes_at_limit"]
                                item["throttles"] = b["throttles"]
                            if source == "" and quota_code in rate_quotas:
                                item["usage_note"] = "rate_quota"
                                item["usage_period_seconds"] = to_decimal(rate_quotas[quota_code])
                            if peak is not None or source in ("api", "bedrock"):
                                usage_rows.append((item, spec, peak))
                            else:
                                static_rows.append((item, spec, peak))

                        static_hash = service_content_hash([r[0] for r in static_rows])
                        stored_entry = str(stored_hashes.get(svc_code) or "")
                        stored_hash, _, stored_epoch = stored_entry.partition("|")
                        rewrite_after = QUOTA_REWRITE_DAYS * 86400 + rewrite_jitter(account_id, region, svc_code)
                        try:
                            rewritten_at = int(stored_epoch)
                        except ValueError:
                            rewritten_at = 0
                        rewrite_due = now_ts - rewritten_at >= rewrite_after
                        skip_static = bool(static_rows) and stored_hash == static_hash and not rewrite_due
                        new_hashes[svc_code] = (
                            f"{static_hash}|{rewritten_at}" if stored_hash and not rewrite_due
                            else f"{static_hash}|{now_ts}"
                        )

                        needed = [r[0]["sk"] for r in usage_rows]
                        if not skip_static:
                            needed += [r[0]["sk"] for r in static_rows]
                        if needed:
                            try:
                                previous = load_previous(dynamodb, account_id, region, sorted(needed))
                            except Exception as prev_exc:
                                # Writing without the previous record would wipe
                                # the history and re-send alerts: retry instead.
                                svc_metric_failed = True
                                retry_services.append(svc_code)
                                failed_services.append(f"{svc_code}: reading stored records failed")
                                region_errors.append(
                                    f"Reading previous records failed for {svc_code} in {region}: {prev_exc}"
                                )
                                new_hashes.pop(svc_code, None)
                                peaks = None

                    if peaks is not None:
                        for item, spec, peak in usage_rows + ([] if skip_static else static_rows):
                            prev_row = previous.get(item["sk"])
                            if item.get("usage_note") == "rate_quota":
                                # History from older versions compared hourly
                                # totals with a per-period limit: drop it.
                                prev_row = None
                            prev_row = reset_on_method_change(item, prev_row)
                            alert_level = apply_insights(
                                item, spec, peak, prev_row, today,
                            )
                            alert_level = apply_throttles(item, alert_level)
                            apply_storage_keys(item, now)
                            items_to_write.append(item)
                            if alert_level:
                                pending_alerts.append(item)

                    cw_duration_ms = int((time.time() - cw_start) * 1000)

                    # Batched DynamoDB writes — filter out collector-induced throttle records
                    ddb_start = time.time()
                    throttle_filtered = 0

                    def _noise(row: dict) -> bool:
                        # Skip "Throttle rate for ..." quotas from
                        # servicequotas service — these are collector-induced noise
                        return (row.get("service_code") == "servicequotas"
                                and "throttle rate" in row.get("quota_name", "").lower())

                    if peaks is not None and skip_static:
                        for item, _, _ in static_rows:
                            if _noise(item):
                                throttle_filtered += 1
                                continue
                            quotas_unchanged += 1
                            static_skipped += 1
                            region_count += 1
                            svc_quota_count += 1
                            written_keys.add((item["service_code"], item["sk"].split("#", 1)[1]))
                            if item.get("usage_window_hours"):
                                quotas_without_data += 1
                            level_counts["no_data"] += 1
                    with quotas_table.batch_writer() as batch:
                        for item in items_to_write:
                            if _noise(item):
                                throttle_filtered += 1
                                continue
                            if row_unchanged(item, previous.get(item["sk"]), now, rewrite_after):
                                quotas_unchanged += 1
                            else:
                                batch.put_item(Item=item)
                            region_count += 1
                            svc_quota_count += 1
                            written_keys.add((item["service_code"], item["quota_key"].split("#")[1]))
                            if item.get("usage_window_hours") and item.get("level") == "unknown":
                                quotas_without_data += 1
                            level_counts[_bucket(item.get("level", ""))] += 1
                            if item.get("utilization_pct") is not None:
                                top_rows.append(_top_row(item))
                                if len(top_rows) > 4 * SUMMARY_TOP:
                                    top_rows = _top(top_rows)
                    ddb_duration_ms = int((time.time() - ddb_start) * 1000)
                    # A service with any failed metric lookup
                    # is not counted as succeeded.
                    if not svc_metric_failed:
                        services_succeeded += 1

                    svc_duration_ms = int((time.time() - svc_start) * 1000)

                    # Log per-service timing
                    if svc_duration_ms > 10000:  # Log slow services (>10s)
                        logger.info(
                            "account_id=%s region=%s service=%s quotas=%d "
                            "throttle_filtered=%d duration_ms=%d list_duration_ms=%d "
                            "cw_duration_ms=%d ddb_duration_ms=%d",
                            account_id, region, svc_code, svc_quota_count,
                            throttle_filtered, svc_duration_ms, list_duration_ms,
                            cw_duration_ms, ddb_duration_ms,
                        )

                except Exception as exc:
                    error_code = _error_code(exc) if isinstance(exc, ClientError) else ""
                    # A service the account simply doesn't support is
                    # not an error — count it and move on.
                    if error_code == "NoSuchResourceException":
                        services_unsupported += 1
                        continue
                    kind = classify_error(exc)
                    if kind == "unknown":
                        raise
                    label = _failure_label(exc)
                    failed_services.append(f"{svc_code}: {label}")
                    if label == "AccessDenied":
                        services_access_denied += 1
                        region_errors.append(f"Access denied listing {svc_code} quotas in {region}")
                    elif label == "throttled":
                        # Throttling survived the bounded per-service retry above.
                        region_errors.append(
                            f"Throttling exhausted for {svc_code} in {region} "
                            f"after {SERVICE_API_ATTEMPTS} attempts"
                        )
                    else:
                        region_errors.append(f"Error listing quotas for {svc_code} in {region}: {exc}")
                    if kind == "transient":
                        retry_services.append(svc_code)

        except Exception as exc:
            failed_services.append(f"all services: {_error_code(exc) or type(exc).__name__}")
            region_errors.append(
                f"Error collecting quotas for {account_id} in {region}: {exc}"
            )
            raise_after = raise_after or exc

        # One Outbox alert per job; the quotas are marked alerted
        # only once the item was written, so a failure is retried next run.
        # The first collection of a pair (no stored coverage) is a silent
        # baseline: the quotas are marked and one summary item is queued.
        alerted_count = 0
        first_run = isinstance(stored_row, dict) and not stored_row.get("coverage_updated_at")
        mark = False
        if first_run and raise_after is None and QUOTA_ALERTS_ENABLED and services is None:
            levels = [a["level"] for a in pending_alerts]
            enqueue_outbox("baseline", account_id, region,
                           "critical" if "critical" in levels else ("warning" if levels else "ok"),
                           {"topic": "alerts", "critical": levels.count("critical"),
                            "warning": levels.count("warning")})
            mark = bool(pending_alerts)
        elif (pending_alerts and raise_after is None
                and publish_quota_alerts(account_id, region, pending_alerts)):
            # pending_alerts hold only rows collected in full by this job, so
            # they alert even when other services go to a follow-up.
            mark = True
        if mark:
            for item in pending_alerts:
                try:
                    quotas_table.update_item(
                        Key={"pk": item["pk"], "sk": item["sk"]},
                        UpdateExpression="SET alerted_level = :l",
                        ExpressionAttributeValues={":l": item["level"]},
                        ConditionExpression="attribute_exists(pk)",
                    )
                    alerted_count += 1
                except Exception:
                    logger.warning("Could not mark %s alerted", item["quota_key"], exc_info=True)
        if pending_alerts:
            logger.info(
                "account_id=%s region=%s quota_alerts_pending=%d quota_alerts_marked=%d baseline=%s",
                account_id, region, len(pending_alerts), alerted_count, first_run,
            )

        assessed = False
        if assess and raise_after is None and not region_failed and cw_client is not None:
            assessed = run_assessment(
                account_id, cw_client, assessment_quotas, failed_services,
                str(stored_row.get("am_status") or ""), str(stored_row.get("am_mode") or ""), now,
            )

        region_duration_ms = int((time.time() - region_start) * 1000)

        # Coverage for the dashboard (what was scanned, what was not).
        discovered = set(region_services)
        missing_key = sorted(
            label for (svc, code), label in KEY_QUOTAS.items()
            if svc in discovered and (svc, code) not in written_keys
        )
        coverage = {
            "coverage_updated_at": now,
            "coverage_services_discovered": len(region_services),
            "coverage_services_succeeded": services_succeeded,
            "coverage_services_unsupported": services_unsupported,
            "coverage_services_access_denied": services_access_denied,
            "coverage_services_throttled": services_throttled,
            "coverage_quotas_collected": region_count,
            "coverage_quotas_unchanged": quotas_unchanged,
            "coverage_quotas_with_usage_metric": metrics_checked,
            "coverage_quotas_with_data": metrics_with_data,
            "coverage_quotas_without_data": quotas_without_data,
            "coverage_errors": len(region_errors),
            "coverage_first_error": (region_errors[0][:300] if region_errors else ""),
            "coverage_missing_key_quotas": missing_key,
            "coverage_window_hours": USAGE_LOOKBACK_HOURS,
            "coverage_needs_role_update": sorted(
                counter.needs_role_update | (usage_reader.needs_role_update if usage_reader else set())),
            "coverage_metrics_requested": usage_reader.metrics_requested if usage_reader else 0,
            "coverage_failed_services": failed_services[:FAILED_SERVICES_KEPT],
            "coverage_failed_services_total": len(failed_services),
            "coverage_bedrock_models": bedrock_models,
            "coverage_bedrock_unmatched_models": sorted(bedrock_unmatched),
            "coverage_bedrock_error": bedrock_error,
        }
        if assessed:
            coverage["coverage_assessed_at"] = now
        if new_hashes or stored_hashes:
            hashes = dict(stored_hashes) if services is not None else {
                k: v for k, v in stored_hashes.items() if k in discovered}
            hashes.update(new_hashes)
            coverage["coverage_service_hashes"] = hashes
        if services is not None and stored_row is not None:
            merge_followup_coverage(coverage, stored_row, region_services)
        if region_failed:
            coverage["coverage_status"] = "failed"
        elif coverage["coverage_failed_services_total"] or coverage["coverage_missing_key_quotas"] \
                or raise_after is not None:
            coverage["coverage_status"] = "incomplete"
        else:
            coverage["coverage_status"] = "complete"

        # One follow-up for the transiently failed services.
        followup_delay = None
        if raise_after is None and retry_services:
            followup_delay = send_followup(account_id, region, job_id, retry_services, attempt)
            if followup_delay is not None:
                followups.append({"region": region, "services": sorted(set(retry_services))})

        remove: list[str] = []
        if raise_after is None:
            # The job is acknowledged: mark it done (redelivery is a duplicate)
            # and complete for the rolling dispatcher.
            if job_id:
                coverage["coverage_job_id"] = job_id
            coverage["last_completed_at"] = now
            if followup_delay is not None:
                coverage["in_flight_until"] = int(time.time()) + followup_delay + 1000
            else:
                remove.append("in_flight_until")
        update_expression = "SET " + ", ".join(f"{k} = :{k}" for k in coverage)
        if remove:
            update_expression += " REMOVE " + ", ".join(remove)
        try:
            dynamodb.Table(DYNAMO_TABLE_REGION_CONFIG).update_item(
                Key={"account_id": account_id, "region": region},
                UpdateExpression=update_expression,
                ExpressionAttributeValues={f":{k}": v for k, v in coverage.items()},
                # Never create a row for a region that was removed meanwhile.
                ConditionExpression="attribute_exists(account_id)",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                logger.warning("Could not record coverage for %s %s", account_id, region, exc_info=True)
        except Exception:
            logger.warning("Could not record coverage for %s %s", account_id, region, exc_info=True)

        if raise_after is None:
            write_summaries(
                account_id, region, counts=level_counts, top=_top(top_rows),
                services_total=coverage["coverage_services_discovered"],
                services_ok=coverage["coverage_services_succeeded"],
                failed_services=(failed_services if services is None else
                                 coverage["coverage_failed_services"]),
                coverage_status=coverage["coverage_status"], now_iso=now,
                merge=services is not None,
            )

        # Log per-region summary (per-service outcome counts
        # make a partial refresh visible even when the invocation completes).
        logger.info(
            "account_id=%s region=%s records=%d errors=%d duration_ms=%d "
            "metrics_checked=%d metrics_with_data=%d metric_errors=%d "
            "cw_workers=%d services_discovered=%d services_succeeded=%d "
            "services_unsupported=%d services_access_denied=%d "
            "services_throttled=%d metrics_requested=%d cloudwatch_api=%s",
            account_id, region, region_count, len(region_errors),
            region_duration_ms, metrics_checked, metrics_with_data,
            metric_errors, CW_WORKERS, len(region_services), services_succeeded,
            services_unsupported, services_access_denied, services_throttled,
            usage_reader.metrics_requested if usage_reader else 0,
            ("GetMetricStatistics" if usage_reader and usage_reader.use_statistics else "GetMetricData"),
        )

        total_count += region_count
        all_errors.extend(region_errors)

    # Permanent and transient failures are in the coverage (the
    # transient ones in a follow-up); an unclassified failure still raises so
    # SQS retries the whole job.
    if raise_after is not None:
        raise RuntimeError(
            "Quota collection incomplete: "
            f"account={account_id}, errors={len(all_errors)}, "
            f"first_error={all_errors[0] if all_errors else raise_after}"
        ) from raise_after

    return {
        "records_collected": total_count,
        "errors": all_errors,
        "regions_processed": len(regions),
        "followups": followups,
    }


def _service_of(entry: Any) -> str:
    return str(entry).split(":", 1)[0].strip()


_ADDITIVE_COVERAGE = (
    "coverage_services_succeeded", "coverage_services_unsupported",
    "coverage_quotas_collected", "coverage_quotas_unchanged",
    "coverage_quotas_with_usage_metric", "coverage_quotas_with_data",
    "coverage_quotas_without_data", "coverage_metrics_requested",
)


def merge_followup_coverage(coverage: dict, stored: dict, retried: list[str]) -> dict:
    """Merge a follow-up job's coverage into the stored row.

    The retried services' old failure entries and missing key quotas are
    replaced by this run's; counters add up; discovery stays as stored.
    """
    retried_set = set(retried)

    def _int(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    old_failed = [str(e) for e in (stored.get("coverage_failed_services") or [])]
    kept_failed = [e for e in old_failed if _service_of(e) not in retried_set]
    removed = len(old_failed) - len(kept_failed)
    removed_throttled = sum(1 for e in old_failed
                            if _service_of(e) in retried_set and e.endswith(": throttled"))
    removed_denied = sum(1 for e in old_failed
                         if _service_of(e) in retried_set and e.endswith(": AccessDenied"))
    new_failed = list(coverage["coverage_failed_services"])
    total = max(0, _int(stored.get("coverage_failed_services_total")) - removed) + \
        coverage["coverage_failed_services_total"]
    coverage["coverage_failed_services"] = (kept_failed + new_failed)[:FAILED_SERVICES_KEPT]
    coverage["coverage_failed_services_total"] = total
    retried_labels = {label for (svc, _), label in KEY_QUOTAS.items() if svc in retried_set}
    kept_missing = [m for m in (stored.get("coverage_missing_key_quotas") or [])
                    if m not in retried_labels]
    coverage["coverage_missing_key_quotas"] = sorted(set(kept_missing) | set(coverage["coverage_missing_key_quotas"]))
    for key in _ADDITIVE_COVERAGE:
        coverage[key] = _int(stored.get(key)) + _int(coverage.get(key))
    coverage["coverage_services_discovered"] = _int(stored.get("coverage_services_discovered")) \
        or coverage["coverage_services_discovered"]
    coverage["coverage_services_throttled"] = max(
        0, _int(stored.get("coverage_services_throttled")) - removed_throttled) + coverage["coverage_services_throttled"]
    coverage["coverage_services_access_denied"] = max(
        0, _int(stored.get("coverage_services_access_denied")) - removed_denied) + \
        coverage["coverage_services_access_denied"]
    coverage["coverage_errors"] = total
    if not coverage["coverage_first_error"] and kept_failed:
        coverage["coverage_first_error"] = kept_failed[0][:300]
    return coverage


def send_followup(account_id: str, region: str, job_id: str, services: list[str], attempt: int) -> int | None:
    """Queue one follow-up job for *services*; returns its delay, or None.

    At most FOLLOWUP_MAX_ATTEMPTS follow-ups per job; after that the
    coverage stays incomplete until the next dispatch.
    """
    n = int(attempt or 0) + 1
    if n > FOLLOWUP_MAX_ATTEMPTS:
        logger.warning("QW_FOLLOWUP_EXHAUSTED account_id=%s region=%s services=%d",
                       account_id, region, len(services))
        return None
    if not QUEUE_URL:
        logger.warning("QUEUE_URL is not set; no follow-up for %s %s", account_id, region)
        return None
    base = str(job_id or f"{now_epoch()}").split("#f", 1)[0]
    delay = min(900, 120 * n)
    body = {"account_id": account_id, "region": region, "job_id": f"{base}#f{n}",
            "services": sorted(set(services)), "attempt": n}
    try:
        boto3.client("sqs", region_name=AWS_REGION).send_message(
            QueueUrl=QUEUE_URL, MessageBody=json.dumps(body), DelaySeconds=delay,
        )
    except Exception:
        logger.warning("QW_FOLLOWUP_SEND_FAILED account_id=%s region=%s", account_id, region, exc_info=True)
        return None
    logger.info("QW_FOLLOWUP account_id=%s region=%s attempt=%d services=%d delay=%d",
                account_id, region, n, len(body["services"]), delay)
    return delay


def now_epoch() -> int:
    return int(time.time())


# ---------------------------------------------------------------------------
# Lambda Entry Point
# ---------------------------------------------------------------------------

REGION_ROW_PROJECTION = (
    "coverage_job_id", "coverage_updated_at", "coverage_service_hashes",
    "coverage_failed_services", "coverage_failed_services_total",
    "coverage_missing_key_quotas", "coverage_assessed_at", "am_status", "am_mode",
) + tuple(k for k in _ADDITIVE_COVERAGE) + (
    "coverage_services_discovered", "coverage_services_throttled", "coverage_services_access_denied",
)


def read_region_row(account_id: str, region: str) -> dict | None:
    """The stored RegionConfig row (projected), {} when absent, None on a read failure."""
    try:
        from boto3.dynamodb.conditions import Key
        table = boto3.resource("dynamodb", region_name=AWS_REGION).Table(DYNAMO_TABLE_REGION_CONFIG)
        names = {f"#a{i}": n for i, n in enumerate(REGION_ROW_PROJECTION)}
        items = table.query(
            KeyConditionExpression=Key("account_id").eq(account_id) & Key("region").eq(region),
            ProjectionExpression=", ".join(names),
            ExpressionAttributeNames=names,
        ).get("Items", [])
        if not isinstance(items, list):
            return None
        return dict(items[0]) if items and isinstance(items[0], dict) else {}
    except Exception:
        logger.warning("Could not read the region row for %s %s", account_id, region, exc_info=True)
        return None


def job_already_done(account_id: str, region: str, job_id: str, row: Any = _UNSET) -> bool:
    """True when this exact job already completed.

    The coverage write at the end of an acknowledged job stores
    ``coverage_job_id``; a redelivered SQS copy of a finished job is
    acknowledged without collecting again. *row* is the ``read_region_row``
    result (read here when not passed); a failed read returns False.
    """
    if not job_id:
        return False
    if row is _UNSET:
        row = read_region_row(account_id, region)
    return bool(row) and row.get("coverage_job_id") == job_id


def handler(event: dict, context: Any) -> dict:
    """SQS-triggered Lambda handler for quota collection.

    Processes a single account+region quota collection. Parses the SQS message
    which contains account_id and region, assumes the customer role, and collects
    quota utilization data for that single region.

    The message must carry one region that is in REGION_ALLOWLIST;
    otherwise the job fails before any credentials are acquired.

    Args:
        event: SQS event with Records[0].body containing JSON message.
        context: Lambda context object.

    Returns:
        dict with statusCode, account_id, region, records_collected, duration_ms.

    Raises:
        Exception: On any unrecoverable error (causes SQS retry).
    """
    start_time = time.time()
    account_id = "unknown"
    region = "unknown"

    try:
        # Parse SQS message
        record = event["Records"][0]
        body = json.loads(record["body"])
        account_id = body["account_id"]
        region = body.get("region")

        # The account registry is authoritative (the SQS
        # "credential_source" hint is advisory only). Fail-closed: an
        # account that is not active in the registry is never collected.
        # A job for an account that is not (or no longer) active is
        # acknowledged, not retried: retries can't make it collectable, and
        # jobs still queued after a bulk removal or pause must not fill the
        # DLQ. A registry read error still raises (SQS retries it).
        if not _is_direct(account_id):
            logger.warning(
                "QW_JOB_DROPPED: account_id=%s region=%s is not active in the "
                "account registry; job acknowledged", account_id, region,
            )
            _emit_metric("QuotaCollectionDropped", account_id)
            return {"statusCode": 200, "account_id": account_id, "region": region,
                    "skipped": "not_registered", "records_collected": 0}
        # Every job needs one explicit region that is in the
        # (fail-closed) region allowlist, checked before any credentials are
        # acquired. The legacy region-less "collect everything" message is no
        # longer accepted, and an empty allowlist processes nothing (as the
        # CFN parameter description states).
        if not region:
            raise RuntimeError(
                f"Job for account {account_id} has no region; region-less "
                "messages are not accepted"
            )
        if region not in REGION_ALLOWLIST:
            raise RuntimeError(f"Region {region} is not in REGION_ALLOWLIST")

        job_id = str(body.get("job_id", "") or "")
        followup_services = body.get("services")
        if followup_services is not None and not (
                isinstance(followup_services, list) and all(isinstance(x, str) for x in followup_services)):
            raise RuntimeError(f"Job for account {account_id} has an invalid services list")
        try:
            attempt = max(0, int(body.get("attempt", 0) or 0))
        except (TypeError, ValueError):
            attempt = 0
        region_row = read_region_row(account_id, region)
        if job_already_done(account_id, region, job_id, region_row):
            logger.info(
                "QW_JOB_DUPLICATE: job %s for account %s region %s already completed; acknowledged",
                job_id, account_id, region,
            )
            return {"statusCode": 200, "account_id": account_id, "region": region,
                    "skipped": "duplicate", "records_collected": 0}
        logger.info(
            "Starting quota collection for account %s region %s (source=%s)",
            account_id, region or "ALL", "direct",
        )

        # Steps 1-2: assume the customer role (mandatory ExternalId).
        customer_session = get_direct_session(account_id)

        # Step 3: exactly one region per invocation (validated above).
        regions = [region]

        logger.info(
            "Account %s: collecting from %d regions: %s",
            account_id, len(regions), regions,
        )

        # Step 4: Collect quotas (single region in fan-out mode)
        result = collect_account_quotas(
            customer_session, account_id, regions, job_id=job_id,
            region_row=region_row, services=followup_services, attempt=attempt,
        )

        duration_ms = int((time.time() - start_time) * 1000)

        # Log success
        logger.info(
            "Quota collection complete: account_id=%s region=%s "
            "records_collected=%d regions_processed=%d duration_ms=%d",
            account_id,
            region or "ALL",
            result["records_collected"],
            result["regions_processed"],
            duration_ms,
        )

        # Emit success metric
        _emit_metric("QuotaCollectionSuccess", account_id)

        return {
            "statusCode": 200,
            "account_id": account_id,
            "region": region or "ALL",
            "records_collected": result["records_collected"],
            "regions_processed": result["regions_processed"],
            "duration_ms": duration_ms,
        }

    except AccessMissingError as exc:
        # Acknowledge instead of retrying for hours
        # into the DLQ. Nothing was written; the scheduler shows the account
        # as "access missing" and pauses its dispatch.
        logger.error(
            "QW_ACCESS_MISSING: account_id=%s region=%s: %s", account_id, region, exc,
        )
        _emit_metric("QuotaCollectionAccessMissing", account_id)
        return {"statusCode": 200, "account_id": account_id, "region": region,
                "skipped": "access_missing", "records_collected": 0}
    except Exception as exc:
        duration_ms = int((time.time() - start_time) * 1000)

        # Log failure with stack trace
        logger.error(
            "Quota collection failed: account_id=%s region=%s error=%s "
            "duration_ms=%d\n%s",
            account_id,
            region or "ALL",
            str(exc),
            duration_ms,
            traceback.format_exc(),
        )

        # Emit error metric
        _emit_metric("QuotaCollectionError", account_id)

        # Re-raise so SQS retries the message
        raise
