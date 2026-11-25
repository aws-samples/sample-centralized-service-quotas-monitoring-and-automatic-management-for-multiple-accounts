"""Scheduler metrics in CloudWatch embedded metric format (EMF).

One JSON line on stdout per data point. The ECS awslogs driver sends it to
CloudWatch Logs, which extracts the metric: no PutMetricData call and no
extra IAM permission. The names, namespace and the single ``StackName``
dimension match the monitoring stack (``10-monitoring.yaml`` parameters
``MetricsNamespace``, ``DispatchSkippedMetricName`` and
``CycleDurationMetricName``).
"""
from __future__ import annotations

import json
import logging
import os
import time

logger = logging.getLogger(__name__)

DEFAULT_NAMESPACE = "QuotaWarden"
DISPATCH_SKIPPED = "DispatchSkipped"
CYCLE_DURATION = "CycleDurationSeconds"
NOTIFY_GIVE_UP = "NotifyGiveUp"


def _stack_name() -> str:
    from app.config import Config

    return str(getattr(Config, "STACK_NAME", "") or "")


def emit(name: str, value: float, unit: str, *, stack_name: str | None = None) -> None:
    """Write one EMF data point. Never raises: metrics never fail the caller."""
    try:
        stack = stack_name if stack_name is not None else _stack_name()
        print(json.dumps({
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [{
                    "Namespace": os.getenv("QW_METRICS_NAMESPACE") or DEFAULT_NAMESPACE,
                    "Dimensions": [["StackName"]],
                    "Metrics": [{"Name": name, "Unit": unit}],
                }],
            },
            "StackName": stack,
            name: value,
        }), flush=True)
    except Exception:  # noqa: BLE001 - metrics never fail the caller
        logger.warning("Could not emit metric %s", name, exc_info=True)


def dispatch_skipped(count: int) -> None:
    """Accounts the dispatcher could not send this call (Count)."""
    if count > 0:
        emit(DISPATCH_SKIPPED, int(count), "Count")


def cycle_duration(seconds: float) -> None:
    """Wall-clock duration of one scheduler cycle (Seconds)."""
    emit(CYCLE_DURATION, round(float(seconds), 3), "Seconds")


def notify_give_up() -> None:
    """A notification claim that ran out of send attempts (Count)."""
    emit(NOTIFY_GIVE_UP, 1, "Count")
