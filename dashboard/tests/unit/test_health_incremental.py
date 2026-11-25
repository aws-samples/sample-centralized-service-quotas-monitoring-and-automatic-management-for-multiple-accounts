"""Incremental Health polling and a 90-day TTL on HealthEvents."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from app.models.db_client import DynamoDBClient
from app.services.health_event_collector import HealthEventCollector
from tests.unit.test_orchestrator import _make_orchestrator

ACCT = "111111111111"


def _err(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "Op")


def _session(events_error=None, entity_error=None):
    health = MagicMock()
    health.filters = []
    events = [{"arn": "arn:e1", "eventTypeCode": "AWS_SERVICEQUOTAS_THRESHOLD_BREACH",
               "region": "us-east-1", "statusCode": "open",
               "startTime": datetime(2026, 1, 1, tzinfo=timezone.utc)}]

    def paginator(name):
        p = MagicMock()
        if name == "describe_events":
            def _paginate(filter):
                health.filters.append(filter)
                if events_error:
                    raise events_error
                return [{"events": events}]
            p.paginate.side_effect = _paginate
        elif entity_error:
            p.paginate.side_effect = entity_error
        else:
            p.paginate.return_value = [{"entities": [
                {"entityValue": "Service: ec2 | Quota Name: A | Utilization: 90%"}]}]
        return p

    health.get_paginator.side_effect = paginator
    health.describe_event_details.return_value = {"successfulSet": []}
    session = MagicMock()
    session.client.return_value = health
    return session, health


def test_full_poll_has_no_time_filter():
    session, health = _session()
    HealthEventCollector(MagicMock()).collect_events(ACCT, session)
    assert "lastUpdatedTimes" not in health.filters[0]


def test_incremental_poll_filters_on_last_updated_with_one_hour_overlap():
    session, health = _session()
    since = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)
    HealthEventCollector(MagicMock()).collect_events(ACCT, session, since=since)
    assert health.filters[0]["lastUpdatedTimes"] == [{"from": since - timedelta(hours=1)}]
    assert health.filters[0]["services"] == ["SERVICEQUOTAS"]


def test_every_stored_event_expires_after_90_days():
    with mock_aws():
        db = DynamoDBClient(profile_name=None, region="us-east-1")
        db.create_tables()
        session, _ = _session()
        before = int(time.time())
        HealthEventCollector(db).collect_events(ACCT, session)
        item = db.get_health_event("arn:e1")
        assert before + 90 * 86400 <= int(item["expires_ttl"]) <= int(time.time()) + 90 * 86400


@pytest.mark.parametrize("kwargs,ok", [
    ({}, True),
    ({"events_error": _err("ThrottlingException")}, False),
    ({"entity_error": _err("ThrottlingException")}, False),
])
def test_success_flag(kwargs, ok):
    session, _ = _session(**kwargs)
    collector = HealthEventCollector(MagicMock())
    collector.collect_events(ACCT, session)
    assert collector.last_collect_ok is ok


# --- orchestrator ---------------------------------------------------------------------

def _orch(account_row, collect_ok=True):
    orch, mocks = _make_orchestrator()
    collector = mocks["health_event_collector"]
    collector.collect_events.return_value = []
    collector.last_collect_ok = collect_ok
    orch._db_client.get_item.return_value = account_row
    return orch, collector


def _summary():
    return {"errors": [], "events_collected": 0, "happy_path_count": 0,
            "unhappy_path_count": 0, "sns_published_count": 0, "sns_failed_count": 0}


def _polled_at_writes(orch):
    return [c.args[2]["health_polled_at"] for c in orch._db_client.update_fields.call_args_list
            if "health_polled_at" in c.args[2]]


def test_first_poll_is_full_and_stores_polled_at():
    orch, collector = _orch({"account_id": ACCT})
    orch._route_events(ACCT, MagicMock(), _summary())
    assert "since" not in collector.collect_events.call_args.kwargs
    assert len(_polled_at_writes(orch)) == 1


def test_next_poll_is_incremental():
    last = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    orch, collector = _orch({"account_id": ACCT, "health_polled_at": last})
    orch._route_events(ACCT, MagicMock(), _summary())
    assert collector.collect_events.call_args.kwargs["since"] == datetime.fromisoformat(last)
    assert _polled_at_writes(orch)[0] > last


def test_weekly_full_poll():
    last = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    orch, collector = _orch({"account_id": ACCT, "health_polled_at": last})
    orch._route_events(ACCT, MagicMock(), _summary())
    assert "since" not in collector.collect_events.call_args.kwargs


def test_failed_poll_keeps_the_previous_polled_at():
    last = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    orch, collector = _orch({"account_id": ACCT, "health_polled_at": last}, collect_ok=False)
    orch._route_events(ACCT, MagicMock(), _summary())
    assert _polled_at_writes(orch) == []


@pytest.mark.parametrize("text, expected", [
    ("The quota was auto-adjusted.", True),
    ("auto adjust is on", True),
    ("covered by Service Quotas Automatic Management", True),
    ("AWS automatically increased the quota", True),
    ("AWS will automatically increase it", True),
    ("Usage reached 85% of the quota.", False),
])
def test_health_auto_adjust_text(text, expected):
    from app.services.health_event_collector import HealthEventCollector
    event = {"type_code": "AWS_SERVICEQUOTAS_APPROACHING_THRESHOLD", "description": text}
    assert HealthEventCollector.is_auto_adjustable(event) is expected
