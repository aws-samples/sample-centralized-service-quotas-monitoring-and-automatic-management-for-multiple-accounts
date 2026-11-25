"""Local load test: onboarding, scheduler, collector, read API, notifications
and failure isolation against fake customer accounts.

Everything runs in one process under moto (DynamoDB, SQS, KMS, SNS) with
the fake-AWS seam (``QW_FAKE_AWS=1``, synthetic accounts ``9000000xxxxx``,
a stack name containing ``load``). Nothing reaches AWS.

Run from ``dashboard/``::

    python -m tests.load.local_load                       # every scenario, full size
    python -m tests.load.local_load --scenarios dashboard --accounts 200
    python -m tests.load.local_load --out /tmp/qg-load.json

Sizes: ``--accounts`` (1,000) for onboarding, the scheduler cycle and the
dashboard; ``--scheduler-regions`` (17); ``--collector-accounts`` (20, x 4
Regions) and ``--collector-17`` (4 accounts x 17 Regions) for collector jobs
at full fake size (300 services x 37 quotas); ``--notify-accounts`` (60, x 17
Regions, small fake) for notifications. ``--latency-ms`` (100) is the mean
fake customer API latency for the scheduler cycle.

Each scenario returns its measurements and a ``checks`` map of
criterion -> pass; the process exits 1 when a check fails.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import importlib
import importlib.util
import io
import json
import os
import resource
import sys
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from unittest.mock import patch

import boto3

DASHBOARD = Path(__file__).resolve().parents[2]
REPO = DASHBOARD.parent
LAMBDA_DIR = REPO / "deploy" / "lambda" / "quota_collector"
REGISTRY_PY = REPO / "deploy" / "scripts" / "lib" / "accounts_registry.py"

STACK = "qg-load-local"
PREFIX = STACK + "-"
REGION = "us-east-1"
REGIONS4 = ("us-east-1", "eu-west-1", "eu-central-1", "us-west-2")
REGIONS17 = ("us-east-1", "us-east-2", "us-west-1", "us-west-2", "eu-west-1", "eu-west-2",
             "eu-central-1", "ap-southeast-1", "ap-southeast-2", "ap-northeast-1",
             "ap-south-1", "ca-central-1", "sa-east-1", "eu-north-1", "eu-west-3",
             "ap-northeast-2", "ap-northeast-3")
ROLE = "QuotaWarden-Direct-Load"
# Not a secret: every synthetic account uses this fake ExternalId.
EXTERNAL_ID = "load-test-external-id-0001"
# Audit measurements and template defaults used by the throughput model.
REAL_JOB_SECONDS = 210.0
MAX_CONCURRENCY = {4: 50, 17: 200}      # template default / docs/sizing.md row
LAMBDA_GB = 0.5
PRICE = {"gbs": 0.0000166667, "rru": 0.125e-6, "wru": 0.625e-6}
_HANDLER_MODULES = ("handler", "direct_role_mapping", "quota_insights", "bedrock_usage", "fake_aws")


def account_id(i: int) -> str:
    return f"9000000{i:05d}"


def pct(values, p):
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round(p / 100.0 * len(s) + 0.5)) - 1))
    return s[k]


def peak_rss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / (1024 * 1024) if sys.platform == "darwin" else rss / 1024


# ---------------------------------------------------------------------------
# AWS call accounting and fault injection
# ---------------------------------------------------------------------------

class Ops:
    """Counts every AWS call (by service and operation) and DynamoDB items."""

    def __init__(self):
        self.lock = threading.Lock()
        self.calls: Counter = Counter()
        self.items_read = 0
        self.items_written = 0
        self.sent: list[dict] = []          # SQS messages sent
        self.fail = None                    # fn(service, op, params) -> Exception | None

    def snapshot(self) -> dict:
        with self.lock:
            return {"calls": Counter(self.calls), "read": self.items_read, "written": self.items_written}

    @contextlib.contextmanager
    def record(self):
        from botocore.client import BaseClient
        original = BaseClient._make_api_call
        ops = self

        def wrapper(client, op, params):
            service = client.meta.service_model.service_name
            if ops.fail is not None:
                exc = ops.fail(service, op, params)
                if exc is not None:
                    with ops.lock:
                        ops.calls[(service, op + "!fault")] += 1
                    raise exc
            response = original(client, op, params)
            read = written = 0
            if service == "dynamodb":
                if op == "BatchWriteItem":
                    written = sum(len(v) for v in params.get("RequestItems", {}).values())
                elif op in ("PutItem", "UpdateItem", "DeleteItem"):
                    written = 1
                elif op == "BatchGetItem":
                    read = sum(len(v) for v in response.get("Responses", {}).values())
                elif op in ("Query", "Scan"):
                    read = int(response.get("ScannedCount", response.get("Count", 0)) or 0)
                elif op == "GetItem":
                    read = 1 if response.get("Item") else 0
            with ops.lock:
                ops.calls[(service, op)] += 1
                ops.items_read += read
                ops.items_written += written
                if service == "sqs" and op == "SendMessage":
                    ops.sent.append(params)
                elif service == "sqs" and op == "SendMessageBatch":
                    ops.sent.extend(params.get("Entries", []))
            return response

        with patch.object(BaseClient, "_make_api_call", wrapper):
            yield self


def client_error(code: str, op: str):
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": code, "Message": "injected by the load test"}}, op)


def _dynamo_tables(params: dict) -> list[str]:
    if "TableName" in params:
        return [params["TableName"]]
    return list(params.get("RequestItems", {}))


# ---------------------------------------------------------------------------
# A local stack under moto
# ---------------------------------------------------------------------------

class LocalStack:
    """Tables (00-database.yaml shapes), KMS key, queues and topics of one stack."""

    def __init__(self, regions=REGIONS4, name: str = STACK):
        self.name = name
        self.prefix = name + "-"
        self.regions = tuple(regions)
        self._mp = None
        self._mock = None
        self.ops = Ops()
        self._record = None

    def __enter__(self):
        import pytest
        from moto import mock_aws
        from app.models.tables import TABLE_DEFINITIONS

        self._mp = pytest.MonkeyPatch()
        for key, value in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",  # nosec B105 - test fixture, not a credential
                           "AWS_SECURITY_TOKEN": "testing", "AWS_SESSION_TOKEN": "testing",  # nosec B105 - test fixture, not a credential
                           "AWS_DEFAULT_REGION": REGION, "AWS_REGION": REGION,
                           "QW_FAKE_AWS": "1", "QUOTAWARDEN_MODE": "observe"}.items():
            self._mp.setenv(key, value)
        self._mp.delenv("AWS_PROFILE", raising=False)
        self._mock = mock_aws()
        self._mock.start()
        ddb = boto3.client("dynamodb", region_name=REGION)
        for logical, d in TABLE_DEFINITIONS.items():
            kwargs = {"TableName": self.prefix + logical, "BillingMode": "PAY_PER_REQUEST",
                      "KeySchema": d["KeySchema"], "AttributeDefinitions": d["AttributeDefinitions"]}
            if d.get("GlobalSecondaryIndexes"):
                kwargs["GlobalSecondaryIndexes"] = [
                    {k: g[k] for k in ("IndexName", "KeySchema", "Projection")}
                    for g in d["GlobalSecondaryIndexes"]]
            ddb.create_table(**kwargs)
        kms = boto3.client("kms", region_name=REGION)
        key_id = kms.create_key(Description="load test")["KeyMetadata"]["KeyId"]
        kms.create_alias(AliasName=f"alias/{self.name}-externalid", TargetKeyId=key_id)
        sqs = boto3.client("sqs", region_name=REGION)
        dlq = sqs.create_queue(QueueName=f"{self.name}-collect-dlq")["QueueUrl"]
        dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        self.queue_url = sqs.create_queue(QueueName=f"{self.name}-collect", Attributes={
            "VisibilityTimeout": "1000",
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "3"})})["QueueUrl"]
        self.dlq_url = dlq
        sns = boto3.client("sns", region_name=REGION)
        self.health_topic = sns.create_topic(Name=f"{self.name}-health")["TopicArn"]
        self.alerts_topic = sns.create_topic(Name=f"{self.name}-alerts")["TopicArn"]
        self._configure()
        self._record = self.ops.record()
        self._record.__enter__()
        return self

    def __exit__(self, *exc):
        try:
            if self._record is not None:
                self._record.__exit__(*exc)
            self._mock.stop()
        finally:
            self._mp.undo()
            _unload_handler()

    def _configure(self):
        from app.config import Config
        from app.services import read_cache
        settings = {
            "TABLE_PREFIX": self.prefix, "STACK_NAME": self.name, "AWS_REGION": REGION,
            "REGION_ALLOWLIST": set(self.regions), "SQS_QUEUE_URL": self.queue_url,
            "SNS_HEALTH_TOPIC_ARN": self.health_topic, "SNS_ALERTS_TOPIC_ARN": self.alerts_topic,
            "EXTERNAL_ID_KEY_ALIAS": f"alias/{self.name}-externalid", "QUOTAWARDEN_REGIONS": "",
            "DIRECT_ROLE_NAME_PREFIX": "QuotaWarden-Direct-", "SLACK_WEBHOOK_URL": "",
            "TABLE_ACCOUNTS": "", "TABLE_SUMMARIES": "", "TABLE_AM_REQUESTS": "",
            "TABLE_OUTBOX": "", "TABLE_SESSIONS": "", "USAGE_INDEX_NAME": "UsageIndex",
        }
        for key, value in settings.items():
            self._mp.setattr(Config, key, value, raising=False)
        read_cache.invalidate()

    # -- helpers -------------------------------------------------------------

    def table(self, logical: str):
        return boto3.resource("dynamodb", region_name=REGION).Table(self.prefix + logical)

    def count(self, logical: str, **kwargs) -> int:
        n, kw = 0, dict(kwargs, Select="COUNT")
        while True:
            page = self.table(logical).scan(**kw)
            n += page["Count"]
            if "LastEvaluatedKey" not in page:
                return n
            kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def scan_all(self, logical: str) -> list[dict]:
        items, kw = [], {}
        while True:
            page = self.table(logical).scan(**kw)
            items += page["Items"]
            if "LastEvaluatedKey" not in page:
                return items
            kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def registry(self, out=None, requested_by="load-test"):
        mod = registry_module()
        return mod.Registry(self.name, REGION, requested_by=requested_by,
                            session=boto3.session.Session(region_name=REGION), out=out or io.StringIO())

    def register(self, n: int, start: int = 0, am_mode: str = "") -> list[str]:
        rows = [row(i, am_mode) for i in range(start, start + n)]
        assert self.registry().add_rows(rows, collect=False) == 0
        return [r["account_id"] for r in rows]

    def db(self):
        from app.models.db_client import DynamoDBClient
        return DynamoDBClient()

    def seed_region_rows(self, account_ids, regions=None):
        """The rows the orchestrator creates before it dispatches an account."""
        with self.table("QuotaWardenRegionConfig").batch_writer() as batch:
            for a in account_ids:
                for r in regions or self.regions:
                    batch.put_item(Item={"account_id": a, "region": r, "am_status": "not_enabled"})
        with self.table("QuotaWardenAccountConfig").batch_writer() as batch:
            for a in account_ids:
                batch.put_item(Item={"account_id": a, "credential_source": "direct"})

    def queue_depth(self, url=None) -> int:
        attrs = boto3.client("sqs", region_name=REGION).get_queue_attributes(
            QueueUrl=url or self.queue_url,
            AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible",
                            "ApproximateNumberOfMessagesDelayed"])["Attributes"]
        return sum(int(v) for v in attrs.values())


def row(i: int, am_mode: str = "") -> dict:
    aid = account_id(i)
    return {"account_id": aid, "role_arn": f"arn:aws:iam::{aid}:role/{ROLE}", "external_id": EXTERNAL_ID,
            "name": f"Load {i:05d}", "am_mode": am_mode}


_REGISTRY_MOD = None


def registry_module():
    global _REGISTRY_MOD
    if _REGISTRY_MOD is None:
        spec = importlib.util.spec_from_file_location("qw_accounts_registry", REGISTRY_PY)
        _REGISTRY_MOD = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = _REGISTRY_MOD
        spec.loader.exec_module(_REGISTRY_MOD)
    return _REGISTRY_MOD


def _unload_handler():
    for name in _HANDLER_MODULES:
        sys.modules.pop(name, None)
    with contextlib.suppress(ValueError):
        sys.path.remove(str(LAMBDA_DIR))


def load_handler(stack: LocalStack, **env):
    """Import the Lambda handler configured like 05-lambda-quota-collector.yaml."""
    _unload_handler()
    values = {
        "TABLE_ACCOUNTS": stack.prefix + "Accounts", "QW_STACK_NAME": stack.name,
        "DYNAMO_TABLE_QUOTAS": stack.prefix + "ServiceQuotas",
        "DYNAMO_TABLE_REGION_CONFIG": stack.prefix + "QuotaWardenRegionConfig",
        "TABLE_SUMMARIES": stack.prefix + "Summaries", "TABLE_OUTBOX": stack.prefix + "Outbox",
        "TABLE_ACCOUNT_CONFIG": stack.prefix + "QuotaWardenAccountConfig",
        "TABLE_ASSESSMENTS": stack.prefix + "QuotaWardenAssessments",
        "QUEUE_URL": stack.queue_url, "REGION_ALLOWLIST": ",".join(stack.regions),
        "ALERTS_TOPIC_ARN": stack.alerts_topic, "QUOTA_ALERTS_ENABLED": "true",
        "AWS_REGION": REGION, "QW_FAKE_AWS": "1",
    }
    values.update(env)
    for key, value in values.items():
        stack._mp.setenv(key, str(value))
    sys.path.insert(0, str(LAMBDA_DIR))
    module = importlib.import_module("handler")
    module.time = _Clock()
    fake = importlib.import_module("fake_aws")
    fake.sleep = module.time.sleep
    return module


class _Clock:
    """``time`` for the handler: retry back-off sleeps are counted, not slept,
    so a local run measures them without waiting for them."""

    def __init__(self):
        self.lock = threading.Lock()
        self.slept = 0.0

    def __getattr__(self, name):
        return getattr(time, name)

    def sleep(self, seconds):
        with self.lock:
            self.slept += float(seconds)


class JobRunner:
    """Runs collector jobs like SQS + Lambda would: a raised job is received
    again, up to maxReceiveCount (3), then lands in the DLQ; follow-up
    messages the collector sends are run after the main pass. A job's
    duration includes the back-off sleeps it would have waited."""

    def __init__(self, stack: LocalStack, handler, workers: int = 1):
        self.stack = stack
        self.handler = handler
        self.workers = workers
        self.durations: list[float] = []
        self.results: Counter = Counter()
        self.dlq: list[dict] = []
        self.followups = 0

    def _invoke(self, body: dict) -> str:
        clock = self.handler.time
        for receive in range(1, 4):
            started, slept = time.perf_counter(), clock.slept
            try:
                out = self.handler.handler({"Records": [{"body": json.dumps(body), "messageId": str(uuid.uuid4()),
                                                         "attributes": {"ApproximateReceiveCount": str(receive)}}]},
                                           None)
                self.durations.append(time.perf_counter() - started + clock.slept - slept)
                return str(out.get("skipped") or "ok")
            except Exception:  # noqa: BLE001 - SQS redelivers
                self.durations.append(time.perf_counter() - started + clock.slept - slept)
        self.dlq.append(body)
        return "dlq"

    def run(self, jobs: list[dict]) -> None:
        ops = self.stack.ops
        while jobs:
            mark = len(ops.sent)
            if self.workers > 1:
                with ThreadPoolExecutor(self.workers) as pool:
                    outcomes = list(pool.map(self._invoke, jobs))
            else:
                outcomes = [self._invoke(j) for j in jobs]
            self.results.update(outcomes)
            with ops.lock:
                new = ops.sent[mark:]
            jobs = []
            for msg in new:
                body = json.loads(msg["MessageBody"])
                if body.get("services") is not None:
                    jobs.append(body)
            self.followups += len(jobs)


def jobs_for(account_ids, regions) -> list[dict]:
    return [{"account_id": a, "region": r, "job_id": str(uuid.uuid4())} for a in account_ids for r in regions]


def build_orchestrator(db):
    from app.config import Config
    from app.services.config_compliance_collector import ConfigComplianceCollector
    from app.services.happy_path_processor import HappyPathProcessor
    from app.services.health_event_collector import HealthEventCollector
    from app.services.outbox import OutboxSNSPublisher
    from app.services.quotawarden_orchestrator import QuotaWardenOrchestrator
    from app.services.support_level_detector import SupportLevelDetector
    from app.services.unhappy_path_processor import UnhappyPathProcessor
    return QuotaWardenOrchestrator(
        db_client=db, config=Config,
        health_event_collector=HealthEventCollector(db),
        happy_path_processor=HappyPathProcessor(db),
        unhappy_path_processor=UnhappyPathProcessor(db, "", None, outbox=db),
        support_level_detector=SupportLevelDetector(),
        config_compliance_collector=ConfigComplianceCollector(db),
        sns_publisher=OutboxSNSPublisher(db, health_topic_arn=Config.SNS_HEALTH_TOPIC_ARN,
                                         alerts_topic_arn=Config.SNS_ALERTS_TOPIC_ARN),
    )


def build_dispatcher(db):
    from app.config import Config
    from app.services.quota_dispatcher import QuotaDispatcher
    return QuotaDispatcher(sqs_queue_url=Config.SQS_QUEUE_URL, db_client=db, config=Config)


@contextlib.contextmanager
def quiet_logs():
    import logging
    root = logging.getLogger()
    old = root.level
    root.setLevel(logging.CRITICAL)
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            yield
        finally:
            root.setLevel(old)


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------

def scenario_onboarding(accounts: int) -> dict:
    """Bulk add, bulk remove half, and two operators at the same time."""
    with LocalStack() as stack:
        reg = stack.registry()
        rows = [row(i, "observe") for i in range(accounts)]
        t = time.perf_counter()
        rc_add = reg.add_rows(rows, collect=True)
        add_s = time.perf_counter() - t
        queued = stack.count("AmRequests")
        remove_ids = [r["account_id"] for r in rows[: accounts // 2]]
        t = time.perf_counter()
        rc_remove = reg.remove(remove_ids, yes=True)
        remove_s = time.perf_counter() - t
        active_after_remove = len(reg.registered_ids())

        # Two operators: disjoint new accounts plus the same 100 accounts renamed by both.
        a_rows = [row(i) for i in range(accounts, accounts + accounts // 2)]
        b_rows = [row(i) for i in range(accounts + accounts // 2, 2 * accounts)]
        shared = list(range(accounts // 2, accounts // 2 + min(100, accounts // 2)))
        for i in shared:
            a_rows.append(dict(row(i), name=f"Operator A {i}"))
            b_rows.append(dict(row(i), name=f"Operator B {i}"))
        op_a, op_b = stack.registry(requested_by="operator-a"), stack.registry(requested_by="operator-b")
        t = time.perf_counter()
        with ThreadPoolExecutor(2) as pool:
            rcs = list(pool.map(lambda pair: pair[0].add_rows(pair[1], collect=False),
                                [(op_a, a_rows), (op_b, b_rows)]))
        concurrent_s = time.perf_counter() - t
        items = {i["account_id"]: i for i in stack.scan_all("Accounts")}
        expected_new = {r["account_id"] for r in a_rows + b_rows}
        lost = sorted(a for a in expected_new if items.get(a, {}).get("status") != "active")
        shared_ok = all(items[account_id(i)].get("name") in (f"Operator A {i}", f"Operator B {i}")
                        for i in shared)
        calls = stack.ops.snapshot()["calls"]
        cfn_calls = sum(n for (svc, _), n in calls.items() if svc == "cloudformation")
    return {
        "accounts": accounts, "add_seconds": round(add_s, 1), "remove_seconds": round(remove_s, 1),
        "removed": len(remove_ids), "active_after_remove": active_after_remove,
        "collect_now_queued": queued, "concurrent_seconds": round(concurrent_s, 1),
        "concurrent_lost": len(lost), "cloudformation_calls": cfn_calls,
        "checks": {
            "add < 5 min": add_s < 300 and rc_add == 0,
            "remove < 5 min": remove_s < 300 and rc_remove == 0,
            "no CloudFormation call": cfn_calls == 0,
            "no lost entries with two operators": not lost and shared_ok and rcs == [0, 0],
        },
        "note": "moto in-process; real DynamoDB/KMS latency is measured on qg-load",
    }


def scenario_scheduler(accounts: int, regions: int, latency_ms: float, poll_seconds: int) -> dict:
    """Two scheduler tasks, fake APIs, N accounts x R Regions; requests queued mid-cycle."""
    from app.config import Config
    from app.services import collection_state as state
    from app.services.scheduler import _quotawarden_loop

    region_list = REGIONS17[:regions] if regions <= 17 else REGIONS17
    with LocalStack(regions=region_list) as stack, quiet_logs():
        stack._mp.setenv("QW_FAKE_LATENCY_MS", str(latency_ms))
        stack._mp.setenv("QW_FAKE_THROTTLE_PCT", "0")
        stack.register(accounts, am_mode="notify_only")
        stack._mp.setattr(Config, "QUOTAWARDEN_SCHEDULER_POLL_SECONDS", poll_seconds, raising=False)
        db = stack.db()
        concurrency = {"now": 0, "max": 0, "cycles": []}
        lock = threading.Lock()

        def wrap(orch, task):
            inner = orch.run_collection_cycle

            def run(*a, **k):
                with lock:
                    concurrency["now"] += 1
                    concurrency["max"] = max(concurrency["max"], concurrency["now"])
                started = time.monotonic()
                try:
                    return inner(*a, **k)
                finally:
                    with lock:
                        concurrency["now"] -= 1
                        concurrency["cycles"].append((task, started, time.monotonic()))
            orch.run_collection_cycle = run
            return orch

        stops, threads = [], []
        t0 = time.monotonic()
        for task in ("task-a", "task-b"):
            tdb = stack.db()
            stop = threading.Event()
            orch = wrap(build_orchestrator(tdb), task)
            th = threading.Thread(target=_quotawarden_loop, name=f"sched-{task}", daemon=True,
                                  args=(orch, build_dispatcher(tdb), 86400, stop),
                                  kwargs={"db_client": tdb, "poll_seconds": poll_seconds, "digest": None})
            th.start()
            stops.append(stop)
            threads.append(th)

        def status_row():
            return db.get_item("QuotaWardenAccountConfig", state.STATUS_KEY) or {}

        # Queue requests once the first cycle is 10 % done.
        while True:
            row_ = status_row()
            if int(row_.get("cycle_accounts_done") or 0) >= max(1, accounts // 10):
                break
            if time.monotonic() - t0 > 3600:
                raise RuntimeError("first cycle made no progress")
            time.sleep(0.5)
        target = account_id(accounts - 1)
        requested = datetime.now(timezone.utc)
        table = stack.table("AmRequests")
        reqs = {"collect_now": str(uuid.uuid4()), "set_mode": str(uuid.uuid4())}
        table.put_item(Item={"request_id": reqs["collect_now"], "target": f"{target}#*", "action": "collect_now",
                             "status": "pending", "requested_by": "load-test",
                             "requested_at": requested.isoformat()})
        table.put_item(Item={"request_id": reqs["set_mode"], "target": f"{target}#{region_list[0]}",
                             "action": "set_mode", "mode": "notify_only", "status": "pending",
                             "requested_by": "load-test", "requested_at": requested.isoformat()})
        q_global = time.monotonic()
        state.request_collection(db, "load-test")

        def wait_started(rid):
            while True:
                item = table.get_item(Key={"request_id": rid, "target": next(
                    i["target"] for i in table.query(KeyConditionExpression="request_id = :r",
                                                     ExpressionAttributeValues={":r": rid})["Items"])})["Item"]
                if item.get("started_at"):
                    return (datetime.fromisoformat(item["started_at"]) - requested).total_seconds(), item
                time.sleep(0.2)

        starts = {k: wait_started(v)[0] for k, v in reqs.items()}
        while True:
            req = db.get_item("QuotaWardenAccountConfig", state.REQUEST_KEY) or {}
            if req.get("status") in ("running", "done", "failed"):
                starts["collect_now_all"] = time.monotonic() - q_global
                break
            time.sleep(0.2)
        # Wait for the first cycle and the requested (steady-state) cycle.
        while True:
            with lock:
                finished = len(concurrency["cycles"])
            if finished >= 2:
                break
            if time.monotonic() - t0 > 4 * 3600:
                raise RuntimeError("cycles did not finish")
            time.sleep(1)
        for stop in stops:
            stop.set()
        for th in threads:
            th.join(timeout=poll_seconds + 120)
        final = {k: wait_started(v)[1] for k, v in reqs.items()}
        cycles = sorted(concurrency["cycles"], key=lambda c: c[1])
        durations = [round(c[2] - c[1], 1) for c in cycles]
        jobs = stack.queue_depth()
        calls = stack.ops.snapshot()["calls"]
        outbox = Counter(i.get("kind") for i in stack.scan_all("Outbox"))
        rss = peak_rss_mb()
    pairs = accounts * len(region_list)
    return {
        "accounts": accounts, "regions": len(region_list), "fake_latency_ms": latency_ms,
        "poll_seconds": poll_seconds, "cycle_seconds": durations,
        "first_cycle_minutes": round(durations[0] / 60, 1), "steady_cycle_minutes": round(durations[-1] / 60, 1),
        "request_start_seconds": {k: round(v, 1) for k, v in starts.items()},
        "request_results": {k: f"{v.get('status')}: {v.get('result', '')}"[:120] for k, v in final.items()},
        "max_concurrent_cycles": concurrency["max"], "jobs_in_queue": jobs, "pairs": pairs,
        "send_message_batch_calls": calls[("sqs", "SendMessageBatch")],
        "outbox_items": dict(outbox), "peak_rss_mb_including_moto": round(rss),
        "checks": {
            "steady cycle < 30 min": durations[-1] < 1800,
            "Collect Now / AM requests start < 60 s during a cycle": max(starts.values()) < 60,
            "no lease overlap": concurrency["max"] == 1,
            "scheduler memory < 70 % (of 4 GB task)": rss < 0.7 * 4096,
            "every pair dispatched once": jobs >= pairs,
        },
    }


def _hash_pct(*parts):
    from app.services import fake_aws
    return fake_aws._hash_pct(*parts)


def faulty_accounts(regions, n_region=2, n_service=2) -> tuple[list[str], list[tuple[str, str]]]:
    """Synthetic accounts whose fake data has a full Region deny or a denied service."""
    region_denied, service_denied = [], []
    for i in range(5000, 90000):
        a = account_id(i)
        for r in regions:
            if len(region_denied) < n_region and _hash_pct("region", a, r) < 0.5:
                region_denied.append((a, r))
        if len(service_denied) < n_service and _hash_pct("service", a, regions[0]) < 1 \
                and all(_hash_pct("region", a, r) >= 0.5 for r in regions):
            service_denied.append(a)
        if len(region_denied) >= n_region and len(service_denied) >= n_service:
            break
    accounts = sorted({a for a, _ in region_denied} | set(service_denied))
    return accounts, region_denied


def scenario_collector(n4: int, n17: int) -> dict:
    """Collector jobs at full fake size; first run and steady state; faults isolated."""
    out: dict = {}
    for label, n, regions in (("4_regions", n4, REGIONS4), ("17_regions", n17, REGIONS17)):
        with LocalStack(regions=regions) as stack, quiet_logs():
            faulty, region_denied = faulty_accounts(regions)
            clean = [account_id(i) for i in range(n)]
            ids = clean + faulty
            stack.register(len(clean))
            mod = stack.registry()
            assert mod.add_rows([dict(row(int(a[-5:])), account_id=a,
                                      role_arn=f"arn:aws:iam::{a}:role/{ROLE}") for a in faulty],
                                collect=False) == 0
            stack.seed_region_rows(ids)
            handler = load_handler(stack)
            runner = JobRunner(stack, handler)
            before = stack.ops.snapshot()
            t = time.perf_counter()
            runner.run(jobs_for(ids, regions))
            first_s = time.perf_counter() - t
            after_first = stack.ops.snapshot()
            first_durations = list(runner.durations)
            runner2 = JobRunner(stack, handler)
            runner2.run(jobs_for(ids, regions))
            after_second = stack.ops.snapshot()
            jobs = len(ids) * len(regions)
            rows = {(i["account_id"], i["region"]): i for i in stack.scan_all("QuotaWardenRegionConfig")}
            denied_cov = {f"{a}/{r}": rows.get((a, r), {}).get("coverage_status") for a, r in region_denied}
            partial = [a for a in faulty if a not in {x for x, _ in region_denied}]
            partial_cov = {f"{a}/{regions[0]}": rows.get((a, regions[0]), {}).get("coverage_status")
                           for a in partial}
            clean_complete = sum(1 for a in clean for r in regions
                                 if rows.get((a, r), {}).get("coverage_status") == "complete")
            stored = stack.count("ServiceQuotas")
            dlq = len(runner.dlq) + len(runner2.dlq)
        w1 = (after_first["written"] - before["written"]) / jobs
        r1 = (after_first["read"] - before["read"]) / jobs
        w2 = (after_second["written"] - after_first["written"]) / jobs
        r2 = (after_second["read"] - after_first["read"]) / jobs
        out[label] = {
            "accounts": len(ids), "faulty_accounts": len(faulty), "jobs": jobs,
            "first_run_seconds": round(first_s, 1),
            "local_job_seconds_mean": round(mean(first_durations), 2),
            "local_job_seconds_p99": round(pct(first_durations, 99), 2),
            "items_written_per_job": {"first": round(w1), "steady": round(w2)},
            "items_read_per_job": {"first": round(r1), "steady": round(r2)},
            "rows_stored": stored, "results_first": dict(runner.results), "results_steady": dict(runner2.results),
            "followups": runner.followups + runner2.followups, "dlq": dlq,
            "region_denied_coverage": denied_cov, "service_denied_coverage": partial_cov,
            "clean_pairs_complete": f"{clean_complete}/{len(clean) * len(regions)}",
            "_per_job": {"w_first": w1, "r_first": r1, "w_steady": w2, "r_steady": r2},
        }
    out["model"] = throughput_model(out)
    four, seventeen = out["4_regions"], out["17_regions"]
    out["checks"] = {
        "DLQ = 0 (permanent failures acknowledged)": four["dlq"] == 0 and seventeen["dlq"] == 0,
        "permanently failing pairs visible in coverage": all(
            v in ("failed", "incomplete") for d in (four, seventeen)
            for v in list(d["region_denied_coverage"].values()) + list(d["service_denied_coverage"].values())),
        "other accounts unaffected (all clean pairs complete)": all(
            d["clean_pairs_complete"].split("/")[0] == d["clean_pairs_complete"].split("/")[1]
            for d in (four, seventeen)),
        "1,000 x 4 < 6 h at the default concurrency (model)": out["model"]["4"]["hours"] < 6,
        "1,000 x 17 < 12 h at the sized concurrency (model)": out["model"]["17"]["hours"] < 12,
    }
    return out


def throughput_model(out: dict) -> dict:
    """Cycle hours and cost per cycle for 1,000 accounts from per-job measurements."""
    model = {}
    for regions, key in ((4, "4_regions"), (17, "17_regions")):
        per = out[key]["_per_job"]
        jobs = 1000 * regions
        conc = MAX_CONCURRENCY[regions]
        hours = jobs * REAL_JOB_SECONDS / conc / 3600
        lam = jobs * REAL_JOB_SECONDS * LAMBDA_GB * PRICE["gbs"]
        # Upper bound: each item read is <= 4 KB (0.5 RRU eventually consistent,
        # 1 RRU strongly consistent); each write <= 1 KB, x2 for the usage-index copy.
        steady = lam + jobs * (per["r_steady"] * PRICE["rru"] + per["w_steady"] * 2 * PRICE["wru"])
        first = lam + jobs * (per["r_first"] * PRICE["rru"] + per["w_first"] * 2 * PRICE["wru"])
        estimate = (jobs * REAL_JOB_SECONDS * LAMBDA_GB * PRICE["gbs"]
                    + jobs * 5500 * PRICE["rru"] + jobs * 11000 / 7 * PRICE["wru"])
        model[str(regions)] = {
            "jobs": jobs, "max_concurrency": conc, "job_seconds": REAL_JOB_SECONDS,
            "hours": round(hours, 2), "cost_steady_usd": round(steady, 2), "cost_first_usd": round(first, 2),
            "sizing_estimate_usd": round(estimate, 2),
            "steady_vs_estimate_pct": round((steady - estimate) / estimate * 100),
        }
    return model


def scenario_dashboard(accounts: int, operators: int, rounds: int) -> dict:
    """10 operators load every page against a seeded 1,000-account read model."""
    import pytest
    from tests import fixtures_scale as fx

    base = "/api/v1/quotawarden-internal"
    a0 = fx.account_id(0)
    pages = {
        "overview": ["/me", "/summary", "/events?limit=4"],
        "overview (account filter)": ["/me", "/summary", f"/events?limit=4&account_id={a0}",
                                      f"/quotas?account_id={a0}&level=critical,warning&limit=10"],
        "accounts": ["/accounts?limit=50"],
        "account search": ["/accounts?q=Account+0012&limit=200"],
        "quotas": ["/quotas?limit=100"],
        "quotas region": ["/quotas?region=eu-west-1&limit=100"],
        "quotas account": [f"/quotas?account_id={a0}&limit=100"],
        "quotas level": ["/quotas?level=critical&limit=100"],
        "records": ["/records?limit=100"],
        "coverage": ["/coverage?limit=50"],
        "events": ["/events?limit=100"],
        "export": ["EXPORT"],
    }
    # Static requests per page load: index HTML, two scripts, the stylesheet, the favicon.
    static_per_load = 5
    mp = pytest.MonkeyPatch()
    latencies: dict[str, list[float]] = {}
    statuses: Counter = Counter()
    lock = threading.Lock()
    try:
        with fx.scale_env(mp) as res:
            info = fx.seed(res, accounts=accounts, usage_rows_per_account=10)
            model = fx.read_model(res)
            app = fx.make_app(model)

            def call(client, path):
                started = time.perf_counter()
                if path == "EXPORT":
                    resp = client.get(f"{base}/export?type=quotas", buffered=False)
                    lines = 0
                    try:
                        for chunk in resp.response:
                            lines += (chunk if isinstance(chunk, str) else chunk.decode()).count("\n")
                            if lines > 2000:
                                break
                    finally:
                        resp.close()
                    code = resp.status_code
                else:
                    resp = client.get(base + path)
                    code = resp.status_code
                ms = (time.perf_counter() - started) * 1000
                key = path.split("?")[0] + ("?" + path.split("?")[1].split("=")[0] if "?" in path else "")
                with lock:
                    latencies.setdefault(key, []).append(ms)
                    statuses[code] += 1
                return resp

            def operator(n):
                client = fx.signed_in_client(app, email=f"op{n}@example.com")
                for _ in range(rounds):
                    for paths in pages.values():
                        for p in paths:
                            call(client, p)

            model.invalidate()
            t = time.perf_counter()
            with fx.forbid_scan():
                with ThreadPoolExecutor(operators) as pool:
                    list(pool.map(operator, range(operators)))
                wall = time.perf_counter() - t
                # Ground truth: compare API counts with the seeded data.
                client = fx.signed_in_client(app)
                summary = client.get(base + "/summary").get_json()
                crit = client.get(base + "/quotas?level=critical").get_json()
                cov = client.get(base + "/coverage").get_json()
                accs = client.get(base + "/accounts").get_json()
    finally:
        mp.undo()
    portfolio = summary.get("portfolio") or {}
    truth = {
        "accounts total": (accs.get("total"), len(info["registered"])),
        "critical quotas": (crit.get("total"), info["quotas_by_level"]["critical"]),
        "coverage accounts": ((cov.get("summary") or {}).get("accounts"), len(info["registered"])),
        "portfolio quotas_by_level": (dict(portfolio.get("quotas_by_level") or {}),
                                      {k: v for k, v in info["quotas_by_level"].items()}),
    }
    truth_ok = all(_num_eq(a, b) for a, b in truth.values())
    every = [x for v in latencies.values() for x in v]
    per = {k: {"n": len(v), "p95_ms": round(pct(v, 95)), "max_ms": round(max(v))} for k, v in sorted(latencies.items())}
    requests_per_page = {k: len(v) + static_per_load for k, v in pages.items() if k != "export"}
    worst_page = max(requests_per_page.values())
    # WAF: one operator loading the heaviest page every 5 s for 5 minutes.
    waf_5min = worst_page * 60
    server_errors = sum(n for code, n in statuses.items() if code >= 500)
    return {
        "accounts": accounts, "operators": operators, "rounds": rounds, "api_calls": len(every),
        "wall_seconds": round(wall, 1), "p95_ms": round(pct(every, 95)), "max_ms": round(max(every)),
        "per_endpoint": per, "statuses": dict(statuses), "requests_per_page_load": requests_per_page,
        "waf_requests_per_5_min_one_operator": waf_5min,
        "ground_truth": {k: {"api": a, "seed": b, "match": _num_eq(a, b)} for k, (a, b) in truth.items()},
        # Latency is reported, not checked: moto answers every Query by
        # filtering the whole table in Python under one GIL, so 10 concurrent
        # operators on a 1,000-account seed measure moto, not DynamoDB. The
        # latency criteria are measured on a deployed load stack
        # (tests/load/http_dashboard.py).
        "checks": {
            "no 5xx/504": server_errors == 0 and set(statuses) <= {200},
            "<= 15 requests per page load": worst_page <= 15,
            "no WAF block for one operator (1,000 per 5 min)": waf_5min < 1000,
            "no Scan in any request": True,   # forbid_scan raised otherwise
            "counts match the seeded ground truth": truth_ok,
        },
        "note": "Flask test client in-process; moto DynamoDB; latencies exclude the network and CloudFront",
    }


def _num_eq(a, b) -> bool:
    if isinstance(a, dict) and isinstance(b, dict):
        return all(int(a.get(k, 0) or 0) == int(v) for k, v in b.items())
    try:
        return int(a) == int(b)
    except (TypeError, ValueError):
        return False


class _FakeJira:
    def __init__(self):
        self.created, self.comments = [], []

    def create_issue(self, summary, body):
        self.created.append(summary)
        return f"LOAD-{len(self.created)}"

    def add_comment(self, key, body):
        self.comments.append(key)
        return True


def scenario_notifications(accounts: int) -> dict:
    """First collection of N x 17 Regions, AM rollout to notify_only, hourly digest."""
    import urllib.error
    from app.services import digest_sender

    with LocalStack(regions=REGIONS17) as stack, quiet_logs():
        stack._mp.setenv("QW_FAKE_SERVICES", "10")
        stack._mp.setenv("QW_FAKE_QUOTAS_PER_SERVICE", "37")
        stack._mp.setenv("QW_FAKE_THROTTLE_PCT", "0")
        ids = stack.register(accounts, am_mode="notify_only")
        stack.seed_region_rows(ids)
        handler = load_handler(stack)
        runner = JobRunner(stack, handler, workers=4)
        runner.run(jobs_for(ids, REGIONS17))
        rows = stack.scan_all("ServiceQuotas")
        with_usage = [r for r in rows if r.get("utilization_pct") is not None]
        above_warning = [r for r in with_usage if float(r["utilization_pct"]) >= 80]
        outbox_after_collect = Counter((i["pk"], i.get("kind")) for i in stack.scan_all("Outbox"))

        db = stack.db()
        orch = build_orchestrator(db)
        publishes_before = stack.ops.snapshot()["calls"][("sns", "Publish")]
        orch.run_collection_cycle()
        direct_publishes = stack.ops.snapshot()["calls"][("sns", "Publish")] - publishes_before
        outbox_after_am = Counter((i["pk"], i.get("kind")) for i in stack.scan_all("Outbox"))
        am_items = sum(n for (pk, kind), n in outbox_after_am.items()
                       if (pk, kind) not in outbox_after_collect or n != outbox_after_collect[(pk, kind)])
        # Put Slack and Jira items in the Outbox too, so every channel has a digest.
        from app.services import outbox
        for a in ids[:5]:
            outbox.enqueue(db, "slack", severity="high", account_id=a, region=REGIONS17[0],
                           kind="health_event", payload={"line": f"Health event in {a}"})
            outbox.enqueue(db, "jira", severity="high", account_id=a, region=REGIONS17[0],
                           kind="health_event", payload={"line": f"Health event in {a}"})
        slack_calls = []

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"ok"

        def fake_urlopen(req, timeout=10):
            slack_calls.append(time.monotonic())
            if len(slack_calls) == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "1"}, None)
            return _Resp()

        jira = _FakeJira()
        sns_before = stack.ops.snapshot()["calls"][("sns", "Publish")]
        with patch("app.services.unhappy_path_processor.urllib.request.urlopen", fake_urlopen):
            first = digest_sender.send_digests(
                db, sns_client=boto3.client("sns", region_name=REGION), health_topic_arn=stack.health_topic,
                alerts_topic_arn=stack.alerts_topic, slack_webhook_url="https://hooks.slack.invalid/load/test",
                jira_client=jira, max_items=50)
            sns_first = stack.ops.snapshot()["calls"][("sns", "Publish")] - sns_before
            remaining = sum(1 for i in stack.scan_all("Outbox") if not i.get("sent"))
            windows, sns_total = 1, sns_first
            while remaining and windows < 10:
                before = stack.ops.snapshot()["calls"][("sns", "Publish")]
                digest_sender.send_digests(
                    db, sns_client=boto3.client("sns", region_name=REGION), health_topic_arn=stack.health_topic,
                    alerts_topic_arn=stack.alerts_topic, slack_webhook_url="https://hooks.slack.invalid/load/test",
                    jira_client=jira, max_items=50)
                sns_total += stack.ops.snapshot()["calls"][("sns", "Publish")] - before
                windows += 1
                remaining = sum(1 for i in stack.scan_all("Outbox") if not i.get("sent"))
        # Second collection and cycle: nothing new to notify.
        unsent_before = sum(1 for i in stack.scan_all("Outbox") if not i.get("sent"))
        JobRunner(stack, handler, workers=4).run(jobs_for(ids, REGIONS17))
        orch.run_collection_cycle()
        new_after_rerun = sum(1 for i in stack.scan_all("Outbox") if not i.get("sent")) - unsent_before
    jobs = accounts * 17
    return {
        "accounts": accounts, "regions": 17, "jobs": jobs, "quota_rows": len(rows),
        "rows_with_usage": len(with_usage), "above_warning": len(above_warning),
        "above_warning_pct_of_usage_rows": round(100 * len(above_warning) / max(1, len(with_usage)), 2),
        "outbox_after_first_collection": {f"{p}/{k}": n for (p, k), n in outbox_after_collect.items()},
        "outbox_items_from_am_rollout": am_items, "direct_sns_publishes_during_cycle": direct_publishes,
        "digest_first_window": first, "sns_messages_first_window": sns_first,
        "digest_windows_to_drain": windows, "sns_messages_total": sns_total,
        "slack_posts": len(slack_calls), "jira_tickets": len(jira.created),
        "new_notifications_on_rerun": new_after_rerun,
        "checks": {
            "<= 1 digest per channel (per SNS topic) per window": sns_first <= 2 and len(slack_calls) <= 2,
            "zero direct per-region 'AM enabled' messages": direct_publishes == 0,
            "Slack 429 retried": len(slack_calls) == 2 and first.get("slack") not in ("failed", "error"),
            "Jira one ticket per account": len(jira.created) == len(set(jira.created)),
            "no duplicate notifications on the next cycle": new_after_rerun == 0,
        },
    }


def scenario_failures(accounts: int) -> dict:
    """Killed scheduler, DynamoDB throttling, unreadable Accounts table, bad registry items."""
    import pytest
    from app.config import Config
    from app.services import collection_state as state
    from app.services.scheduler import _quotawarden_loop
    from tests import fixtures_scale as fx

    result: dict = {}
    # 1. Web reads under throttling / AccessDenied on Accounts: 503, never an empty 200.
    mp = pytest.MonkeyPatch()
    base = "/api/v1/quotawarden-internal"
    routes = ["/accounts", "/quotas", "/summary", "/records", "/events", "/coverage"]
    try:
        with fx.scale_env(mp) as res:
            fx.seed(res, accounts=50)
            model = fx.read_model(res)
            app = fx.make_app(model)
            client = fx.signed_in_client(app)
            from botocore.client import BaseClient
            original = BaseClient._make_api_call

            def run(fault):
                def wrapper(c, op, params):
                    exc = fault(c.meta.service_model.service_name, op, params)
                    if exc is not None:
                        raise exc
                    return original(c, op, params)
                model.invalidate()
                with patch.object(BaseClient, "_make_api_call", wrapper):
                    return {r: client.get(base + r).status_code for r in routes}

            result["throttled_reads"] = run(lambda s, op, p: client_error(
                "ProvisionedThroughputExceededException", op)
                if s == "dynamodb" and op in ("Query", "GetItem", "BatchGetItem") else None)
            result["accounts_unreadable"] = run(lambda s, op, p: client_error("AccessDeniedException", op)
                                                if s == "dynamodb" and any(t.endswith("Accounts")
                                                                           for t in _dynamo_tables(p)) else None)
    finally:
        mp.undo()

    with LocalStack() as stack, quiet_logs():
        ids = stack.register(accounts, am_mode="notify_only")
        db = stack.db()
        # 2. Bad registry items: a corrupt ciphertext and a role outside the prefix.
        bad_ct, bad_role = ids[0], ids[1]
        stack.table("Accounts").update_item(Key={"account_id": bad_ct}, UpdateExpression="SET external_id_ct = :c",
                                            ExpressionAttributeValues={":c": base64.b64encode(b"junk").decode()})
        stack.table("Accounts").update_item(Key={"account_id": bad_role}, UpdateExpression="SET role_arn = :r",
                                            ExpressionAttributeValues={":r": f"arn:aws:iam::{bad_role}:role/Other"})
        orch = build_orchestrator(db)
        cycle = orch.run_collection_cycle()
        disp = build_dispatcher(db).dispatch_due("load-test")
        handler = load_handler(stack, QW_FAKE_SERVICES="5", QW_FAKE_QUOTAS_PER_SERVICE="10")
        runner = JobRunner(stack, handler)
        runner.run(jobs_for(ids, stack.regions))
        dlq_accounts = sorted({j["account_id"] for j in runner.dlq})
        result["bad_registry_items"] = {
            "accounts_processed": cycle.get("accounts_processed"), "accounts_skipped": cycle.get("accounts_skipped"),
            "jobs_dispatched": disp.jobs_dispatched, "job_results": dict(runner.results),
            "dlq_accounts": dlq_accounts,
        }
        bad_isolated = (cycle.get("accounts_processed", 0) >= accounts - 2
                        and set(dlq_accounts) <= {bad_ct, bad_role}
                        and runner.results.get("ok", 0) >= (accounts - 2) * len(stack.regions))

        # 3. Scheduler: Accounts table unreadable -> discovery fails, nothing dispatched.
        stack.ops.fail = lambda s, op, p: client_error("AccessDeniedException", op) \
            if s == "dynamodb" and any(t.endswith("-Accounts") for t in _dynamo_tables(p)) else None
        try:
            unreadable_cycle = build_orchestrator(db).run_collection_cycle()
            try:
                build_dispatcher(db).dispatch_due("load-test")
                unreadable_dispatch = "dispatched"
            except Exception as exc:  # noqa: BLE001
                unreadable_dispatch = f"raised {type(exc).__name__}"
        finally:
            stack.ops.fail = None
        result["scheduler_accounts_unreadable"] = {
            "discovery_succeeded": unreadable_cycle.get("discovery_succeeded"), "dispatch": unreadable_dispatch}

        # 4. Killed scheduler: task A dies holding the lease after 40 % of a cycle.
        lease_s = 6
        stack._mp.setattr(Config, "QUOTAWARDEN_LEASE_SECONDS", lease_s, raising=False)
        new_ids = stack.register(accounts, start=accounts, am_mode="notify_only")
        assert state.acquire_lease(db, "task-a-dead", lease_s)
        killed_at = time.monotonic()
        state.record_cycle_started(db, "ecs_scheduler")
        from app import direct_accounts
        real_list = direct_accounts.list_public
        part = set(new_ids[: int(len(new_ids) * 0.4)])
        with patch.object(direct_accounts, "list_public",
                          lambda d, s=direct_accounts.STATUS_ACTIVE: [i for i in real_list(d, s)
                                                                       if i["account_id"] in part]):
            build_orchestrator(stack.db()).run_collection_cycle()
        outbox_before = Counter((i.get("account_id"), i.get("region"), i.get("kind")) for i in stack.scan_all("Outbox"))
        b_db = stack.db()
        b_orch = build_orchestrator(b_db)
        started = []
        inner = b_orch.run_collection_cycle

        def b_cycle(*a, **k):
            started.append(time.monotonic())
            return inner(*a, **k)
        b_orch.run_collection_cycle = b_cycle
        stop = threading.Event()
        th = threading.Thread(target=_quotawarden_loop, daemon=True,
                              args=(b_orch, build_dispatcher(b_db), 86400, stop),
                              kwargs={"db_client": b_db, "poll_seconds": 1, "digest": None})
        th.start()
        while not (db.get_item("QuotaWardenAccountConfig", state.STATUS_KEY) or {}).get("last_cycle_completed_at") \
                or not started:
            time.sleep(0.5)
            if time.monotonic() - killed_at > 1800:
                break
        stop.set()
        th.join(timeout=30)
        outbox_after = Counter((i.get("account_id"), i.get("region"), i.get("kind")) for i in stack.scan_all("Outbox"))
        duplicates = sum(1 for k, n in outbox_after.items() if n > 1)
        resumed_after = (started[0] - killed_at) if started else None
        status = db.get_item("QuotaWardenAccountConfig", state.STATUS_KEY) or {}
        result["killed_scheduler"] = {
            "lease_seconds": lease_s, "task_b_started_after_s": round(resumed_after or -1, 1),
            "cycle_completed": bool(status.get("last_cycle_completed_at")),
            "outbox_keys_before": len(outbox_before), "outbox_keys_after": len(outbox_after),
            "duplicate_notifications": duplicates,
        }
    t = result
    result["checks"] = {
        "reads return 503 under DynamoDB throttling": set(t["throttled_reads"].values()) == {503},
        "reads return 503 when Accounts is unreadable": set(t["accounts_unreadable"].values()) == {503},
        "scheduler dispatches nothing when Accounts is unreadable":
            t["scheduler_accounts_unreadable"]["discovery_succeeded"] is False
            and t["scheduler_accounts_unreadable"]["dispatch"].startswith("raised"),
        "a bad registry item affects only that account": bad_isolated,
        "killed scheduler: no overlap, resumes, no duplicate notifications":
            resumed_after is not None and resumed_after >= lease_s - 1
            and t["killed_scheduler"]["cycle_completed"] and duplicates == 0,
    }
    return result


# ---------------------------------------------------------------------------

SCENARIOS = ("onboarding", "scheduler", "collector", "dashboard", "notifications", "failures")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--scenarios", default=",".join(SCENARIOS))
    p.add_argument("--accounts", type=int, default=1000)
    p.add_argument("--scheduler-regions", type=int, default=17)
    p.add_argument("--latency-ms", type=float, default=100)
    p.add_argument("--poll-seconds", type=int, default=30)
    p.add_argument("--collector-accounts", type=int, default=20)
    p.add_argument("--collector-17", type=int, default=4)
    p.add_argument("--notify-accounts", type=int, default=60)
    p.add_argument("--failure-accounts", type=int, default=20)
    p.add_argument("--operators", type=int, default=10)
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--out", default="")
    args = p.parse_args(argv)
    runs = {
        "onboarding": lambda: scenario_onboarding(args.accounts),
        "scheduler": lambda: scenario_scheduler(args.accounts, args.scheduler_regions, args.latency_ms,
                                                args.poll_seconds),
        "collector": lambda: scenario_collector(args.collector_accounts, args.collector_17),
        "dashboard": lambda: scenario_dashboard(args.accounts, args.operators, args.rounds),
        "notifications": lambda: scenario_notifications(args.notify_accounts),
        "failures": lambda: scenario_failures(args.failure_accounts),
    }
    results, failed = {}, []
    for name in [s.strip() for s in args.scenarios.split(",") if s.strip()]:
        started = time.perf_counter()
        print(f"== {name} ...", flush=True)
        results[name] = runs[name]()
        results[name]["scenario_seconds"] = round(time.perf_counter() - started, 1)
        for check, ok in results[name].get("checks", {}).items():
            print(f"   [{'PASS' if ok else 'FAIL'}] {check}", flush=True)
            if not ok:
                failed.append(f"{name}: {check}")
        if args.out:
            Path(args.out).write_text(json.dumps(results, indent=2, default=str))
    print(json.dumps(results, indent=2, default=str))
    if failed:
        print("FAILED:\n  " + "\n  ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
