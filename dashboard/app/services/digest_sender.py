"""Hourly digest of the Outbox.

``send_digests`` reads the unsent Outbox items of each channel, oldest
first, and sends:

- SNS: one message per topic (``payload.topic`` "health" | "alerts");
- Slack: one message;
- Jira: one ticket per account (AccountConfig ``jira_digest_ticket_key``):
  a comment on it when set, else a new issue whose key is stored.

Each message has at most ``max_items`` lines plus
"... and N more. See the QuotaWarden dashboard."; all ``baseline`` items fold
into one line. Items are marked sent only after the channel accepted the
message, so a failure is retried next window. It never raises.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from app.services import outbox
from app.services.unhappy_path_processor import _clean_notification_url, post_slack

logger = logging.getLogger(__name__)

# Items read per channel per window; the rest waits for the next window.
READ_LIMIT = 5000
LINE_MAX_CHARS = 300


def _num(value) -> str:
    if value is None or value == "":
        return "?"
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    return str(int(f)) if f == int(f) else f"{f:.1f}"


def _where(item: dict) -> str:
    acct, region = item.get("account_id", ""), item.get("region", "")
    return f"{acct} {region}".strip() or "QuotaWarden"


def _item_lines(item: dict) -> list[str]:
    """Digest lines of one non-baseline item."""
    payload = item.get("payload") or {}
    kind = item.get("kind", "")
    where = _where(item)
    if kind == "quota_alert":
        alerts = payload.get("alerts") or []
        lines = [
            f"{str(a.get('level', '')).upper()} {where}: "
            f"{a.get('service_name') or a.get('service_code', '')} / {a.get('quota_name', '')} "
            f"at {_num(a.get('utilization_pct'))}% ({_num(a.get('value'))} of {_num(a.get('limit'))})"
            for a in alerts
        ]
        extra = int(payload.get("total") or len(alerts)) - len(alerts)
        if extra > 0:
            lines.append(f"{where}: {extra} more quota(s) above threshold")
        return lines
    if payload.get("line"):
        return [str(payload["line"])]
    message = payload.get("message") or {}
    severity = str(item.get("severity") or message.get("severity") or "").upper()
    subject = " / ".join(str(x) for x in (message.get("service"), message.get("quota_name")) if x)
    text = message.get("description") or payload.get("subject") or kind
    lead = f"{severity} {where}" if severity else where
    return [f"{lead}: {subject + ': ' if subject else ''}{text}"]


def build_lines(items: list[dict], max_items: int) -> list[str]:
    """Capped digest lines; baseline items fold into the first line."""
    baseline = [i for i in items if i.get("kind") == "baseline"]
    lines: list[str] = []
    if baseline:
        critical = sum(int((i.get("payload") or {}).get("critical") or 0) for i in baseline)
        warning = sum(int((i.get("payload") or {}).get("warning") or 0) for i in baseline)
        lines.append(
            f"Baseline recorded for {len(baseline)} account-region(s): {critical} critical, "
            f"{warning} warning; no alerts were sent for them."
        )
    for item in items:
        if item.get("kind") != "baseline":
            lines.extend(_item_lines(item))
    lines = [line[:LINE_MAX_CHARS] for line in lines]
    max_items = max(1, int(max_items))
    if len(lines) > max_items:
        more = len(lines) - max_items
        lines = lines[:max_items] + [f"... and {more} more. See the QuotaWarden dashboard."]
    return lines


def _sks(items: list[dict]) -> list[str]:
    return [i["sk"] for i in items]


def _send_sns(db, sns_client, topics: dict[str, str], max_items: int) -> dict:
    items = outbox.unsent(db, "sns", READ_LIMIT)
    by_topic: dict[str, list[dict]] = {}
    for item in items:
        topic = (item.get("payload") or {}).get("topic")
        by_topic.setdefault("health" if topic == "health" else "alerts", []).append(item)
    out: dict[str, Any] = {}
    for topic, group in by_topic.items():
        arn = topics.get(topic, "")
        if not arn or sns_client is None:
            # Nobody can ever receive these: retire them instead of re-reading
            # them every hour until the TTL.
            outbox.mark_sent(db, "sns", _sks(group), result="not_configured")
            out[topic] = "not_configured"
            continue
        lines = build_lines(group, max_items)
        message = {
            "event_type": "quotawarden_digest",
            "topic": topic,
            "items": len(group),
            "lines": lines,
            "text": "\n".join(lines),
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        try:
            sns_client.publish(
                TopicArn=arn,
                Message=json.dumps(message, default=str),
                Subject=f"QuotaWarden digest: {len(group)} {topic} notification(s)"[:100],
            )
        except Exception as exc:
            logger.error("QW_DIGEST_FAILED: SNS %s digest (%d items): %s", topic, len(group), exc)
            out[topic] = "failed"
            continue
        outbox.mark_sent(db, "sns", _sks(group))
        out[topic] = len(group)
    return out


def _send_slack(db, webhook_url: str, max_items: int) -> Any:
    items = outbox.unsent(db, "slack", READ_LIMIT)
    if not items:
        return 0
    webhook_url = _clean_notification_url(webhook_url)
    if not webhook_url:
        outbox.mark_sent(db, "slack", _sks(items), result="not_configured")
        return "not_configured"
    lines = build_lines(items, max_items)
    text = f"*QuotaWarden digest* ({len(items)} notification(s))\n" + "\n".join(
        f"• {line}" for line in lines)
    if post_slack(webhook_url, {"text": text}) is None:
        logger.error("QW_DIGEST_FAILED: Slack digest (%d items) not accepted", len(items))
        return "failed"
    outbox.mark_sent(db, "slack", _sks(items))
    return len(items)


def _send_jira(db, jira_client, max_items: int) -> dict:
    items = outbox.unsent(db, "jira", READ_LIMIT)
    if not items:
        return {}
    if jira_client is None:
        outbox.mark_sent(db, "jira", _sks(items), result="not_configured")
        return {"*": "not_configured"}
    by_account: dict[str, list[dict]] = {}
    for item in items:
        by_account.setdefault(item.get("account_id", "") or "unknown", []).append(item)
    out: dict[str, Any] = {}
    for account_id, group in by_account.items():
        lines = build_lines(group, max_items)
        body = (
            f"QuotaWarden digest for account {account_id}: {len(group)} event(s).\n\n"
            + "\n".join(f"- {line}" for line in lines)
        )
        try:
            key = {"account_id": account_id}
            row = db.get_item("QuotaWardenAccountConfig", key)
            ticket = (row or {}).get("jira_digest_ticket_key")
            if ticket:
                ok = bool(jira_client.add_comment(ticket, body))
            else:
                ticket = jira_client.create_issue(
                    f"[QuotaWarden] Quota events for account {account_id}", body)
                ok = bool(ticket)
                if ok:
                    db.update_fields("QuotaWardenAccountConfig", key,
                                     {"jira_digest_ticket_key": ticket}, existing=row)
        except Exception as exc:
            logger.error("QW_DIGEST_FAILED: Jira digest for %s: %s", account_id, exc)
            ok = False
        if not ok:
            out[account_id] = "failed"
            continue
        outbox.mark_sent(db, "jira", _sks(group))
        out[account_id] = len(group)
    return out


def send_digests(
    db,
    *,
    sns_client=None,
    health_topic_arn: str = "",
    alerts_topic_arn: str = "",
    slack_webhook_url: str = "",
    jira_client=None,
    max_items: int = 50,
) -> dict:
    """Send one digest per channel (per SNS topic). Never raises."""
    result: dict[str, Any] = {}
    steps = (
        ("sns", lambda: _send_sns(db, sns_client,
                                  {"health": health_topic_arn, "alerts": alerts_topic_arn},
                                  max_items)),
        ("slack", lambda: _send_slack(db, slack_webhook_url, max_items)),
        ("jira", lambda: _send_jira(db, jira_client, max_items)),
    )
    for channel, step in steps:
        try:
            result[channel] = step()
        except Exception:
            logger.exception("QW_DIGEST_FAILED: %s digest", channel)
            result[channel] = "error"
    logger.info("QuotaWarden digest: %s", result)
    return result
