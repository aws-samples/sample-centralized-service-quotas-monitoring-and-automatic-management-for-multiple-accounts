"""Moto tables and synthetic data for the dashboard read paths at scale.

The tables follow the table schemas (key schemas, GSIs and
projections). The Accounts ``ByStatus`` index projects the public fields
as in 00-database.yaml (the web role may read only that index, never the
base table with the ExternalId ciphertexts: ``forbid_scan`` enforces it).
The AmRequests ``ByStatus`` index is KEYS_ONLY on purpose: code must not
rely on attributes projected there.

Account IDs are synthetic (``9000000xxxxx``). Accounts items carry a fake
``external_id_ct`` and ``role_arn`` so a leak into an API response is easy
to detect.
"""

from __future__ import annotations

import random
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import boto3

PREFIX = "qgtest-"
SECRET = "test-flask-secret"  # nosec B105 - test fixture, not a credential
REGIONS = ("us-east-1", "eu-west-1", "eu-central-1", "us-west-2")
FAKE_EXTERNAL_ID_CT = "ZmFrZS1leHRlcm5hbC1pZC1jaXBoZXJ0ZXh0"
FAKE_ROLE_NAME = "QuotaWarden-Direct-fixture"
LEVELS = ("critical", "warning", "watch", "ok")
PATH_STATUSES = ("healthy", "happy_path_in_progress", "happy_path_resolved",
                 "unhappy_path_alert", "unhappy_path_resolved")
TABLE_ENV_VARS = ("TABLE_ACCOUNTS", "TABLE_SUMMARIES", "TABLE_AM_REQUESTS", "TABLE_SESSIONS",
                  "TABLE_OUTBOX", "USAGE_INDEX_NAME")
NOW = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)

_SERVICES = (
    ("ec2", "Amazon Elastic Compute Cloud (Amazon EC2)", "L-1216C47A", "Running On-Demand Standard instances"),
    ("lambda", "AWS Lambda", "L-B99A9384", "Concurrent executions"),
    ("vpc", "Amazon Virtual Private Cloud (Amazon VPC)", "L-F678F1CE", "VPCs per Region"),
    ("ebs", "Amazon Elastic Block Store (Amazon EBS)", "L-D18FCD1D", "Storage for General Purpose SSD (gp3) volumes"),
    ("dynamodb", "Amazon DynamoDB", "L-F98FE922", "Maximum number of tables"),
    ("rds", "Amazon Relational Database Service (Amazon RDS)", "L-7B6409FD", "DB instances"),
    ("elasticloadbalancing", "Elastic Load Balancing", "L-53DA6B97", "Application Load Balancers per Region"),
    ("iam", "AWS Identity and Access Management (IAM)", "L-FE177D64", "Roles per account"),
    ("s3", "Amazon Simple Storage Service (Amazon S3)", "L-DC2B2D3D", "General purpose buckets"),
    ("sqs", "Amazon Simple Queue Service (Amazon SQS)", "L-2C1E4F5B", "Messages per queue (in flight)"),
    ("ecs", "Amazon Elastic Container Service (Amazon ECS)", "L-21C621EB", "Clusters per account"),
    ("cloudformation", "AWS CloudFormation", "L-0485CB21", "Stack count"),
)


def account_id(i: int) -> str:
    return f"9000000{i:05d}"


def level_for(pct: float) -> str:
    if pct >= 95:
        return "critical"
    if pct >= 80:
        return "warning"
    if pct >= 70:
        return "watch"
    return "ok"


def usage_sk(pct: float, aid: str, region: str, service_code: str, quota_code: str) -> str:
    """Zero-padded, inverted utilization first so ascending order = highest first."""
    inverted = max(0.0, 1000.0 - float(pct))
    return f"{inverted:07.3f}#{aid}#{region}#{service_code}#{quota_code}"


def status_for(i: int) -> str:
    if i % 20 == 19:
        return "removed"
    if i % 10 == 9:
        return "paused"
    return "active"


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------

def _gsi(name, hash_key, range_key=None, projection="ALL"):
    schema = [{"AttributeName": hash_key, "KeyType": "HASH"}]
    if range_key:
        schema.append({"AttributeName": range_key, "KeyType": "RANGE"})
    if isinstance(projection, dict):
        return {"IndexName": name, "KeySchema": schema, "Projection": projection}
    return {"IndexName": name, "KeySchema": schema, "Projection": {"ProjectionType": projection}}


