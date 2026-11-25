"""Background scheduler for the QuotaWarden collection cycle.

Runs QuotaWardenOrchestrator.run_collection_cycle() and dispatches
quota collection jobs to SQS via QuotaDispatcher. One thread runs the
cycles; a second one handles manual requests and the rolling dispatch
tick. Collection errors are logged but never crash the scheduler.
"""

from __future__ import annotations

import logging
import threading
import time

import boto3
from flask import Flask

from app.config import Config
from app.models.db_client import DynamoDBClient
from app.services import metrics

logger = logging.getLogger(__name__)


# ------------------------------------------------------------------
# QuotaWarden Scheduled Jobs
# ------------------------------------------------------------------

# The leases are renewed this often while their work runs.
_LEASE_HEARTBEAT_SECONDS = 300
# The portfolio row is recomputed this often.
_PORTFOLIO_SUMMARY_SECONDS = 3600


def _quotawarden_loop(
    orchestrator: "QuotaWardenOrchestrator",
    quota_dispatcher: "QuotaDispatcher | None",
    interval: int,
    stop_event: threading.Event,
    db_client: "DynamoDBClient | None" = None,
    poll_seconds: int = 30,
    digest=None,
) -> None:
    """Run the QuotaWarden scheduler: a cycle thread plus a request thread.

    Main thread (this one): runs orchestrator cycles under the scheduler
    lease. On start-up it only runs a cycle if the last completed one is
    older than the interval, so a restarted task does not repeat a cycle.
    Each account's quota jobs are dispatched as soon as its orchestration
    finishes.

    Request thread ``quotawarden-requests`` (needs ``db_client``): under
    its own lease, every poll it runs queued manual AM requests (the
    ``_am_pending`` index and the ``AmRequests`` table), claims a global Collect
    Now request (forced dispatch right away, then the main thread runs a
    ``collect_now`` cycle) and runs the rolling dispatch tick. A long cycle
    therefore does not delay manual requests. Every
    ``QUOTAWARDEN_DIGEST_INTERVAL_SECONDS`` it also calls ``digest()`` (the
    Outbox digest sender), the only place notifications leave the scheduler.
    """
    from app.services import collection_state as state
    from app.services.quotawarden_orchestrator import collection_discovery_succeeded

    logger.info("QuotaWarden scheduler started (interval=%ds, poll=%ds)", interval, poll_seconds)

    import os
    import socket
    import time
    import uuid

    lease_owner = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    lease_seconds = int(getattr(Config, "QUOTAWARDEN_LEASE_SECONDS", state.LEASE_SECONDS))
    collect_event = threading.Event()

    def _leased(key, work, *args):
        """Run *work* only while this task holds the lease *key*; renew it meanwhile."""
        if db_client is None:
            return work(*args)
        try:
            if not state.acquire_lease(db_client, lease_owner, lease_seconds, key=key):
                logger.info("QuotaWarden: another scheduler task holds %s — skipping",
                            key["account_id"])
                return None
        except Exception:
            logger.warning("QuotaWarden: could not take the %s lease — skipping",
                           key["account_id"], exc_info=True)
            return None
        done = threading.Event()

        def _heartbeat():
            while not done.wait(_LEASE_HEARTBEAT_SECONDS):
                try:
                    if not state.renew_lease(db_client, lease_owner, lease_seconds, key=key):
                        logger.warning("QuotaWarden: lost the %s lease", key["account_id"])
                except Exception:
                    logger.warning("QuotaWarden: could not renew the %s lease",
                                   key["account_id"], exc_info=True)

        beat = threading.Thread(target=_heartbeat, name="quotawarden-lease", daemon=True)
        beat.start()
        try:
            return work(*args)
        finally:
            done.set()
            beat.join(timeout=5)
            try:
                state.release_lease(db_client, lease_owner, key=key)
            except Exception:
                logger.warning("QuotaWarden: could not release the %s lease",
                               key["account_id"], exc_info=True)

    def _with_lease(work, *args):
        return _leased(state.LEASE_KEY, work, *args)

    def _cycle_due() -> bool:
        """Due when the last SUCCESSFUL cycle is older than the interval, or a
        failed cycle's retry backoff has passed."""
        if db_client is None:
            return True
        try:
            since = state.seconds_since_last_cycle(db_client)
            if since is None or since >= interval:
                return True
            return state.retry_due(db_client)
        except Exception:
            logger.warning("QuotaWarden: could not read last cycle time", exc_info=True)
            return True

    def _refresh_direct() -> None:
        """Publish the registered account IDs from the account registry."""
        from app import direct_scope
        try:
            direct_scope.refresh_registry(Config, db_client)
        except Exception:
            logger.warning("QuotaWarden: account registry refresh failed — using existing", exc_info=True)

    def _run_manual_am_requests() -> None:
        """Run Enable/Disable AM requests queued by the web tier."""
        if db_client is None:
            return
        from app.services import am_requests
        try:
            if not am_requests.pending_keys(db_client):
                return
            _refresh_direct()
            n = orchestrator.process_pending_am_requests()
            logger.info("QuotaWarden: processed %d manual AM request(s)", n)
        except Exception:
            logger.exception("QuotaWarden: error processing manual AM requests")

    def _on_account_done(account_id: str) -> None:
        if quota_dispatcher is not None:
            quota_dispatcher.dispatch_due("orchestrated", accounts={account_id})

    def _progress(total: int, done: int) -> None:
        if db_client is not None:
            state.record_cycle_progress(db_client, total, done)

    def _run_cycle(source: str = "ecs_scheduler") -> bool:
        started = time.monotonic()
        try:
            return _run_cycle_inner(source)
        finally:
            # Alarm <StackName>-cycle-duration (monitoring stack).
            metrics.cycle_duration(time.monotonic() - started)

    def _run_cycle_inner(source: str) -> bool:
        result = None
        dispatched = False
        cycle_error = ""
        issues: list[str] = []
        if db_client is not None:
            try:
                state.record_cycle_started(db_client, source)
            except Exception:
                logger.warning("QuotaWarden: could not record cycle start", exc_info=True)
        try:
            _refresh_direct()
            result = orchestrator.run_collection_cycle(
                on_account_done=_on_account_done, progress=_progress,
            )
            logger.info(
                "QuotaWarden cycle: %d accounts, %d events, %d happy, %d unhappy",
                result.get("accounts_processed", 0),
                result.get("events_collected", 0),
                result.get("happy_path_count", 0),
                result.get("unhappy_path_count", 0),
            )
        except Exception as exc:
            cycle_error = f"{exc.__class__.__name__}: {exc}"
            logger.exception("QuotaWarden: error in orchestrator cycle")
        try:
            # Only dispatch when account discovery succeeded this cycle.
            if quota_dispatcher and collection_discovery_succeeded(result):
                if source == "collect_now":
                    # The request thread already sent a forced dispatch when it
                    # claimed the request; send what is still due (new regions).
                    dispatch_result = quota_dispatcher.dispatch_due(source)
                else:
                    dispatch_result = quota_dispatcher.dispatch_if_allowed(source=source)
                if dispatch_result:
                    logger.info(
                        "QuotaWarden: dispatched %d accounts, %d jobs to SQS for quota collection",
                        dispatch_result.accounts_dispatched,
                        dispatch_result.jobs_dispatched,
                    )
                    skipped = getattr(dispatch_result, "skipped_accounts", None) or []
                    if skipped:
                        issues.append(f"{len(skipped)} account(s) not dispatched: " + "; ".join(skipped)[:500])
                else:
                    logger.info("QuotaWarden: quota dispatch skipped (cooldown active)")
                # A cooldown skip means jobs were sent recently: nothing missed.
                dispatched = True
            elif quota_dispatcher:
                logger.warning(
                    "QuotaWarden: skipping SQS dispatch because account "
                    "discovery did not succeed in this cycle"
                )
            else:
                logger.warning("QuotaWarden: no SQS queue configured — skipping quota dispatch")
        except Exception as exc:
            # Jobs were not accepted, so this cycle
            # did not dispatch (the start-up catch-up sends them later).
            dispatched = False
            issues.append(f"quota dispatch failed: {exc.__class__.__name__}: {exc}")
            logger.exception("QuotaWarden: error dispatching quota collection to SQS")
        ok = collection_discovery_succeeded(result)
        if ok and result:
            if result.get("accounts_skipped"):
                issues.append(f"{result['accounts_skipped']} account(s) not processed")
            if result.get("access_missing"):
                issues.append(f"{len(result['access_missing'])} account(s) without access")
            if result.get("errors") and not result.get("accounts_skipped"):
                issues.append(f"{len(result['errors'])} error(s) during the cycle")
        if ok and issues:
            logger.warning("QW_CYCLE_PARTIAL: QuotaWarden cycle partly succeeded (source=%s): %s",
                           source, "; ".join(issues))
        elif ok:
            logger.info("QW_CYCLE_OK: QuotaWarden cycle succeeded (source=%s)", source)
        else:
            logger.error("QW_CYCLE_FAILED: QuotaWarden cycle failed (source=%s); retrying with backoff", source)
        if db_client is not None:
            try:
                if ok:
                    state.record_cycle_completed(
                        db_client, source, result, dispatched=dispatched,
                        status="partial" if issues else "ok", issues=issues,
                    )
                else:
                    reason = cycle_error or "account discovery did not succeed"
                    n = state.record_cycle_failed(db_client, source, reason)
                    logger.error("QuotaWarden: %d consecutive failed cycle(s): %s", n, reason)
            except Exception:
                logger.warning("QuotaWarden: could not record cycle result", exc_info=True)
        return ok

    def _catch_up_dispatch() -> None:
        """Send quota jobs the last cycle could not send (queue didn't exist yet).

        On a fresh install the scheduler's first cycle runs before the
        collector stack (and its SQS queue) is deployed, so it discovers
        accounts but dispatches nothing.
        """
        if db_client is None or quota_dispatcher is None:
            return
        try:
            if not state.dispatch_missed(db_client):
                return
            _refresh_direct()
            logger.info("QuotaWarden: last cycle sent no quota jobs — dispatching now")
            dispatch_result = quota_dispatcher.dispatch_all_accounts(source="startup_catchup")
            logger.info(
                "QuotaWarden: dispatched %d accounts, %d jobs to SQS for quota collection",
                dispatch_result.accounts_dispatched,
                dispatch_result.jobs_dispatched,
            )
            state.mark_cycle_dispatched(db_client)
        except Exception:
            logger.exception("QuotaWarden: catch-up quota dispatch failed")

    # ------------------------------------------------------------------
    # Request thread
    # ------------------------------------------------------------------
    tick_seconds = int(getattr(Config, "QUOTAWARDEN_DISPATCH_TICK_SECONDS", 300))
    last_tick = [float("-inf")]

    def _claim_collect_now() -> None:
        try:
            claimed = state.claim_pending_request(db_client)
        except Exception:
            logger.warning("QuotaWarden: could not check Collect Now requests", exc_info=True)
            return
        if not claimed:
            return
        logger.info("QuotaWarden: Collect Now requested — dispatching all accounts now")
        if quota_dispatcher is None:
            collect_event.set()
            return

        def _dispatch_then_cycle() -> None:
            # Its own thread: a fleet-wide dispatch takes minutes (one claim
            # per pair) and must not hold up the AM requests behind it.
            try:
                _refresh_direct()
                quota_dispatcher.dispatch_all_accounts(source="collect_now")
            except Exception:
                logger.exception("QuotaWarden: Collect Now dispatch failed")
            finally:
                collect_event.set()

        threading.Thread(target=_dispatch_then_cycle, name="quotawarden-collect-now",
                         daemon=True).start()

    def _dispatch_tick() -> None:
        if quota_dispatcher is None or time.monotonic() - last_tick[0] < tick_seconds:
            return
        last_tick[0] = time.monotonic()
        try:
            quota_dispatcher.dispatch_due("dispatch_tick")
        except Exception:
            logger.exception("QuotaWarden: dispatch tick failed")

    last_summary = [float("-inf")]

    def _portfolio_summary() -> None:
        """Hourly: recompute the portfolio row from the account summaries."""
        if time.monotonic() - last_summary[0] < _PORTFOLIO_SUMMARY_SECONDS:
            return
        last_summary[0] = time.monotonic()
        from app.services import portfolio_summary
        portfolio_summary.write_portfolio_summary(db_client, Config)

    last_digest = [float("-inf")]

    def _digest() -> None:
        """Hourly: send the Outbox digest (one message per channel)."""
        if digest is None:
            return
        every = int(getattr(Config, "QUOTAWARDEN_DIGEST_INTERVAL_SECONDS", 3600))
        if time.monotonic() - last_digest[0] < every:
            return
        last_digest[0] = time.monotonic()
        digest()

    def _request_poll() -> None:
        from app.services import am_request_queue
        _run_manual_am_requests()
        try:
            am_request_queue.poll(
                db_client, orchestrator, quota_dispatcher, Config,
                workers=int(getattr(Config, "QUOTAWARDEN_REQUEST_WORKERS", 10)),
            )
        except Exception:
            logger.exception("QuotaWarden: error processing AmRequests")
        _claim_collect_now()
        _dispatch_tick()
        try:
            _portfolio_summary()
        except Exception:
            logger.exception("QuotaWarden: portfolio summary failed")
        try:
            _digest()
        except Exception:
            logger.exception("QuotaWarden: digest failed")

    def _requests_loop() -> None:
        while not stop_event.is_set():
            try:
                _leased(state.REQUESTS_LEASE_KEY, _request_poll)
            except Exception:
                logger.exception("QuotaWarden: request thread error")
            if stop_event.wait(timeout=poll_seconds):
                break

    requests_thread = None
    if db_client is not None:
        requests_thread = threading.Thread(
            target=_requests_loop, name="quotawarden-requests", daemon=True,
        )
        requests_thread.start()

    # Start-up: only run if the last completed cycle is older than the interval.
    try:
        if _cycle_due():
            logger.info("QuotaWarden: running start-up cycle")
            _with_lease(_run_cycle, "ecs_scheduler")
        else:
            logger.info("QuotaWarden: last cycle is recent — skipping start-up cycle")
            _with_lease(_catch_up_dispatch)
        while True:
            # A Collect Now claimed by the request thread wakes this loop at once.
            collect_event.wait(timeout=poll_seconds or 0.01)
            if collect_event.is_set():
                collect_event.clear()
                logger.info("QuotaWarden: running requested (Collect Now) cycle")
                ok = bool(_with_lease(_run_cycle, "collect_now"))
                try:
                    state.finish_request(db_client, ok)
                except Exception:
                    logger.warning("QuotaWarden: could not mark Collect Now done", exc_info=True)
                continue
            if stop_event.is_set():
                break
            if _cycle_due():
                logger.info("QuotaWarden: starting scheduled collection cycle")
                _with_lease(_run_cycle, "ecs_scheduler")
    finally:
        stop_event.set()
        if requests_thread is not None:
            requests_thread.join(timeout=60)
    logger.info("QuotaWarden scheduler stopped.")


