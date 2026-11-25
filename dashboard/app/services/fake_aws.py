"""Fake AWS clients for synthetic load-test stacks.

A load test needs hundreds or thousands of monitored accounts without
creating them. With ``QW_FAKE_AWS=1`` the scheduler and the collector use
:class:`FakeSession` instead of ``sts:AssumeRole``, and the fake clients
return deterministic Service Quotas, CloudWatch, Health, EC2, Support, IAM,
Cost Explorer and Config data, with injected latency, throttling and
access-denied faults.

Guard (fail closed): a fake session is created only when ALL of these hold:

- ``QW_FAKE_AWS`` is exactly ``"1"``;
- the stack name contains ``"load"``;
- every account ID matches ``^9000000\\d{5}$`` (a range no real account
  uses in this project's tests and docs).

Otherwise :func:`assert_allowed` raises ``RuntimeError("QW_FAKE_AWS_REFUSED
...")`` and the caller stops; it never falls back to real STS.

This file has no package imports, so the same file ships in
``dashboard/app/services`` and ``deploy/lambda/quota_collector`` (a test
keeps them identical). The Lambda imports it only when ``QW_FAKE_AWS=1``.

Knobs (environment):
    QW_FAKE_SERVICES            services per region (300)
    QW_FAKE_QUOTAS_PER_SERVICE  quotas per service (37)
    QW_FAKE_LATENCY_MS          mean latency per call, +/-50 % jitter (0)
    QW_FAKE_THROTTLE_PCT        % of SDK attempts throttled (2); the caller sees the
                                error only when every attempt of its retry config is
                                throttled
    QW_FAKE_DENY_SERVICE_PCT    % of (account, region) pairs with one denied service (1)
    QW_FAKE_DENY_REGION_PCT     % of (account, region) denied (0.5)
    QW_FAKE_HEALTH_PCT          % of (account, region) with a Health event (5)
    QW_FAKE_AWS_FIXTURE         optional JSON file: {"services": [{"code",
                                "name", "quotas": [{"code", "name", "value",
                                "usage"}]}]} used instead of generated data
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

SYNTHETIC_ACCOUNT = re.compile(r"^9000000\d{5}$")
REFUSED = "QW_FAKE_AWS_REFUSED"
_PAGE = 100
# Automatic Management state per (account, region), kept for the life of the
# process, so a started AM stays enabled on the next cycle as it would in a
# real account.
_AM_STATE: dict[tuple[str, str], str] = {}
_AM_LOCK = threading.Lock()
# Attempts of a client created without a retry config (botocore standard mode).
_SDK_ATTEMPTS = 3


def sleep(seconds: float) -> None:
    """Latency and SDK back-off waits (a local harness may replace it)."""
    time.sleep(seconds)


def fake_aws_requested() -> bool:
    return os.environ.get("QW_FAKE_AWS") == "1"


def fake_aws_allowed(account_ids: Iterable[str], stack_name: str) -> bool:
    """True only for QW_FAKE_AWS=1, a 'load' stack and synthetic account IDs."""
    if not fake_aws_requested():
        return False
    if "load" not in str(stack_name or ""):
        return False
    return all(SYNTHETIC_ACCOUNT.fullmatch(str(a)) for a in account_ids)


def assert_allowed(account_ids: Iterable[str], stack_name: str) -> None:
    ids = list(account_ids)
    if not fake_aws_allowed(ids, stack_name):
        raise RuntimeError(
            f"{REFUSED}: fake AWS needs QW_FAKE_AWS=1, a stack name containing "
            "'load' and only synthetic account IDs (9000000xxxxx)"
        )


def _num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def _hash_pct(*parts: Any) -> float:
    """Deterministic value in [0, 100) for the given key."""
    digest = hashlib.sha256("#".join(str(p) for p in parts).encode()).hexdigest()
    return int(digest[:8], 16) / 0xFFFFFFFF * 100


def _client_error(code: str, operation: str, message: str = "fake AWS fault"):
    try:
        from botocore.exceptions import ClientError
    except ImportError:  # pragma: no cover - botocore is always present at runtime
        class ClientError(Exception):  # type: ignore[no-redef]
            def __init__(self, response, operation_name):
                super().__init__(f"{response['Error']['Code']}: {operation_name}")
                self.response = response
                self.operation_name = operation_name
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


class _Data:
    """Deterministic services, quotas and usage for one (account, region)."""

    def __init__(self, account_id: str, region: str):
        self.account_id = account_id
        self.region = region
        # B311 reviewed: seeded test data for the fake AWS, not a secret.
        rng = random.Random(hashlib.sha256(f"{account_id}#{region}".encode()).digest())  # nosec B311
        fixture = os.environ.get("QW_FAKE_AWS_FIXTURE", "")
        self.services: list[dict] = []
        if fixture:
            with open(fixture, encoding="utf-8") as f:
                self.services = json.load(f)["services"]
        else:
            n_services = int(_num("QW_FAKE_SERVICES", 300))
            per_service = int(_num("QW_FAKE_QUOTAS_PER_SERVICE", 37))
            total = n_services * per_service
            with_usage = set(rng.sample(range(total), min(total, rng.randint(50, 200))))
            hot = int(len(with_usage) * rng.uniform(0.01, 0.03))
            hot_set = set(rng.sample(sorted(with_usage), hot)) if hot else set()
            for s in range(n_services):
                quotas = []
                for q in range(per_service):
                    idx = s * per_service + q
                    limit = float(rng.choice((5, 10, 20, 50, 100, 200, 500, 1000, 5000)))
                    usage = None
                    if idx in with_usage:
                        pct = rng.uniform(0.85, 0.99) if idx in hot_set else rng.uniform(0.0, 0.6)
                        usage = round(limit * pct, 2)
                    quotas.append({"code": f"L-{s:03d}{q:04d}", "name": f"Fake quota {q}",
                                   "value": limit, "usage": usage})
                self.services.append({"code": f"fake{s:03d}", "name": f"Fake service {s}",
                                      "quotas": quotas})
        self.usage: dict[tuple, float] = {}
        for svc in self.services:
            for q in svc["quotas"]:
                if q.get("usage") is not None:
                    self.usage[(svc["code"], q["code"])] = float(q["usage"])

    def service(self, code: str) -> dict | None:
        for s in self.services:
            if s["code"] == code:
                return s
        return None


class _FakeClient:
    """Common behaviour: latency, random throttling and paginators."""

    _throttled_ops: tuple[str, ...] = ()
    # B105 reviewed: a pagination field name, not a password.
    _token_key = "NextToken"  # nosec B105

    def __init__(self, session: "FakeSession", region: str, attempts: int = _SDK_ATTEMPTS):
        self._session = session
        self._region = region
        self._rng = session._rng
        self._attempts = max(1, attempts)

    def _call(self, operation: str) -> None:
        """Latency, then throttling the way the SDK sees it: a throttled
        attempt is retried with the SDK's back-off, and the error reaches the
        caller only when every attempt of the client's retry config is
        throttled."""
        latency = _num("QW_FAKE_LATENCY_MS", 0)
        for attempt in range(self._attempts):
            if latency > 0:
                sleep(latency / 1000.0 * self._rng.uniform(0.5, 1.5))
            if operation not in self._throttled_ops or \
                    self._rng.uniform(0, 100) >= _num("QW_FAKE_THROTTLE_PCT", 2):
                return
            if attempt + 1 < self._attempts:
                sleep(min(20.0, self._rng.uniform(0, 1) * 2 ** attempt))
        raise _client_error(self._throttle_code, operation, "Rate exceeded")

    _throttle_code = "ThrottlingException"

    def get_paginator(self, operation: str) -> "_Paginator":
        return _Paginator(getattr(self, operation), self._token_key)

    @staticmethod
    def _page(items: list, token: str | None, size: int = _PAGE) -> tuple[list, str | None]:
        start = int(token or 0)
        end = start + size
        return items[start:end], (str(end) if end < len(items) else None)


class _Paginator:
    def __init__(self, method, token_key: str):
        self._method = method
        self._token_key = token_key

    def paginate(self, **kwargs):
        token = None
        while True:
            call = dict(kwargs)
            call.pop("PaginationConfig", None)
            if token:
                call[self._token_key] = token
            page = self._method(**call)
            yield page
            token = page.get(self._token_key)
            if not token:
                return


class _ServiceQuotas(_FakeClient):
    _throttled_ops = ("ListServiceQuotas",)
    _throttle_code = "TooManyRequestsException"

    def _region_denied(self, operation: str) -> None:
        if _hash_pct("region", self._session.account_id, self._region) < _num("QW_FAKE_DENY_REGION_PCT", 0.5):
            raise _client_error("AccessDeniedException", operation)

    def list_services(self, NextToken: str | None = None, **_):
        self._call("ListServices")
        self._region_denied("ListServices")
        data = self._session.data(self._region)
        services = [{"ServiceCode": s["code"], "ServiceName": s["name"]} for s in data.services]
        page, token = self._page(services, NextToken)
        return {"Services": page, **({"NextToken": token} if token else {})}

    def _denied_service(self) -> str | None:
        """The one service denied in this (account, region), for
        QW_FAKE_DENY_SERVICE_PCT % of the pairs; None for the others."""
        acct, region = self._session.account_id, self._region
        if _hash_pct("service", acct, region) >= _num("QW_FAKE_DENY_SERVICE_PCT", 1):
            return None
        services = self._session.data(region).services
        if not services:
            return None
        return services[int(_hash_pct("which", acct, region) / 100 * len(services))]["code"]

    def list_service_quotas(self, ServiceCode: str, NextToken: str | None = None, **_):
        self._call("ListServiceQuotas")
        self._region_denied("ListServiceQuotas")
        if ServiceCode == self._denied_service():
            raise _client_error("AccessDeniedException", "ListServiceQuotas")
        svc = self._session.data(self._region).service(ServiceCode)
        if svc is None:
            raise _client_error("NoSuchResourceException", "ListServiceQuotas")
        acct, region = self._session.account_id, self._region
        quotas = []
        for q in svc["quotas"]:
            item = {
                "ServiceCode": svc["code"], "ServiceName": svc["name"],
                "QuotaArn": f"arn:aws:servicequotas:{region}:{acct}:{svc['code']}/{q['code']}",
                "QuotaCode": q["code"], "QuotaName": q["name"], "Value": q["value"],
                "Unit": "None", "Adjustable": True, "GlobalQuota": False,
            }
            if q.get("usage") is not None:
                item["UsageMetric"] = {
                    "MetricNamespace": "AWS/Usage", "MetricName": "ResourceCount",
                    "MetricDimensions": {"Service": svc["code"], "Resource": q["code"],
                                         "Type": "Resource", "Class": "None"},
                    "MetricStatisticRecommendation": "Maximum",
                }
            quotas.append(item)
        page, token = self._page(quotas, NextToken)
        return {"Quotas": page, **({"NextToken": token} if token else {})}

    def get_service_quota(self, ServiceCode: str, QuotaCode: str, **_):
        self._call("GetServiceQuota")
        for q in self.list_service_quotas(ServiceCode=ServiceCode)["Quotas"]:
            if q["QuotaCode"] == QuotaCode:
                return {"Quota": q}
        raise _client_error("NoSuchResourceException", "GetServiceQuota")

    def _am_key(self) -> tuple[str, str]:
        return (self._session.account_id, self._region)

    def get_auto_management_configuration(self, **_):
        self._call("GetAutoManagementConfiguration")
        with _AM_LOCK:
            state = _AM_STATE.get(self._am_key())
        if state is None:
            return {"OptInStatus": "NOT_OPTED_IN", "OptInType": "NotifyOnly", "ExclusionList": {}}
        return {"OptInStatus": "ENABLED", "OptInType": state, "ExclusionList": {}}

    def start_auto_management(self, OptInType: str = "NotifyOnly", **_):
        self._call("StartAutoManagement")
        with _AM_LOCK:
            _AM_STATE[self._am_key()] = OptInType
        return {}

    def stop_auto_management(self, **_):
        self._call("StopAutoManagement")
        with _AM_LOCK:
            _AM_STATE.pop(self._am_key(), None)
        return {}

    def list_requested_service_quota_change_history(self, **_):
        self._call("ListRequestedServiceQuotaChangeHistory")
        return {"RequestedQuotas": []}


class _CloudWatch(_FakeClient):
    _throttled_ops = ("GetMetricData",)
    _throttle_code = "Throttling"

    def _metrics(self) -> list[dict]:
        return [
            {"Namespace": "AWS/Usage", "MetricName": "ResourceCount",
             "Dimensions": [{"Name": "Class", "Value": "None"}, {"Name": "Resource", "Value": code},
                            {"Name": "Service", "Value": svc}, {"Name": "Type", "Value": "Resource"}]}
            for (svc, code) in sorted(self._session.data(self._region).usage)
        ]

    def list_metrics(self, Namespace: str = "", NextToken: str | None = None, **_):
        self._call("ListMetrics")
        metrics = self._metrics() if Namespace in ("", "AWS/Usage") else []
        page, token = self._page(metrics, NextToken, 500)
        return {"Metrics": page, **({"NextToken": token} if token else {})}

    def _value(self, dimensions: list[dict]) -> float | None:
        dims = {d.get("Name"): d.get("Value") for d in dimensions or []}
        return self._session.data(self._region).usage.get((dims.get("Service"), dims.get("Resource")))

    def get_metric_data(self, MetricDataQueries: list[dict], **_):
        self._call("GetMetricData")
        results = []
        for q in MetricDataQueries:
            value = self._value(q["MetricStat"]["Metric"].get("Dimensions", []))
            results.append({"Id": q["Id"], "StatusCode": "Complete",
                            "Values": [] if value is None else [value],
                            "Timestamps": [] if value is None else [datetime.now(timezone.utc)]})
        return {"MetricDataResults": results}

    def get_metric_statistics(self, Dimensions: list[dict] | None = None, Statistics=("Maximum",), **_):
        self._call("GetMetricStatistics")
        value = self._value(Dimensions or [])
        if value is None:
            return {"Datapoints": []}
        return {"Datapoints": [{s: value for s in Statistics} | {"Timestamp": datetime.now(timezone.utc)}]}


class _Health(_FakeClient):
    # B105 reviewed: a pagination field name, not a password.
    _token_key = "nextToken"  # nosec B105

    def _events(self) -> list[dict]:
        acct, region = self._session.account_id, self._region
        if _hash_pct("health", acct, region) >= _num("QW_FAKE_HEALTH_PCT", 5):
            return []
        start = datetime.now(timezone.utc) - timedelta(hours=6)
        return [{
            "arn": f"arn:aws:health:{region}::event/SERVICEQUOTAS/AWS_SERVICEQUOTAS_THRESHOLD_BREACH/fake-{acct}-{region}",
            "service": "SERVICEQUOTAS", "eventTypeCode": "AWS_SERVICEQUOTAS_THRESHOLD_BREACH",
            "eventTypeCategory": "accountNotification", "region": region,
            "startTime": start, "lastUpdatedTime": start, "statusCode": "open",
        }]

    def describe_events(self, nextToken: str | None = None, **_):
        self._call("DescribeEvents")
        return {"events": self._events()}

    def describe_event_details(self, eventArns: list[str], **_):
        self._call("DescribeEventDetails")
        events = {e["arn"]: e for e in self._events()}
        return {"successfulSet": [
            {"event": events[a], "eventDescription": {"latestDescription": "Fake quota threshold breach."}}
            for a in eventArns if a in events
        ], "failedSet": []}

    def describe_affected_entities(self, nextToken: str | None = None, **_):
        self._call("DescribeAffectedEntities")
        return {"entities": []}


class _EC2(_FakeClient):
    REGIONS = ("us-east-1", "us-east-2", "us-west-1", "us-west-2", "eu-west-1", "eu-west-2",
               "eu-central-1", "ap-southeast-1", "ap-southeast-2", "ap-northeast-1",
               "ap-south-1", "ca-central-1", "sa-east-1", "eu-north-1", "eu-west-3",
               "ap-northeast-2", "ap-northeast-3")

    def describe_regions(self, **_):
        self._call("DescribeRegions")
        return {"Regions": [{"RegionName": r, "OptInStatus": "opt-in-not-required"} for r in self.REGIONS]}

    def describe_vpcs(self, NextToken: str | None = None, **_):
        self._call("DescribeVpcs")
        n = 1 + int(_hash_pct("vpcs", self._session.account_id, self._region) // 20)
        return {"Vpcs": [{"VpcId": f"vpc-fake{i:04d}"} for i in range(n)]}


class _Support(_FakeClient):
    def describe_severity_levels(self, **_):
        self._call("DescribeSeverityLevels")
        return {"severityLevels": [{"code": c, "name": c} for c in ("low", "normal", "high", "urgent")]}


class _IAM(_FakeClient):
    def get_account_summary(self, **_):
        self._call("GetAccountSummary")
        n = int(_hash_pct("iam", self._session.account_id))
        return {"SummaryMap": {"Roles": 20 + n, "Policies": 10 + n // 2, "RolesQuota": 1000,
                               "PoliciesQuota": 1500}}


class _CostExplorer(_FakeClient):
    def get_cost_and_usage(self, **_):
        self._call("GetCostAndUsage")
        return {"ResultsByTime": [{"Groups": [], "Total": {}, "Estimated": False}]}


class _Config(_FakeClient):
    def put_evaluations(self, **_):
        self._call("PutEvaluations")
        return {"FailedEvaluations": []}


_CLIENTS = {
    "service-quotas": _ServiceQuotas, "cloudwatch": _CloudWatch, "health": _Health,
    "ec2": _EC2, "support": _Support, "iam": _IAM, "ce": _CostExplorer, "config": _Config,
}


class FakeSession:
    """Stands in for ``boto3.Session`` with credentials of a synthetic account."""

    def __init__(self, account_id: str, region: str = "us-east-1"):
        self.account_id = account_id
        self.region_name = region
        # B311 reviewed: simulated throttling in the fake AWS, not security.
        self._rng = random.Random()  # nosec B311
        self._data: dict[str, _Data] = {}

    def data(self, region: str) -> _Data:
        if region not in self._data:
            self._data[region] = _Data(self.account_id, region)
        return self._data[region]

    def client(self, service_name: str, region_name: str | None = None, config: Any = None, **_):
        cls = _CLIENTS.get(service_name)
        if cls is None:
            raise RuntimeError(f"fake AWS has no {service_name} client")
        retries = getattr(config, "retries", None) or {}
        attempts = retries.get("max_attempts") or retries.get("total_max_attempts") or _SDK_ATTEMPTS
        return cls(self, region_name or self.region_name, int(attempts))