def _accounts_projection() -> dict:
    from app.models.tables import TABLE_DEFINITIONS
    gsi = next(g for g in TABLE_DEFINITIONS["Accounts"]["GlobalSecondaryIndexes"] if g["IndexName"] == "ByStatus")
    return gsi["Projection"]


def _create(resource, logical, hash_key, range_key=None, gsis=(), extra_attrs=()):
    schema = [{"AttributeName": hash_key, "KeyType": "HASH"}]
    attrs = {hash_key}
    if range_key:
        schema.append({"AttributeName": range_key, "KeyType": "RANGE"})
        attrs.add(range_key)
    attrs.update(extra_attrs)
    kwargs = {
        "TableName": PREFIX + logical,
        "KeySchema": schema,
        "AttributeDefinitions": [{"AttributeName": a, "AttributeType": "S"} for a in sorted(attrs)],
        "BillingMode": "PAY_PER_REQUEST",
    }
    if gsis:
        kwargs["GlobalSecondaryIndexes"] = list(gsis)
    resource.create_table(**kwargs)


def create_tables(resource) -> None:
    """Every table the web tier reads, keyed exactly as in 00-database.yaml."""
    _create(resource, "Accounts", "account_id",
            gsis=[_gsi("ByStatus", "status", "account_id", _accounts_projection())], extra_attrs=("status",))
    _create(resource, "ServiceQuotas", "pk", "sk",
            gsis=[_gsi("UsageIndex", "usage_pk", "usage_sk"), _gsi("AccountUsageIndex", "usage_acct", "sk")],
            extra_attrs=("usage_pk", "usage_sk", "usage_acct"))
    _create(resource, "Summaries", "scope", "kind")
    _create(resource, "AmRequests", "request_id", "target",
            gsis=[_gsi("ByStatus", "status", "requested_at", "KEYS_ONLY")],
            extra_attrs=("status", "requested_at"))
    _create(resource, "Sessions", "session_id")
    _create(resource, "QuotaWardenRecords", "account_id", "quota_key",
            gsis=[_gsi("QuotasByStatus", "path_status", "last_updated")],
            extra_attrs=("path_status", "last_updated"))
    _create(resource, "QuotaWardenAccountConfig", "account_id")
    _create(resource, "QuotaWardenRegionConfig", "account_id", "region")
    _create(resource, "HealthEvents", "event_arn",
            gsis=[_gsi("EventsByAccount", "account_id", "start_time")],
            extra_attrs=("account_id", "start_time"))
    _create(resource, "QuotaWardenAssessments", "account_id", "quota_key")
    _create(resource, "AccountScope", "account_id")


# ---------------------------------------------------------------------------
# Seed
# ---------------------------------------------------------------------------

def _iso(dt: datetime) -> str:
    return dt.isoformat()