def start_quotawarden_scheduler(
    app: Flask
) -> threading.Thread | None:
    """Start the single QuotaWarden background scheduler.

    Runs the orchestrator (AM enablement, Health events, drift detection)
    and dispatches quota collection jobs to SQS for parallel Lambda
    processing.
    """
    from app.services.quotawarden_orchestrator import QuotaWardenOrchestrator
    from app.services.health_event_collector import HealthEventCollector
    from app.services.happy_path_processor import HappyPathProcessor
    from app.services.unhappy_path_processor import UnhappyPathProcessor
    from app.services.support_level_detector import SupportLevelDetector
    from app.services.config_compliance_collector import ConfigComplianceCollector
    from app.services.outbox import OutboxSNSPublisher
    from app.services.quota_dispatcher import QuotaDispatcher

    # ENABLE_SCHEDULER is the only on/off switch.
    if not Config.ENABLE_SCHEDULER:
        logger.info("QuotaWarden: ENABLE_SCHEDULER is false — scheduler not started.")
        return None

    db_client = DynamoDBClient()

    jira_client = None
    # Only build a Jira client when a real base URL + token are configured.
    # Example parameter files use literal placeholders (e.g. token="placeholder")
    # which must not be treated as a live destination.
    _jira_base = (Config.JIRA_BASE_URL or "").strip()
    _jira_token = (Config.JIRA_API_TOKEN or "").strip()
    _jira_configured = (
        _jira_base.lower().startswith(("http://", "https://"))
        and _jira_token.lower() not in ("", "placeholder", "todo", "changeme")
    )
    if _jira_configured:
        try:
            from app.clients.jira_client import JiraClient
            jira_client = JiraClient(
                base_url=Config.JIRA_BASE_URL,
                email=Config.JIRA_EMAIL,
                api_token=Config.JIRA_API_TOKEN,
                project_key=Config.JIRA_PROJECT_KEY,
                mode=Config.JIRA_MODE,
                service_desk_id=Config.JIRA_SERVICE_DESK_ID,
                request_type_id=Config.JIRA_REQUEST_TYPE_ID,
            )
        except Exception:
            logger.warning("QuotaWarden: Jira client init failed", exc_info=True)

    # Notifications are queued in the Outbox; the request thread's
    # hourly digest is the only sender.
    sns_publisher = OutboxSNSPublisher(
        db_client,
        health_topic_arn=Config.SNS_HEALTH_TOPIC_ARN,
        alerts_topic_arn=Config.SNS_ALERTS_TOPIC_ARN,
    )

    orchestrator = QuotaWardenOrchestrator(
        db_client=db_client,
        config=Config,
        health_event_collector=HealthEventCollector(db_client),
        happy_path_processor=HappyPathProcessor(db_client),
        unhappy_path_processor=UnhappyPathProcessor(
            db_client, Config.SLACK_WEBHOOK_URL, jira_client, outbox=db_client
        ),
        support_level_detector=SupportLevelDetector(),
        config_compliance_collector=ConfigComplianceCollector(db_client),
        sns_publisher=sns_publisher,
    )

    # QuotaDispatcher for SQS-based fan-out (only if SQS queue configured)
    quota_dispatcher = None
    if Config.SQS_QUEUE_URL:
        quota_dispatcher = QuotaDispatcher(
            sqs_queue_url=Config.SQS_QUEUE_URL,
            db_client=db_client,
            config=Config,
        )

    import functools

    from app.services.digest_sender import send_digests

    sns_client = None
    if Config.SNS_HEALTH_TOPIC_ARN or Config.SNS_ALERTS_TOPIC_ARN:
        sns_client = boto3.client("sns")
    digest = functools.partial(
        send_digests, db_client,
        sns_client=sns_client,
        health_topic_arn=Config.SNS_HEALTH_TOPIC_ARN,
        alerts_topic_arn=Config.SNS_ALERTS_TOPIC_ARN,
        slack_webhook_url=Config.SLACK_WEBHOOK_URL,
        jira_client=jira_client,
        max_items=int(getattr(Config, "QUOTAWARDEN_DIGEST_MAX_ITEMS", 50)),
    )
    interval = Config.QUOTAWARDEN_COLLECTION_INTERVAL
    stop_event = threading.Event()

    thread = threading.Thread(
        target=_quotawarden_loop,
        args=(orchestrator, quota_dispatcher, interval, stop_event),
        kwargs={
            "db_client": db_client,
            "poll_seconds": Config.QUOTAWARDEN_SCHEDULER_POLL_SECONDS,
            "digest": digest,
        },
        name="quotawarden-scheduler",
        daemon=True,
    )
    thread.start()
    logger.info("QuotaWarden scheduler started (interval=%ds)", interval)

    thread.stop_event = stop_event  # type: ignore[attr-defined]
    return thread
