"""Test helpers: run the Lambda collector against moto tables and a fake customer.

``collector_env`` creates the tables the collector writes (ServiceQuotas with
the UsageIndex, RegionConfig, Summaries, Outbox, AccountConfig, Assessments)
from ``TABLE_DEFINITIONS`` plus the collection queue, points the handler at
them and seeds the RegionConfig row the orchestrator would create.
``fake_customer`` builds a customer session whose Service Quotas and
CloudWatch clients return the given services, quotas and usage peaks.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import boto3

from app.models.tables import TABLE_DEFINITIONS

ACCOUNT = "111111111111"
REGION = "us-east-1"
TABLES = {
    "DYNAMO_TABLE_QUOTAS": "ServiceQuotas",
    "DYNAMO_TABLE_REGION_CONFIG": "QuotaWardenRegionConfig",
    "TABLE_SUMMARIES": "Summaries",
    "TABLE_OUTBOX": "Outbox",
    "TABLE_ACCOUNT_CONFIG": "QuotaWardenAccountConfig",
    "TABLE_ASSESSMENTS": "QuotaWardenAssessments",
}


def create_tables(region: str = REGION) -> None:
    ddb = boto3.client("dynamodb", region_name=region)
    for name in TABLES.values():
        d = TABLE_DEFINITIONS[name]
        kwargs: dict[str, Any] = {
            "TableName": name, "BillingMode": "PAY_PER_REQUEST",
            "KeySchema": d["KeySchema"], "AttributeDefinitions": d["AttributeDefinitions"],
        }
        if d.get("GlobalSecondaryIndexes"):
            kwargs["GlobalSecondaryIndexes"] = [
                {"IndexName": g["IndexName"], "KeySchema": g["KeySchema"], "Projection": g["Projection"]}
                for g in d["GlobalSecondaryIndexes"]
            ]
        ddb.create_table(**kwargs)


def setup(handler, monkeypatch, *, regions=(REGION,), seed_rows=True) -> str:
    """Inside ``mock_aws``: tables, queue and handler settings. Returns the queue URL."""
    create_tables()
    for attr, name in TABLES.items():
        monkeypatch.setattr(handler, attr, name)
    monkeypatch.setattr(handler, "AWS_REGION", REGION)
    monkeypatch.setattr(handler, "REGION_ALLOWLIST", frozenset(regions))
    queue_url = boto3.client("sqs", region_name=REGION).create_queue(QueueName="qg-collect")["QueueUrl"]
    monkeypatch.setattr(handler, "QUEUE_URL", queue_url)
    # Follow-ups carry DelaySeconds, so moto doesn't return them yet: record
    # every SendMessage the collector makes (and still send it).
    SENT.clear()
    real_client = boto3.client

    def client(name, *args, **kwargs):
        c = real_client(name, *args, **kwargs)
        if name == "sqs":
            real_send = c.send_message

            def send_message(**kw):
                SENT.append(kw)
                return real_send(**kw)
            c.send_message = send_message
        return c
    monkeypatch.setattr(handler.boto3, "client", client)
    if seed_rows:
        for region in regions:
            table("QuotaWardenRegionConfig").put_item(Item={"account_id": ACCOUNT, "region": region})
    return queue_url


def table(name: str):
    return boto3.resource("dynamodb", region_name=REGION).Table(name)


def scan(name: str) -> list[dict]:
    return table(name).scan()["Items"]


def region_row(region: str = REGION) -> dict:
    return table("QuotaWardenRegionConfig").get_item(
        Key={"account_id": ACCOUNT, "region": region}).get("Item") or {}


SENT: list[dict] = []


def queue_messages(queue_url: str) -> list[dict]:
    """Bodies of the messages the collector sent to *queue_url* (then cleared)."""
    import json
    out = [json.loads(m["MessageBody"]) for m in SENT if m["QueueUrl"] == queue_url]
    SENT.clear()
    return out


def quota(code: str, value: float = 100, *, usage: bool = True, name: str | None = None,
          adjustable: bool = True) -> dict:
    q = {"QuotaCode": code, "QuotaName": name or code, "Value": value, "Adjustable": adjustable}
    if usage:
        q["UsageMetric"] = {"MetricNamespace": "AWS/Usage", "MetricName": "ResourceCount",
                            "MetricDimensions": {"Type": "Resource", "Resource": code}}
    return q


def fake_customer(services: dict[str, list[dict]], peaks: dict[str, float] | None = None,
                  errors: dict[str, Exception] | None = None, list_services_error: Exception | None = None):
    """A customer session. ``peaks`` maps quota code -> peak (codes without a
    peak have no CloudWatch datapoints); ``errors`` maps service code -> the
    exception ListServiceQuotas raises."""
    peaks = peaks or {}
    errors = errors or {}
    calls: dict[str, list] = {"list_service_quotas": [], "get_metric_data": 0}

    def sq_paginator(name):
        def paginate(**kw):
            if name == "list_services":
                if list_services_error is not None:
                    raise list_services_error
                return [{"Services": [{"ServiceCode": s} for s in services]}]
            svc = kw.get("ServiceCode")
            calls["list_service_quotas"].append(svc)
            if svc in errors:
                raise errors[svc]
            return [{"Quotas": [dict(q, ServiceName=svc.upper()) for q in services.get(svc, [])]}]
        return MagicMock(paginate=MagicMock(side_effect=paginate))

    sq = MagicMock()
    sq.get_paginator.side_effect = sq_paginator

    metrics = [{"MetricName": "ResourceCount",
                "Dimensions": [{"Name": "Resource", "Value": code}, {"Name": "Type", "Value": "Resource"}]}
               for code in peaks]

    def cw_paginator(name):
        if name == "list_metrics":
            return MagicMock(paginate=MagicMock(return_value=[{"Metrics": metrics}]))
        return MagicMock(paginate=MagicMock(return_value=[]))

    def get_metric_data(**kw):
        calls["get_metric_data"] += 1
        results = []
        for q in kw["MetricDataQueries"]:
            dims = {d["Name"]: d["Value"] for d in q["MetricStat"]["Metric"]["Dimensions"]}
            code = dims.get("Resource")
            values = [float(peaks[code])] if code in peaks else []
            results.append({"Id": q["Id"], "Values": values, "StatusCode": "Complete"})
        return {"MetricDataResults": results}

    cw = MagicMock()
    cw.get_paginator.side_effect = cw_paginator
    cw.get_metric_data.side_effect = get_metric_data
    session = MagicMock()
    session.client.side_effect = lambda svc, **kw: sq if svc == "service-quotas" else cw
    session.calls = calls
    return session