def seed(resource, accounts: int = 50, regions=REGIONS, usage_rows_per_account: int = 10,
         seed: int = 7, records_per_account: int = 2, zero_rows_per_account: int = 2) -> dict:
    """Write synthetic data; returns what was written (for assertions)."""
    rng = random.Random(seed)
    regions = tuple(regions)
    t = {name: resource.Table(PREFIX + name) for name in (
        "Accounts", "ServiceQuotas", "Summaries", "QuotaWardenRecords", "QuotaWardenAccountConfig",
        "QuotaWardenRegionConfig", "HealthEvents")}
    info = {"accounts": [], "registered": [], "usage_rows": 0, "zero_rows": 0, "records": 0,
            "health_events": 0, "quotas_by_level": {k: 0 for k in LEVELS}, "incomplete_regions": [],
            "records_by_path_status": {k: 0 for k in PATH_STATUSES}}
    accounts_by_level = {k: 0 for k in LEVELS + ("no_data",)}
    coverage = {"complete": 0, "incomplete": 0}
    writers = {k: v.batch_writer() for k, v in t.items()}
    for w in writers.values():
        w.__enter__()
    try:
        for i in range(accounts):
            aid = account_id(i)
            status = status_for(i)
            info["accounts"].append(aid)
            registered = status in ("active", "paused")
            if registered:
                info["registered"].append(aid)
            writers["Accounts"].put_item(Item={
                "account_id": aid, "name": f"Account {i:05d}", "status": status,
                "am_mode": "observe" if i % 3 else "notify_only",
                "role_arn": f"arn:aws:iam::{aid}:role/{FAKE_ROLE_NAME}",
                "external_id_ct": FAKE_EXTERNAL_ID_CT,
                "created_at": _iso(NOW - timedelta(days=30)), "updated_at": _iso(NOW - timedelta(days=1)),
            })
            writers["QuotaWardenAccountConfig"].put_item(Item={
                "account_id": aid, "customer_name": f"Customer {i % 7}", "tenant_id": f"t{i % 5}",
                "support_level": "enterprise", "access_status": "denied" if i % 33 == 32 else "ok",
                "auto_management_status": "enabled" if i % 2 else "not_enabled",
                "last_updated": _iso(NOW - timedelta(hours=i % 24)),
                "last_checked": _iso(NOW - timedelta(hours=1)),
                "region_gap_status": "gap" if i % 17 == 16 else "",
            })
            per_region = {r: {"counts": {k: 0 for k in LEVELS + ("no_data",)}, "top": []} for r in regions}
            for j in range(usage_rows_per_account):
                region = regions[j % len(regions)]
                svc, svc_name, code, qname = _SERVICES[j % len(_SERVICES)]
                code = f"{code}{j // len(_SERVICES) or ''}"
                limit = Decimal(rng.choice((10, 50, 100, 500, 1000)))
                pct = round(rng.uniform(1, 99.9), 3)
                if j == 0 and i % 4 == 0:
                    pct = round(rng.uniform(95, 99.9), 3)
                value = (limit * Decimal(str(pct)) / 100).quantize(Decimal("0.001"))
                level = level_for(pct)
                item = {
                    "pk": f"{aid}#{region}", "sk": f"{svc}#{code}", "account_id": aid, "region": region,
                    "service_code": svc, "service_name": svc_name, "quota_code": code, "quota_name": qname,
                    "value": value, "limit": limit, "utilization_pct": Decimal(str(pct)),
                    "level": level, "is_adjustable": True, "last_updated": _iso(NOW),
                    "usage_pk": level, "usage_sk": usage_sk(pct, aid, region, svc, code), "usage_acct": f"{aid}#{region}",
                }
                writers["ServiceQuotas"].put_item(Item=item)
                info["usage_rows"] += 1
                if registered:
                    info["quotas_by_level"][level] += 1
                per_region[region]["counts"][level] += 1
                per_region[region]["top"].append({
                    "service_code": svc, "quota_code": code, "quota_name": qname, "value": value,
                    "limit": limit, "utilization_pct": Decimal(str(pct)), "level": level, "breach_days": None,
                })
            for j in range(zero_rows_per_account):
                region = regions[j % len(regions)]
                writers["ServiceQuotas"].put_item(Item={
                    "pk": f"{aid}#{region}", "sk": f"zero#Z-{j:04d}", "account_id": aid, "region": region,
                    "service_code": "zero", "quota_code": f"Z-{j:04d}", "quota_name": "Unused quota",
                    "value": Decimal(0), "limit": Decimal(10), "last_updated": _iso(NOW),
                })
                info["zero_rows"] += 1
            acct_counts = {k: 0 for k in LEVELS + ("no_data",)}
            complete = 0
            for r_index, region in enumerate(regions):
                incomplete = (i * len(regions) + r_index) % 50 == 7
                cov = "incomplete" if incomplete else "complete"
                if incomplete:
                    info["incomplete_regions"].append((aid, region))
                else:
                    complete += 1
                data = per_region[region]
                data["top"].sort(key=lambda x: -float(x["utilization_pct"]))
                for k, v in data["counts"].items():
                    acct_counts[k] += v
                writers["Summaries"].put_item(Item={
                    "scope": f"acct#{aid}", "kind": f"region#{region}", "counts": data["counts"],
                    "top": data["top"][:20], "services_total": 12, "services_ok": 12 if not incomplete else 10,
                    "failed_services": ["ec2: ThrottlingException"] if incomplete else [],
                    "coverage_status": cov, "last_collected_at": _iso(NOW),
                })
                writers["QuotaWardenRegionConfig"].put_item(Item={
                    "account_id": aid, "region": region, "am_status": "enabled",
                    "coverage_updated_at": _iso(NOW), "coverage_status": cov,
                    "coverage_first_error": "ec2: ThrottlingException" if incomplete else "",
                    "coverage_services_discovered": 12, "coverage_services_succeeded": 12 if not incomplete else 10,
                    "coverage_quotas_collected": usage_rows_per_account,
                    "coverage_failed_services": ["ec2: ThrottlingException"] if incomplete else [],
                })
            worst = next((lvl for lvl in LEVELS if acct_counts[lvl] > 0), "no_data")
            writers["Summaries"].put_item(Item={
                "scope": f"acct#{aid}", "kind": "account", "counts": acct_counts, "worst_level": worst,
                "last_collected_at": _iso(NOW), "regions_complete": complete, "regions_total": len(regions),
            })
            if registered:
                accounts_by_level[worst] += 1
                coverage["complete"] += complete
                coverage["incomplete"] += len(regions) - complete
            for k in range(records_per_account):
                path_status = PATH_STATUSES[(i + k) % len(PATH_STATUSES)]
                svc, svc_name, code, qname = _SERVICES[k % len(_SERVICES)]
                region = regions[k % len(regions)]
                ts = _iso(NOW - timedelta(minutes=i * records_per_account + k))
                writers["QuotaWardenRecords"].put_item(Item={
                    "account_id": aid, "quota_key": f"{svc}#{code}#{region}", "path_status": path_status,
                    "service_name": svc_name, "service_code": svc, "quota_name": qname, "region": region,
                    "utilization_pct": Decimal("85.5"), "last_updated": ts, "last_event_time": ts,
                })
                info["records"] += 1
                if registered:
                    info["records_by_path_status"][path_status] += 1
            start = _iso(NOW - timedelta(minutes=i * 3 + 1))
            writers["HealthEvents"].put_item(Item={
                "event_arn": f"arn:aws:health:us-east-1::event/SERVICEQUOTAS/fixture-{aid}",
                "account_id": aid, "start_time": start, "type_code": "AWS_SERVICEQUOTAS_THRESHOLD_BREACH",
                "service": "SERVICEQUOTAS", "region": regions[0], "status_code": "open",
                "description": f"Quota threshold reached in {regions[0]}",
            })
            info["health_events"] += 1
    finally:
        for w in writers.values():
            w.__exit__(None, None, None)
    t["Summaries"].put_item(Item={
        "scope": "portfolio", "kind": "summary", "accounts_by_level": accounts_by_level,
        "quotas_by_level": info["quotas_by_level"], "coverage": coverage,
        "records_by_path_status": info["records_by_path_status"], "updated_at": _iso(NOW),
    })
    info["accounts_by_level"] = accounts_by_level
    info["coverage"] = coverage
    return info


