"""Scheduler-only entry point.

Runs the QuotaWarden scheduler (orchestrator + SQS dispatch + Collect Now
requests) in its own ECS task, outside the Gunicorn web worker, so a
collection cycle can't exhaust the dashboard's memory and a web worker
restart can't start an extra cycle.

Exits non-zero if the scheduler cannot start or its thread dies, so ECS
replaces the task and the failure is visible (instead of a healthy-looking
container doing nothing).
"""

from __future__ import annotations

import logging
import signal
import sys

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("quotawarden.scheduler_worker")


def main() -> int:
    from app import create_app
    from app.config import Config
    from app.services.scheduler import start_quotawarden_scheduler

    if not Config.ENABLE_SCHEDULER:
        logger.error("ENABLE_SCHEDULER is false in the scheduler task — exiting")
        return 1

    thread = start_quotawarden_scheduler(create_app())
    if thread is None:
        logger.error("Scheduler did not start — exiting so ECS replaces the task")
        return 1

    stop_event = thread.stop_event  # type: ignore[attr-defined]

    def _stop(signum, _frame):
        logger.info("Received signal %s — stopping scheduler", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    while thread.is_alive():
        thread.join(timeout=5)

    if stop_event.is_set():
        logger.info("Scheduler stopped cleanly")
        return 0
    logger.error("Scheduler thread exited unexpectedly")
    return 1


if __name__ == "__main__":
    sys.exit(main())
