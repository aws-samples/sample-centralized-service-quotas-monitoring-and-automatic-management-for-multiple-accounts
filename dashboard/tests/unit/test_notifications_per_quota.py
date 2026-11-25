"""Notifications per quota: closed events, daily duplicates, reminders,
escalation, auto-resolve and the bounded retry of a claim.

The partner timelines run through the real orchestrator, unhappy-path
processor and Outbox publisher on moto. Every SNS, Slack and Jira message is
one Outbox item (the hourly digest sends them), so the tests count Outbox
items per channel.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from tests import fixtures_scale as fx

ACCT = "111111111111"
REGION = "us-east-1"
DAY = timedelta(days=1)
CHANNELS = ("sns", "slack", "jira")

RDS_SUBNETS = {"service_code": "rds", "quota_name": "Subnets per DB subnet group"}
EC2_ON_DEMAND = {"service_code": "ec2", "quota_name": "Running On-Demand Standard instances"}
THRESHOLD = "AWS_SERVICEQUOTAS_APPROACHING_THRESHOLD"
INCREASE_FAILED = "AWS_SERVICEQUOTAS_INCREASE_REQUEST_FAILED"


def _event(arn: str, quota: dict, opened: datetime, *, type_code=THRESHOLD, status="open",
           closed_at: datetime | None = None, pct=80.0) -> dict:
    """A quota Health event as the collector returns it: the end time is set
    when the event opens (seven days later), as AWS does."""
    return {
        "event_arn": f"arn:aws:health:{REGION}::event/SERVICEQUOTAS/{arn}",
        "type_code": type_code,
        "status_code": status,
        "region": REGION,
        "start_time": opened.isoformat(),
        "end_time": (opened + 7 * DAY).isoformat(),
        "last_updated_time": (closed_at or opened).isoformat(),
        "description": "Usage reached the threshold of the quota.",
        "affected_entities": [{**quota, "utilization_pct": pct, "region": REGION}],
    }


class _Collector:
    """Returns the events given for the current cycle."""

    def __init__(self):
        self.events: list[dict] = []
        self.last_collect_ok = False

    def collect_events(self, account_id, session, since=None):
        return list(self.events)


class Harness:
    def __init__(self, resource, monkeypatch, *, reminder_days=7, auto_resolve=False,
                 delta=2.0, collections=2):
        from app.models import db_client
        from app.models.db_client import DynamoDBClient
        from app.services.happy_path_processor import HappyPathProcessor
        from app.services.outbox import OutboxSNSPublisher
        from app.services.quotawarden_orchestrator import QuotaWardenOrchestrator
        from app.services.unhappy_path_processor import UnhappyPathProcessor

        # The Config db_client imported (another test may have reloaded app.config).
        cfg_cls = db_client.Config
        monkeypatch.setattr(cfg_cls, "AWS_REGION", REGION, raising=False)
        monkeypatch.setattr(cfg_cls, "TABLE_PREFIX", fx.PREFIX, raising=False)
        monkeypatch.setattr(cfg_cls, "REGION_ALLOWLIST", {REGION}, raising=False)
        for attr in DynamoDBClient._TABLE_OVERRIDES.values():
            monkeypatch.setattr(cfg_cls, attr, "", raising=False)
        self.resource = resource
        self.db = DynamoDBClient(region=REGION)
        cfg = MagicMock()
        cfg.QUOTAWARDEN_MAX_EVENT_AGE_DAYS = 7
        cfg.QUOTAWARDEN_REMINDER_DAYS = reminder_days
        cfg.QUOTAWARDEN_ESCALATION_DELTA_PCT = delta
        cfg.QUOTAWARDEN_AUTO_RESOLVE_BELOW_THRESHOLD = auto_resolve
        cfg.QUOTAWARDEN_AUTO_RESOLVE_COLLECTIONS = collections
        self.collector = _Collector()
        self.orch = QuotaWardenOrchestrator(
            db_client=self.db, config=cfg, health_event_collector=self.collector,
            happy_path_processor=HappyPathProcessor(self.db),
            unhappy_path_processor=UnhappyPathProcessor(
                self.db, "https://hooks.slack.com/services/T0/B0/x", MagicMock(), outbox=self.db),
            support_level_detector=MagicMock(), quota_assessor=MagicMock(),
            sns_publisher=OutboxSNSPublisher(self.db, "arn:aws:sns:us-east-1:111122223333:h",
                                             "arn:aws:sns:us-east-1:111122223333:a"),
        )
        self.orch._get_customer_name = lambda account_id: "Example Corp"
        self.now = datetime(2026, 10, 18, 6, 0, tzinfo=timezone.utc)
        self.orch._now = lambda: self.now
        self.readings: dict = {}
        monkeypatch.setattr("app.services.quotawarden_orchestrator.CollectorReadings",
                            lambda db, account_id: _Readings(self.readings))

    def cycle(self, events: list[dict]) -> Counter:
        """One scheduler cycle for the account; returns the messages it queued."""
        before = self.sent()
        self.collector.events = events
        summary = {"events_collected": 0, "happy_path_count": 0, "unhappy_path_count": 0,
                   "errors": [], "sns_published_count": 0, "sns_failed_count": 0}
        self.orch._route_events(ACCT, MagicMock(), summary)
        assert summary["errors"] == []
        return self.sent() - before

    def outbox(self) -> list[dict]:
        return self.resource.Table(fx.PREFIX + "Outbox").scan()["Items"]

    def sent(self) -> Counter:
        return Counter(item["pk"].split("#", 1)[1] for item in self.outbox())

    def record(self, quota: dict) -> dict:
        key = {"account_id": ACCT, "quota_key": f"{quota['service_code']}#{quota['quota_name']}#{REGION}"}
        return self.db.get_item("QuotaWardenRecords", key) or {}

    def mark_resolved(self, quota: dict) -> None:
        """The same update as the Mark resolved route."""
        rec = self.record(quota)
        assert rec["path_status"] == "unhappy_path_alert"
        self.db.merge_item("QuotaWardenRecords", {"account_id": ACCT, "quota_key": rec["quota_key"]}, {
            "path_status": "unhappy_path_resolved", "resolved_by": "admin",
            "resolved_at": self.now.isoformat(), "resolved_note": "",
            "resolved_version": rec.get("notified_version") or rec.get("event_arn"),
            "last_updated": self.now.isoformat(),
        })


class _Readings:
    def __init__(self, readings):
        self._readings = readings

    def find(self, service_code, quota_name, region):
        return self._readings.get((service_code, quota_name, region))


@pytest.fixture
def harness(monkeypatch):
    with fx.scale_env(monkeypatch) as resource:
        fx._create(resource, "Outbox", "pk", "sk")
        yield lambda **kw: Harness(resource, monkeypatch, **kw)


def _per_channel(n: int) -> Counter:
    return Counter({c: n for c in CHANNELS})


# --- (a) RDS threshold at 80 %: a new event every day, each closing after 7 days -------


def test_daily_events_and_closures_send_one_alert_and_one_reminder(harness):
    h = harness()
    start = h.now
    opened = {}
    per_day = []
    for day in range(11):
        opened[day] = h.now
        # Health returns the open events of the last 7 days and the one that closed today.
        events = [_event(f"rds-{d}", RDS_SUBNETS, opened[d]) for d in range(max(0, day - 6), day + 1)]
        if day >= 7:
            events.append(_event(f"rds-{day - 7}", RDS_SUBNETS, opened[day - 7], status="closed",
                                 closed_at=h.now))
        per_day.append(h.cycle(events))
        h.now += DAY
    assert per_day[0] == _per_channel(1)          # the first alert
    assert per_day[7] == _per_channel(1)          # one reminder after 7 days
    assert sum(per_day, Counter()) == _per_channel(2)
    lines = [i["payload"]["line"] for i in h.outbox() if i["pk"] == "channel#slack"]
    assert [line.startswith("Reminder: still open after 7 days.") for line in sorted(lines)] in (
        [False, True], [True, False])
    rec = h.record(RDS_SUBNETS)
    assert rec["path_status"] == "unhappy_path_alert"
    assert len(rec["event_arns"]) == 11
    assert rec["last_event_closed_at"] == (start + 10 * DAY).isoformat()
    assert rec["reminders_sent"] == 1


def test_jira_reminder_is_a_comment_on_the_account_ticket(harness):
    from app.services import digest_sender
    h = harness()
    jira = MagicMock()
    jira.create_issue.return_value = "QW-1"
    jira.add_comment.return_value = True
    first = h.now
    h.cycle([_event("rds-0", RDS_SUBNETS, first)])
    digest_sender.send_digests(h.db, jira_client=jira)
    h.now += 7 * DAY
    h.cycle([_event("rds-7", RDS_SUBNETS, h.now), _event("rds-0", RDS_SUBNETS, first, status="closed",
                                                         closed_at=h.now)])
    digest_sender.send_digests(h.db, jira_client=jira)
    assert jira.create_issue.call_count == 1
    assert jira.add_comment.call_count == 1
    assert "Reminder: still open" in jira.add_comment.call_args.args[1]


# --- (b) EC2 failed automatic increase: Oct 18, Nov 8 and Nov 15, 7-day windows ---------


@pytest.mark.parametrize("reminder_days, expected", [
    # Daily cycles Oct 18 - Nov 16; the record is marked resolved on Oct 26.
    # With reminders: Oct 18 alert, Oct 25 reminder, Nov 8 alert (new event
    # after the resolution), Nov 15 reminder. Nov 15 also sees the Nov 15 open
    # and the Nov 8 closure: still one message per channel that day.
    (7, {"10-18": 1, "10-25": 1, "11-08": 1, "11-15": 1}),
    (0, {"10-18": 1, "11-08": 1}),
])
def test_failed_increase_events_do_not_double_send(harness, reminder_days, expected):
    h = harness(reminder_days=reminder_days)
    windows = {"oct18": datetime(2026, 10, 18, 5, tzinfo=timezone.utc),
               "nov8": datetime(2026, 11, 8, 5, tzinfo=timezone.utc),
               "nov15": datetime(2026, 11, 15, 5, tzinfo=timezone.utc)}
    sent_on = {}
    while h.now <= datetime(2026, 11, 16, 23, tzinfo=timezone.utc):
        events = []
        for name, opened in windows.items():
            if opened <= h.now < opened + 7 * DAY:
                events.append(_event(name, EC2_ON_DEMAND, opened, type_code=INCREASE_FAILED, pct=None))
            elif opened + 7 * DAY <= h.now < opened + 8 * DAY:
                events.append(_event(name, EC2_ON_DEMAND, opened, type_code=INCREASE_FAILED, pct=None,
                                     status="closed", closed_at=opened + 7 * DAY))
        got = h.cycle(events)
        if got:
            assert got == _per_channel(1), (h.now, got)
            sent_on[h.now.strftime("%m-%d")] = 1
        if h.now.strftime("%m-%d") == "10-26":
            h.mark_resolved(EC2_ON_DEMAND)
        h.now += DAY
    assert sent_on == expected


# --- (c) escalation ----------------------------------------------------------------------


def test_level_rise_from_80_to_95_notifies_once(harness):
    h = harness()
    assert h.cycle([_event("e-0", RDS_SUBNETS, h.now, pct=80.0)]) == _per_channel(1)
    h.now += DAY
    assert h.cycle([_event("e-1", RDS_SUBNETS, h.now, pct=95.0)]) == _per_channel(1)
    h.now += DAY
    assert h.cycle([_event("e-2", RDS_SUBNETS, h.now, pct=95.0)]) == Counter()
    assert h.record(RDS_SUBNETS)["notified_level"] == "critical"


@pytest.mark.parametrize("pct, notifies", [(81.5, False), (82.0, False), (82.5, True)])
def test_utilization_rise_beyond_the_delta_notifies(harness, pct, notifies):
    h = harness(delta=2.0)
    h.cycle([_event("e-0", RDS_SUBNETS, h.now, pct=80.0)])
    h.now += DAY
    assert h.cycle([_event("e-1", RDS_SUBNETS, h.now, pct=pct)]) == (_per_channel(1) if notifies else Counter())


def test_another_event_family_for_the_quota_notifies_once(harness):
    h = harness()
    h.cycle([_event("t-0", EC2_ON_DEMAND, h.now)])
    h.now += DAY
    assert h.cycle([_event("f-1", EC2_ON_DEMAND, h.now, type_code=INCREASE_FAILED)]) == _per_channel(1)
    h.now += DAY
    # Both families were notified: neither notifies again while the record is open.
    assert h.cycle([_event("t-2", EC2_ON_DEMAND, h.now),
                    _event("f-2", EC2_ON_DEMAND, h.now, type_code=INCREASE_FAILED)]) == Counter()


# --- (d) Mark resolved, then a new event ---------------------------------------------------


def test_new_event_after_mark_resolved_notifies_again(harness):
    h = harness()
    first = _event("r-0", RDS_SUBNETS, h.now)
    h.cycle([first])
    h.mark_resolved(RDS_SUBNETS)
    h.now += DAY
    # The same event read again, and its closure, keep the resolution and send nothing.
    assert h.cycle([first]) == Counter()
    assert h.cycle([_event("r-0", RDS_SUBNETS, h.now - DAY, status="closed", closed_at=h.now)]) == Counter()
    assert h.record(RDS_SUBNETS)["path_status"] == "unhappy_path_resolved"
    h.now += DAY
    assert h.cycle([_event("r-2", RDS_SUBNETS, h.now)]) == _per_channel(1)
    rec = h.record(RDS_SUBNETS)
    assert rec["path_status"] == "unhappy_path_alert" and rec.get("reopened_at")


def test_a_closed_event_never_resolves_or_reopens_a_record(harness):
    h = harness()
    opened = h.now
    h.cycle([_event("c-0", RDS_SUBNETS, opened)])
    h.now += 7 * DAY
    h.cycle([_event("c-0", RDS_SUBNETS, opened, status="closed", closed_at=h.now)])
    assert h.record(RDS_SUBNETS)["path_status"] == "unhappy_path_alert"


# --- optional auto-resolve ------------------------------------------------------------------


def _collection(h, at: datetime, pct: float):
    h.readings[(RDS_SUBNETS["service_code"], RDS_SUBNETS["quota_name"], REGION)] = {
        "utilization_pct": pct, "last_updated": at.isoformat()}
    fx.put(h.resource, "Summaries", {"scope": f"acct#{ACCT}", "kind": f"region#{REGION}",
                                     "last_collected_at": at.isoformat()})


def test_auto_resolve_after_two_collections_below_the_threshold(harness):
    h = harness(auto_resolve=True, collections=2)
    h.cycle([_event("a-0", RDS_SUBNETS, h.now)])
    for day, pct in ((1, 60.0), (2, 85.0), (3, 60.0)):
        h.now += DAY
        _collection(h, h.now, pct)
        h.cycle([])
        assert h.record(RDS_SUBNETS)["path_status"] == "unhappy_path_alert", day
    h.now += DAY
    h.cycle([])  # no new collection: the same reading isn't counted twice
    assert h.record(RDS_SUBNETS)["path_status"] == "unhappy_path_alert"
    h.now += DAY
    _collection(h, h.now, 50.0)
    assert h.cycle([]) == Counter()
    rec = h.record(RDS_SUBNETS)
    assert rec["path_status"] == "unhappy_path_resolved"
    assert rec["resolved_by"] == "QuotaWarden (below threshold)"


def test_a_record_reopened_after_auto_resolve_needs_n_new_collections(harness):
    h = harness(auto_resolve=True, collections=2)
    h.cycle([_event("a-0", RDS_SUBNETS, h.now)])
    for _ in range(2):
        h.now += DAY
        _collection(h, h.now, 50.0)
        h.cycle([])
    assert h.record(RDS_SUBNETS)["path_status"] == "unhappy_path_resolved"
    h.now += DAY
    assert h.cycle([_event("a-1", RDS_SUBNETS, h.now)]) == _per_channel(1)
    assert h.record(RDS_SUBNETS)["path_status"] == "unhappy_path_alert"
    h.now += DAY
    _collection(h, h.now, 50.0)
    h.cycle([])
    assert h.record(RDS_SUBNETS)["path_status"] == "unhappy_path_alert"
    h.now += DAY
    _collection(h, h.now, 50.0)
    h.cycle([])
    assert h.record(RDS_SUBNETS)["path_status"] == "unhappy_path_resolved"
def test_a_count_left_from_before_mark_resolved_starts_over_on_a_new_alert(harness):
    h = harness(auto_resolve=True, collections=2)
    h.cycle([_event("m-0", RDS_SUBNETS, h.now)])
    h.now += DAY
    _collection(h, h.now, 50.0)
    h.cycle([])
    assert int(h.record(RDS_SUBNETS).get("below_threshold_count") or 0) == 1
    h.mark_resolved(RDS_SUBNETS)
    h.now += DAY
    assert h.cycle([_event("m-1", RDS_SUBNETS, h.now)]) == _per_channel(1)
    rec = h.record(RDS_SUBNETS)
    assert rec["path_status"] == "unhappy_path_alert"
    assert int(rec.get("below_threshold_count") or 0) == 0
    assert "below_threshold_reading_at" not in rec
    h.now += DAY
    _collection(h, h.now, 50.0)
    h.cycle([])
    assert h.record(RDS_SUBNETS)["path_status"] == "unhappy_path_alert"
def test_auto_resolve_is_off_by_default(harness):
    h = harness()
    h.cycle([_event("a-0", RDS_SUBNETS, h.now)])
    for _ in range(3):
        h.now += DAY
        _collection(h, h.now, 10.0)
        h.cycle([])
    assert h.record(RDS_SUBNETS)["path_status"] == "unhappy_path_alert"


# --- the claim counts its own attempts ---------------------------------------------------


def test_retries_stop_after_five_sends_when_results_cannot_be_stored(harness, monkeypatch, caplog):
    from app.services import metrics
    h = harness(reminder_days=0)
    gave_up = []
    monkeypatch.setattr(metrics, "notify_give_up", lambda: gave_up.append(1))

    def no_results(*_a, **_k):
        raise RuntimeError("DynamoDB write failed")

    monkeypatch.setattr(h.db, "record_delivery", no_results)
    event = _event("x-0", RDS_SUBNETS, h.now)
    total = Counter()
    for _ in range(10):
        total += h.cycle([event])
        h.now += timedelta(minutes=20)  # past the 15-minute stale-claim timeout
    assert total == _per_channel(5)
    rec = h.record(RDS_SUBNETS)
    assert rec["notify_attempts"] == 5 and rec["notify_state"] == "failed_permanent"
    assert "QW_NOTIFY_GIVE_UP" in caplog.text
    assert gave_up == [1]


def test_normal_delivery_is_sent_once(harness):
    h = harness(reminder_days=0)
    event = _event("x-0", RDS_SUBNETS, h.now)
    total = Counter()
    for _ in range(10):
        total += h.cycle([event])
        h.now += timedelta(minutes=20)
    assert total == _per_channel(1)
    assert h.record(RDS_SUBNETS)["notify_attempts"] == 1


# --- gate functions ---------------------------------------------------------------------------


def test_end_time_does_not_keep_an_old_event_recent():
    from app.services.notification_gate import is_too_old
    now = datetime(2026, 11, 16, tzinfo=timezone.utc)
    ev = {"start_time": (now - 10 * DAY).isoformat(), "last_updated_time": (now - 10 * DAY).isoformat(),
          "end_time": (now - 3 * DAY).isoformat()}
    assert is_too_old(ev, 7, now=now)
    ev["last_updated_time"] = (now - DAY).isoformat()
    assert not is_too_old(ev, 7, now=now)


def test_old_event_then_a_fresh_one_for_the_same_quota_notifies(harness):
    """An event older than the max age opens the record silently; the next fresh one alerts."""
    h = harness()
    assert h.cycle([_event("old", RDS_SUBNETS, h.now - 30 * DAY)]) == Counter()
    assert h.cycle([_event("fresh", RDS_SUBNETS, h.now)]) == _per_channel(1)


def test_decide_rules():
    from app.services import notification_gate as g
    open_rec = {"path_status": "unhappy_path_alert", "event_type": THRESHOLD, "event_arn": "a1",
                "notified_level": "warning", "notified_utilization_pct": 80,
                "last_notified_at": "2026-10-18T06:00:00+00:00"}
    ev = {"event_arn": "a2", "type_code": THRESHOLD, "status_code": "open"}
    assert g.decide({}, ev, utilization_pct=80) == g.NEW
    assert g.decide(open_rec, dict(ev, status_code="closed"), utilization_pct=80) == g.CLOSED
    assert g.decide(open_rec, ev, utilization_pct=81) == g.LINKED
    assert g.decide(open_rec, ev, utilization_pct=95) == g.ESCALATE
    assert g.decide(open_rec, dict(ev, type_code=INCREASE_FAILED), utilization_pct=80) == g.ESCALATE
    resolved = dict(open_rec, path_status="unhappy_path_resolved")
    assert g.decide(resolved, dict(ev, event_arn="a1"), utilization_pct=80) == g.LINKED
    assert g.decide(resolved, ev, utilization_pct=80) == g.NEW
    # Unknown utilization never counts as a level rise.
    assert g.decide(open_rec, ev, utilization_pct=None) == g.LINKED
    # An open record that never notified (too old, or not identified) is not a duplicate.
    assert g.decide(dict(open_rec, last_notified_at=None), ev, utilization_pct=80) == g.NEW