# ---------------------------------------------------------------------------
# Environment, app and call accounting
# ---------------------------------------------------------------------------

@contextmanager
def scale_env(monkeypatch, regions=REGIONS):
    """Dummy AWS credentials, moto, the tables, and the app config pointed at them."""
    from moto import mock_aws
    from app.config import Config

    for key, value in {
        "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",  # nosec B105 - test fixture, not a credential
        "AWS_SECURITY_TOKEN": "testing", "AWS_SESSION_TOKEN": "testing",  # nosec B105 - test fixture, not a credential
        "AWS_DEFAULT_REGION": "us-east-1", "AWS_REGION": "us-east-1",
    }.items():
        monkeypatch.setenv(key, value)
    for key in TABLE_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(Config, "TABLE_PREFIX", PREFIX, raising=False)
    monkeypatch.setattr(Config, "REGION_ALLOWLIST", set(regions), raising=False)
    from app.services import read_cache
    read_cache.invalidate()
    with mock_aws():
        resource = boto3.resource("dynamodb", region_name="us-east-1")
        create_tables(resource)
        yield resource


def put(resource, logical: str, *items: dict) -> None:
    """Write items to one fixture table."""
    table = resource.Table(PREFIX + logical)
    for item in items:
        table.put_item(Item=item)


def register(resource, *account_ids: str, status: str = "active") -> None:
    put(resource, "Accounts", *({"account_id": a, "status": status} for a in account_ids))


