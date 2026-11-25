"""SQS-based dispatcher for Lambda quota collection fan-out.

Dispatches one SQS message per account+region to trigger parallel Lambda workers.
Region-level fan-out ensures each Lambda invocation processes a single region,
avoiding the 900-second timeout for accounts with many enabled regions.

Requirements: 6.1, 6.2, 7.1, 7.2, 7.3, 7.4, 11.4
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Key

from app.config import Config
from app import direct_accounts
from app.models.db_client import DynamoDBClient
from app.services import metrics

logger = logging.getLogger(__name__)


class CooldownUnavailable(RuntimeError):
    """The dispatch cooldown could not be read or parsed; dispatch is blocked."""


@dataclass
class DispatchResult:
    """Result of a dispatch operation."""

    accounts_dispatched: int
    jobs_dispatched: int
    timestamp: str
    batch_calls: int = 0
    source: str = ""
    # Accounts not dispatched this cycle, with the reason. One
    # account's problem does not stop dispatch for every other account.
    skipped_accounts: list = field(default_factory=list)


class QuotaDispatcher:
    """Dispatches quota collection jobs to SQS for Lambda processing.

    Reads account IDs from QuotaWardenAccountConfig and sends one SQS message
    per account using batch sends (up to 10 per batch). Enforces an 8-hour
    cooldown between dispatches.
    """

    # Region statuses that are still collectible. Broader than just
    # enabled/already_enabled so an account is not silently dropped from
    # dispatch when AM is off but quotas are still worth collecting.
    _COLLECTIBLE_REGION_STATUSES = frozenset(
        {
            "enabled",
            "already_enabled",
            "read_only",
            "disabled",
            "not_enabled",
            # AM switched off by the customer doesn't stop quota reads.
            "disabled_outside_quotawarden",
        }
    )
    # Bounded retry for SQS entries rejected in SendMessageBatch.
    _SQS_BATCH_ATTEMPTS = 3

    def __init__(
        self,
        sqs_queue_url: str,
        db_client: DynamoDBClient,
        config: type[Config] | Config = Config,
    ) -> None:
        self._sqs_queue_url = sqs_queue_url
        self._db_client = db_client
        self._config = config
        self._sqs_client = boto3.client("sqs", region_name=config.AWS_REGION)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def check_cooldown(self) -> tuple[bool, int]:
        """Check if the 8-hour cooldown has elapsed since last dispatch.

        Returns:
            (allowed, remaining_seconds) — allowed is True when dispatch is
            permitted; remaining_seconds is 0 when allowed, otherwise the
            number of seconds until the cooldown expires.

        Fails closed: when the cooldown record can't be read or its
        timestamp can't be parsed, dispatch is not allowed and
        remaining_seconds is ``_COOLDOWN_UNKNOWN_RETRY_SECONDS``. Only a
        missing record (no dispatch yet) or a record without a timestamp
        allows dispatch without a cooldown.
        """
        allowed, remaining, _known = self._cooldown_state()
        return (allowed, remaining)

    # Retry hint (seconds) when the cooldown state is unknown.
    _COOLDOWN_UNKNOWN_RETRY_SECONDS = 60

    def _cooldown_state(self) -> tuple[bool, int, bool]:
        """(allowed, remaining_seconds, known); see ``check_cooldown``."""
        cooldown_seconds = self._config.QUOTAWARDEN_COLLECT_COOLDOWN

        try:
            metadata = self._db_client.get_item(
                "QuotaWardenAccountConfig",
                {"account_id": "_dispatch_metadata"},
            )
        except Exception:
            logger.warning(
                "QuotaWarden: could not read the dispatch cooldown record; blocking dispatch",
                exc_info=True,
            )
            return (False, self._COOLDOWN_UNKNOWN_RETRY_SECONDS, False)

        if metadata is None:
            # No previous dispatch recorded — allow immediately
            return (True, 0, True)

        last_ts_str = metadata.get("last_dispatch_timestamp")
        if last_ts_str is None:
            return (True, 0, True)

        try:
            last_dispatch = datetime.fromisoformat(last_ts_str)
            now = datetime.now(timezone.utc)
            elapsed = (now - last_dispatch).total_seconds()
            remaining = int(cooldown_seconds - elapsed)

            if remaining <= 0:
                return (True, 0, True)
            return (False, remaining, True)
        except (ValueError, TypeError, OverflowError):
            # Corrupted timestamp: fail closed. A forced dispatch (startup
            # catch-up) or a corrected item replaces it. The rolling dispatch
            # tick does not use this cooldown, so collection continues.
            logger.warning(
                "QuotaWarden: invalid last_dispatch_timestamp %r in the _dispatch_metadata "
                "item of QuotaWardenAccountConfig; blocking dispatch until it holds an "
                "ISO 8601 timestamp with a time zone",
                str(last_ts_str)[:64],
            )
            return (False, self._COOLDOWN_UNKNOWN_RETRY_SECONDS, False)

    def _queue_backlog(self) -> int:
        """Visible plus in-flight messages on the collector queue (0 if unknown)."""
        try:
            attrs = self._sqs_client.get_queue_attributes(
                QueueUrl=self._sqs_queue_url,
                AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
            ).get("Attributes", {})
            def _count(value) -> int:
                return int(value) if isinstance(value, (int, str)) and str(value).isdigit() else 0

            return _count(attrs.get("ApproximateNumberOfMessages")) + _count(
                attrs.get("ApproximateNumberOfMessagesNotVisible")
            )
        except Exception:
            logger.warning("QuotaWarden: could not read collector queue depth", exc_info=True)
            return 0

    def dispatch_if_allowed(self, source: str = "ecs_scheduler") -> DispatchResult | None:
        """Check the cooldown, then dispatch the pairs that are due.

        Returns None while the cooldown is active. Raises
        ``CooldownUnavailable`` (nothing is dispatched) when the cooldown
        state can't be read, so the caller records a failed dispatch
        instead of a cooldown skip.
        """
        allowed, remaining, known = self._cooldown_state()
        if not known:
            raise CooldownUnavailable("dispatch cooldown state unknown; nothing dispatched")
        if not allowed:
            logger.info(
                "Dispatch cooldown active — %d seconds remaining", remaining
            )
            return None
        return self.dispatch_due(source)

    def dispatch_all_accounts(self, source: str = "ecs_scheduler") -> DispatchResult:
        """Dispatch every collectible pair now (ignores freshness, respects in-flight).

        Not capped by ``QUOTAWARDEN_DISPATCH_MAX_PER_TICK``: a capped call left
        the pairs beyond the cap undispatched until their normal freshness was
        due, and a second forced call would re-send pairs that already
        finished.
        """
        return self.dispatch_due(source, force=True, limit=self._UNCAPPED)

    # Larger than any fleet (accounts x Regions).
    _UNCAPPED = 10_000_000

    # Up to this many named accounts are read item by item.
    _PER_ACCOUNT_READS = 50

    # Read once per dispatch: only the attributes the decision needs.
    _REGION_PROJECTION = (
        "account_id", "region", "am_status", "last_dispatched_at", "in_flight_until",
    )

    def dispatch_due(
        self,
        source: str = "ecs_scheduler",
        *,
        accounts=None,
        pairs=None,
        force: bool = False,
        limit: int | None = None,
    ) -> DispatchResult:
        """Rolling dispatch: one SQS job per due (account, region) pair.

        A pair is due when it was never dispatched or its last
        dispatch is older than ``QUOTAWARDEN_COLLECTION_INTERVAL`` (``force``
        skips this check). A pair whose ``in_flight_until`` is in the future is
        never sent, even with ``force``. Each pair is claimed with a
        conditional UpdateItem on its RegionConfig row before it is sent, so
        two schedulers can't send the same pair inside its in-flight window.
        One pair or account never blocks the others, and there is no
        queue-backlog gate.

        ``accounts`` limits the dispatch to those account IDs; ``pairs`` to
        those (account_id, region) tuples. Oldest pairs go first, at most
        ``limit`` (default ``QUOTAWARDEN_DISPATCH_MAX_PER_TICK``) per call.
        """
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        now_epoch = int(now_dt.timestamp())
        backlog = self._queue_backlog()
        if backlog:
            logger.info("QuotaWarden: %d quota job(s) queued or in flight", backlog)
        # An empty region allowlist dispatches nothing.
        region_allowlist = frozenset(
            getattr(self._config, "REGION_ALLOWLIST", frozenset())
        )
        if not region_allowlist:
            logger.warning(
                "REGION_ALLOWLIST is empty — no quota jobs dispatched "
                "(fail-closed). Set it to the regions to collect."
            )
            return DispatchResult(0, 0, now, source=source)
        pair_set = None
        if pairs is not None:
            pair_set = {(str(a), str(r)) for a, r in pairs}
            wanted = {a for a, _ in pair_set}
        elif accounts is not None:
            wanted = {str(a) for a in accounts}
        else:
            wanted = None
        # Only active registry accounts get jobs (fail-closed: a registry
        # read failure raises and nothing is dispatched).
        if wanted is not None and len(wanted) <= self._PER_ACCOUNT_READS:
            # Per-account dispatch (after an account's orchestration, Collect
            # Now): one index lookup each instead of listing the registry.
            active_ids = set()
            for account_id in wanted:
                public = direct_accounts.get_public(self._db_client, account_id)
                if public and public.get("status") == direct_accounts.STATUS_ACTIVE:
                    active_ids.add(account_id)
        else:
            active_ids = {
                str(i.get("account_id") or "")
                for i in direct_accounts.list_public(
                    self._db_client, direct_accounts.STATUS_ACTIVE
                )
            }
        active_ids.discard("")
        account_ids = sorted(active_ids if wanted is None else active_ids & wanted)
        if not account_ids:
            logger.warning("No active registry accounts to dispatch")
            return DispatchResult(0, 0, now, source=source)
        # An account whose role or trust is gone is
        # paused, not dispatched into retries and the DLQ.
        paused = self._access_missing(account_ids, per_account=wanted is not None)
        if paused:
            logger.warning(
                "QW_DISPATCH_PAUSED: %d account(s) without access (role or trust missing): %s",
                len(paused), ", ".join(sorted(paused)),
            )
        account_ids = [a for a in account_ids if a not in paused]
        rows_by_account = self._region_rows(account_ids, use_scan=wanted is None)
        interval = int(getattr(self._config, "QUOTAWARDEN_COLLECTION_INTERVAL", 86400))
        due_before = (now_dt - timedelta(seconds=interval)).isoformat()
        configuration_errors: list[str] = []
        skipped_unprocessed: list[str] = []
        candidates: list[tuple[str, str, str]] = []
        collectible_accounts = 0
        in_flight = 0
        for account_id in account_ids:
            rows = rows_by_account.get(account_id)
            if isinstance(rows, Exception):
                configuration_errors.append(
                    f"{account_id}: region configuration read failed: {rows}"
                )
                continue
            if not rows:
                # Never processed by the orchestrator (new or stale): skipped,
                # never fatal for the batch.
                skipped_unprocessed.append(account_id)
                continue
            collectible = [
                r for r in rows
                if r.get("am_status") in self._COLLECTIBLE_REGION_STATUSES
                and r.get("region") in region_allowlist
            ]
            if not collectible:
                configuration_errors.append(
                    f"{account_id}: no collectible/allowlisted regions configured"
                )
                continue
            collectible_accounts += 1
            for row in collectible:
                region = str(row["region"])
                if pair_set is not None and (account_id, region) not in pair_set:
                    continue
                if self._epoch(row.get("in_flight_until")) >= now_epoch:
                    in_flight += 1
                    continue
                last = str(row.get("last_dispatched_at") or "")
                if not force and last and last >= due_before:
                    continue
                candidates.append((last, account_id, region))
        if skipped_unprocessed:
            logger.warning(
                "Skipping %d account(s) with no region configuration (never "
                "processed by the orchestrator — stale/orphaned or not yet "
                "discovered): %s%s",
                len(skipped_unprocessed), ", ".join(sorted(skipped_unprocessed)[:20]),
                " ..." if len(skipped_unprocessed) > 20 else "",
            )
        if configuration_errors:
            logger.warning(
                "QW_DISPATCH_ACCOUNT_SKIPPED: %d account(s) not dispatched: %s",
                len(configuration_errors), "; ".join(configuration_errors),
            )
            if not collectible_accounts:
                metrics.dispatch_skipped(len(configuration_errors))
                raise RuntimeError(
                    "Quota dispatch blocked by incomplete region configuration "
                    "(no account could be dispatched): " + "; ".join(configuration_errors)
                )
        if in_flight:
            logger.info("QuotaWarden: %d pair(s) still in flight — not re-sent", in_flight)
        candidates.sort()
        cap = limit if limit is not None else int(
            getattr(self._config, "QUOTAWARDEN_DISPATCH_MAX_PER_TICK", 2000)
        )
        if len(candidates) > cap:
            logger.info(
                "QuotaWarden: %d pair(s) due, sending the oldest %d this tick",
                len(candidates), cap,
            )
            candidates = candidates[:cap]
        in_flight_until = now_epoch + int(
            getattr(self._config, "QUOTAWARDEN_JOB_INFLIGHT_SECONDS", 3600)
        )
        jobs: list[dict[str, str]] = []
        for _last, account_id, region in candidates:
            job_id = f"{now}#{uuid.uuid4().hex[:8]}"
            if self._claim(account_id, region, now, now_epoch, in_flight_until, job_id):
                jobs.append({
                    "account_id": account_id,
                    "region": region,
                    "credential_source": "direct",
                    # Lets the collector acknowledge
                    # a redelivered copy of a job it already finished.
                    "job_id": job_id,
                })
        total_sent = 0
        batch_calls = 0
        rejected: list[dict[str, str]] = []
        for i in range(0, len(jobs), 10):
            batch = jobs[i : i + 10]
            try:
                sent, failed = self._send_batch_jobs(batch, source=source)
            except Exception:
                logger.warning("QuotaWarden: SQS batch send failed", exc_info=True)
                sent, failed = 0, batch
            total_sent += sent
            rejected.extend(failed)
            batch_calls += 1
        for job in rejected:
            self._release(job)
            configuration_errors.append(
                f"{job['account_id']}: SQS rejected the {job['region']} job "
                f"after {self._SQS_BATCH_ATTEMPTS} attempts"
            )
        if rejected:
            logger.warning("QW_DISPATCH_REJECTED: %d job(s) released for the next tick", len(rejected))
        sent_accounts = {
            j["account_id"] for j in jobs
            if j not in rejected
        }
        # The web Collect Now cooldown reads this row; the frequent dispatch
        # tick and per-account dispatches don't reset it.
        if wanted is None and source != "dispatch_tick" and total_sent:
            self._db_client.put_item(
                "QuotaWardenAccountConfig",
                {
                    "account_id": "_dispatch_metadata",
                    "config_key": "last_dispatch_timestamp",
                    "last_dispatch_timestamp": now,
                    "source": source,
                    "accounts_dispatched": len(sent_accounts),
                    "jobs_dispatched": total_sent,
                },
            )
        logger.info(
            "Dispatched %d accounts, %d jobs in %d batch(es) [source=%s]",
            len(sent_accounts), total_sent, batch_calls, source,
        )
        # Alarm <StackName>-dispatch-skipped (monitoring stack).
        metrics.dispatch_skipped(len(configuration_errors))
        return DispatchResult(
            accounts_dispatched=len(sent_accounts),
            jobs_dispatched=total_sent,
            timestamp=now,
            batch_calls=batch_calls,
            source=source,
            skipped_accounts=list(configuration_errors),
        )

    @staticmethod
    def _epoch(value) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def _access_missing(self, account_ids: list[str], *, per_account: bool = False) -> set[str]:
        """Account IDs whose AccountConfig says ``access_status = access_missing``.

        One projected scan for a whole-fleet dispatch, a GetItem per account
        for a small named set.
        """
        if per_account and len(account_ids) <= self._PER_ACCOUNT_READS:
            missing = set()
            for account_id in account_ids:
                row = self._db_client.get_item(
                    "QuotaWardenAccountConfig", {"account_id": account_id}
                ) or {}
                if row.get("access_status") == "access_missing":
                    missing.add(account_id)
            return missing
        wanted = set(account_ids)
        rows = self._db_client.scan_projected(
            "QuotaWardenAccountConfig", ("account_id", "access_status")
        )
        return {
            str(r.get("account_id")) for r in rows
            if r.get("account_id") in wanted and r.get("access_status") == "access_missing"
        }

    def _region_rows(self, account_ids: list[str], *, use_scan: bool) -> dict:
        """RegionConfig rows per account (an Exception value = read failed).

        All accounts: one projected scan (a scan failure raises for the whole
        dispatch). Named accounts: one Query each.
        """
        out: dict = {}
        if use_scan:
            wanted = set(account_ids)
            try:
                rows = self._db_client.scan_projected(
                    "QuotaWardenRegionConfig", self._REGION_PROJECTION
                )
            except Exception as exc:
                raise RuntimeError(
                    "Quota dispatch blocked by incomplete region configuration: "
                    f"region configuration read failed: {exc}"
                ) from exc
            for row in rows:
                if row.get("account_id") in wanted:
                    out.setdefault(row["account_id"], []).append(row)
            return out
        for account_id in account_ids:
            try:
                out[account_id] = self._db_client.query(
                    "QuotaWardenRegionConfig", Key("account_id").eq(account_id)
                )
            except Exception as exc:  # noqa: BLE001 - recorded per account
                out[account_id] = exc
        return out

    def _claim(
        self, account_id: str, region: str, now: str, now_epoch: int,
        in_flight_until: int, job_id: str,
    ) -> bool:
        """Conditionally mark a pair in flight. False when another task has it."""
        try:
            return bool(self._db_client.update_item_conditional(
                "QuotaWardenRegionConfig",
                {"account_id": account_id, "region": region},
                "SET last_dispatched_at = :t, in_flight_until = :u, dispatch_job_id = :j",
                "attribute_exists(account_id) AND "
                "(attribute_not_exists(in_flight_until) OR in_flight_until < :now)",
                {":t": now, ":u": in_flight_until, ":j": job_id, ":now": now_epoch},
            ))
        except Exception:
            logger.warning(
                "QuotaWarden: could not claim %s %s — not sent", account_id, region,
                exc_info=True,
            )
            return False

    def _release(self, job: dict) -> None:
        """Undo a claim whose message never reached the queue (due next tick)."""
        try:
            self._db_client.update_item_conditional(
                "QuotaWardenRegionConfig",
                {"account_id": job["account_id"], "region": job["region"]},
                "REMOVE in_flight_until, last_dispatched_at",
                "dispatch_job_id = :j",
                {":j": job["job_id"]},
            )
        except Exception:
            logger.warning(
                "QuotaWarden: could not release the claim on %s %s",
                job["account_id"], job["region"], exc_info=True,
            )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_region_config_status(
        self, account_id: str
    ) -> tuple[int, list[str]]:
        """Read an account's QuotaWardenRegionConfig rows.

        A query failure RAISES rather than returning an empty list.
        Returning [] on error was indistinguishable from "no regions" and let
        a transient read error silently shrink an account's region coverage
        while the dispatch still reported success.

        Returns:
            (total_rows, collectible_regions) — total_rows is the number of
            RegionConfig rows that exist for the account (0 means the
            orchestrator has never processed it); collectible_regions is the
            subset whose am_status is collectible.

        Raises:
            RuntimeError: If the RegionConfig query fails.
        """
        try:
            rows = self._db_client.query(
                "QuotaWardenRegionConfig",
                Key("account_id").eq(account_id),
            )
        except Exception as exc:
            raise RuntimeError(
                f"Failed to query region config for {account_id}: {exc}"
            ) from exc
        collectible = [
            r["region"] for r in rows
            if r.get("am_status") in self._COLLECTIBLE_REGION_STATUSES
        ]
        return len(rows), collectible

    def _get_am_enabled_regions(self, account_id: str) -> list[str]:
        """Get collectible regions for an account from QuotaWardenRegionConfig.

        Thin wrapper over :meth:`_get_region_config_status` kept for backward
        compatibility with existing callers/tests.

        Returns:
            List of region strings whose status is collectible.

        Raises:
            RuntimeError: If the RegionConfig query fails.
        """
        _total, collectible = self._get_region_config_status(account_id)
        return collectible

    def _send_batch_jobs(
        self, jobs: list[dict[str, str]], source: str = "ecs_scheduler"
    ) -> tuple[int, list[dict[str, str]]]:
        """Send up to 10 account+region job messages in a single SQS batch.

        Rejected entries are retried (only those IDs), at most
        ``_SQS_BATCH_ATTEMPTS`` times. Returns (sent, jobs still rejected).
        """
        now = datetime.now(timezone.utc).isoformat()
        entries = []
        by_id: dict[str, dict[str, str]] = {}
        for index, job in enumerate(jobs):
            message_body = json.dumps({
                "account_id": job["account_id"],
                "region": job["region"],
                # Advisory hint for the Lambda; the collector's local
                # account registry remains the source of truth.
                "credential_source": job.get("credential_source", "direct"),
                "job_id": job.get("job_id") or now,
                "dispatch_timestamp": now,
                "source": source,
            })
            entry_id = f"j{index}"
            by_id[entry_id] = job
            entries.append({"Id": entry_id, "MessageBody": message_body})
        total_successful = 0
        pending = entries
        for attempt in range(1, self._SQS_BATCH_ATTEMPTS + 1):
            response = self._sqs_client.send_message_batch(
                QueueUrl=self._sqs_queue_url,
                Entries=pending,
            )
            successful = response.get("Successful", [])
            failed = response.get("Failed", [])
            total_successful += len(successful)
            if not failed:
                return total_successful, []
            failed_ids = {entry.get("Id") for entry in failed}
            pending = [entry for entry in pending if entry["Id"] in failed_ids]
            logger.warning(
                "SQS batch send attempt %d/%d rejected %d entries",
                attempt, self._SQS_BATCH_ATTEMPTS, len(pending),
            )
        return total_successful, [by_id[e["Id"]] for e in pending]