@contextmanager
def seeded_model(monkeypatch, accounts: int = 3, **seed_kwargs):
    """A moto-backed read model over a small seed, for tests that only need a working read path."""
    with scale_env(monkeypatch) as resource:
        info = seed(resource, accounts=accounts, **seed_kwargs)
        model = read_model(resource)
        model.seed_info = info
        model.resource = resource
        yield model


def read_model(resource, **kwargs):
    from app.read_model import ReadModel
    kwargs.setdefault("secret", SECRET)
    kwargs.setdefault("region_allowlist", REGIONS)
    return ReadModel(resource, PREFIX, **kwargs)


def make_app(model, session_db=None, **config):
    """App with Cognito enabled, the given read model and an in-memory session store."""
    from app import create_app
    from tests.unit.test_internal_api_auth import SESSION_DB, TestConfig

    attrs = {"READ_MODEL": model, "SESSION_DB": session_db or SESSION_DB}
    attrs.update(config)
    cfg = type("ScaleTestConfig", (TestConfig,), attrs)
    return create_app(cfg)


def signed_in_client(app, email: str = "eng@example.com", groups=("QuotaWardenAdmins",), csrf: bool = True):
    """A client with a session (an Admin by default) that sends the CSRF header."""
    from tests.unit.test_internal_api_auth import sign_in
    return sign_in(app.test_client(), email=email, groups=groups, csrf=csrf)


class CallLog:
    def __init__(self):
        self.calls: list[tuple[str, int]] = []

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]

    def count(self, op: str) -> int:
        return sum(1 for o, _ in self.calls if o == op)

    @property
    def items_read(self) -> int:
        return sum(n for _, n in self.calls)


def _items_in(response) -> int:
    if not isinstance(response, dict):
        return 0
    if "Responses" in response:
        return sum(len(v) for v in response["Responses"].values())
    if "Items" in response:
        return max(len(response["Items"]), int(response.get("ScannedCount", 0) or 0))
    if "Count" in response:
        return int(response.get("ScannedCount", response["Count"]) or 0)
    return 1 if response.get("Item") else 0


@contextmanager
def count_calls():
    """Record every AWS API operation and how many items it returned."""
    from botocore.client import BaseClient
    log = CallLog()
    original = BaseClient._make_api_call

    def wrapper(self, operation_name, api_params):
        response = original(self, operation_name, api_params)
        log.calls.append((operation_name, _items_in(response)))
        return response

    with patch.object(BaseClient, "_make_api_call", wrapper):
        yield log


class ScanForbidden(AssertionError):
    pass


def _reads_accounts_base_table(operation_name: str, api_params: dict) -> bool:
    """A read the web role's NoAccountSecrets Deny refuses (03-iam.yaml)."""
    def base(name):
        return str(name or "").endswith("Accounts")
    if operation_name == "BatchGetItem":
        return any(base(t) for t in api_params.get("RequestItems", {}))
    if operation_name in ("GetItem", "Scan"):
        return base(api_params.get("TableName"))
    if operation_name == "Query":
        return base(api_params.get("TableName")) and not api_params.get("IndexName")
    return False


@contextmanager
def forbid_scan():
    """Any DynamoDB Scan (boto3, DynamoDBClient.scan or read_cache.scan) fails the
    test, and so does any read of the Accounts base table (IAM denies the web role)."""
    from botocore.client import BaseClient
    original = BaseClient._make_api_call

    def wrapper(self, operation_name, api_params):
        if operation_name == "Scan":
            raise ScanForbidden(f"Scan on {api_params.get('TableName')}")
        if _reads_accounts_base_table(operation_name, api_params):
            raise ScanForbidden(f"{operation_name} on the Accounts base table")
        return original(self, operation_name, api_params)

    def _no_scan(*_a, **_k):
        raise ScanForbidden("scan() called")

    with patch.object(BaseClient, "_make_api_call", wrapper), \
            patch("app.models.db_client.DynamoDBClient.scan", _no_scan), \
            patch("app.services.read_cache.scan", _no_scan):
        yield
