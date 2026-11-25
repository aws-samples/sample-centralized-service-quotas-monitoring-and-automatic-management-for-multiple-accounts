"""QuotaWarden Orchestrator — main coordinator for quota management.

Discovers the registered accounts, detects support levels, enables Automatic
Management, collects Health events, and routes events to the appropriate
path processor (happy or unhappy).

This is the scheduled entry point for all QuotaWarden operations.

Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 2.1, 3.1, 3.2, 3.3, 3.4, 3.5
"""

from __future__ import annotations

import logging
import os
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from collections.abc import Mapping
from typing import Any

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from app import direct_accounts
from app.config import Config
from app.direct_role_mapping import DirectRoleMappingError, validate_entry
from app.models.db_client import DynamoDBClient
from app.services import am_policy
from app.services.config_compliance_collector import ConfigComplianceCollector
from app.services.happy_path_processor import HappyPathProcessor
from app.services import notification_gate as gate
from app.services.notification_gate import (
    MAX_DELIVERY_ATTEMPTS,
    channels_to_retry,
    event_version,
    is_too_old,
)
from app.services.health_event_collector import HealthEventCollector
from app.services.quota_event_text import (
    CollectorReadings, action_text, event_kind, headline, utilization_text,
)
from app.services.quota_assessor import QuotaAssessor
from app.services.sns_publisher import SNSPublisher
from app.services.support_level_detector import SupportLevelDetector
from app.services.unhappy_path_processor import UnhappyPathProcessor

logger = logging.getLogger(__name__)

_ACCESS_MISSING_CODES = frozenset({
    "AccessDenied", "AccessDeniedException", "ExpiredToken", "ExpiredTokenException",
    "ResourceNotFoundException", "UnauthorizedException",
})


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None) or {}
    return str((response.get("Error") or {}).get("Code", ""))


def _setting(config: Any, name: str, default, kind=int):
    """A numeric Config value, or *default* when unset or not a number."""
    value = getattr(config, name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        return kind(value)
    except (TypeError, ValueError):
        return default


def _flag(config: Any, name: str) -> bool:
    value = getattr(config, name, False)
    if isinstance(value, bool):
        return value
    return isinstance(value, str) and value.strip().lower() in ("1", "true", "yes", "on")


_EXTERNAL_ID_REFUSED_CODES = frozenset({"AccessDenied", "AccessDeniedException"})


def _kms_client(region: str):
    """KMS client used to decrypt registry ExternalIds (patched in tests)."""
    return boto3.client(
        "kms",
        region_name=region,
        config=BotoConfig(connect_timeout=10, read_timeout=30, retries={"max_attempts": 3}),
    )


def _is_access_missing(exc: Exception) -> bool:
    """Credentials refused, as opposed to a transient or config error."""
    return _error_code(exc) in _ACCESS_MISSING_CODES


def collection_discovery_succeeded(summary: object) -> bool:
    """Return whether this cycle completed its account discovery boundary.

    SQS dispatch must only run after account discovery
    succeeded in the same cycle. A failed discovery must not fan out stale
    accounts (which would turn one lookup failure into many retries and hide
    the original error).
    """
    return (
        isinstance(summary, Mapping)
        and summary.get("discovery_succeeded") is True
    )


class QuotaWardenOrchestrator:
    """Main coordinator that ties all QuotaWarden services together."""

    def __init__(
        self,
        db_client: DynamoDBClient,
        config: Config,
        health_event_collector: HealthEventCollector,
        happy_path_processor: HappyPathProcessor,
        unhappy_path_processor: UnhappyPathProcessor,
        support_level_detector: SupportLevelDetector,
        quota_assessor: QuotaAssessor | None = None,
        config_compliance_collector: ConfigComplianceCollector | None = None,
        sns_publisher: SNSPublisher | None = None,
    ) -> None:
        self._db_client = db_client
        self._config = config
        self._health_event_collector = health_event_collector
        self._happy_path_processor = happy_path_processor
        self._unhappy_path_processor = unhappy_path_processor
        self._support_level_detector = support_level_detector
        self._quota_assessor = quota_assessor or QuotaAssessor(db_client)
        self._config_compliance_collector = config_compliance_collector
        self._sns_publisher = sns_publisher
        self._session_cache: OrderedDict[str, boto3.Session] = OrderedDict()
        self._session_cache_lock = __import__("threading").Lock()
        self._direct_entries: dict[str, Any] = {}
        self._init_row_cache()

    def _init_row_cache(self) -> None:
        import threading
        # Guards the summary counters bumped from worker threads; the
        # cycle replaces it with its own lock (see run_collection_cycle).
        self._summary_lock = threading.RLock()
        # Per-account cache of the RegionConfig rows (one Query per
        # account) and the AccountConfig row, filled by _process_account.
        self._row_cache: dict[str, dict[str, Any]] = {}
        self._row_cache_lock = threading.Lock()


    # Maximum number of assumed sessions to keep in memory.
    # With 20 parallel workers, 50 gives comfortable headroom while
    # preventing unbounded memory growth with many accounts.
    _MAX_SESSION_CACHE_SIZE = 50

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run_collection_cycle(self, on_account_done=None, progress=None) -> dict[str, Any]:
        """Main scheduled entry point.

        ``on_account_done(account_id)`` is called after each account
        that was processed successfully (the scheduler dispatches its quota
        jobs right away); ``progress(total, done)`` at most every 10 accounts
        or 30 seconds, and at the end. Their exceptions are logged, never
        fatal.

        1. Discover the active accounts in the account registry.
        2. For each account:
           a. Assume into the account (cached session).
           b. Detect support level and store in DynamoDB.
           c. Enable Automatic Management if not already enabled.
           d. If support level != "basic": collect Health events.
           e. Classify each event and route to happy/unhappy processor.
        3. Return a summary dict with counts.

        Returns
        -------
        dict[str, Any]
            Summary with keys: ``accounts_discovered``,
            ``accounts_processed``, ``accounts_skipped``,
            ``events_collected``, ``happy_path_count``,
            ``unhappy_path_count``, ``errors``.
        """
        # Clear session cache at the start of each cycle
        self._session_cache.clear()

        summary: dict[str, Any] = {
            "accounts_discovered": 0,
            "accounts_processed": 0,
            "accounts_skipped": 0,
            "events_collected": 0,
            "happy_path_count": 0,
            "unhappy_path_count": 0,
            "config_rules_compliant": 0,
            "sns_published_count": 0,
            "sns_failed_count": 0,
            # Gates downstream SQS dispatch. Only set True once
            # account discovery has completed successfully in this cycle.
            "discovery_succeeded": False,
            "errors": [],
        }

        # Step 1: Discover accounts
        try:
            account_ids = self.discover_accounts()
        except Exception as exc:
            logger.error("Failed to discover accounts: %s", exc)
            summary["errors"].append(f"Account discovery failed: {exc}")
            return summary

        summary["accounts_discovered"] = len(account_ids)
        summary["discovery_succeeded"] = True
        logger.info("Discovered %d trusting accounts", len(account_ids))

        # Step 2: Process accounts in parallel
        # Uses ThreadPoolExecutor for account-level parallelism.
        # With ~5 s per account and 20 workers, 1,000 accounts take about
        # 1,000 / 20 * 5 s = ~4 minutes.
        max_account_workers = getattr(self._config, "QUOTAWARDEN_ACCOUNT_WORKERS", 20)
        import threading
        summary_lock = threading.RLock()
        self._summary_lock = summary_lock

        total = len(account_ids)
        progress_state = {"done": 0, "reported": 0, "at": time.monotonic()}

        def _report(force: bool = False) -> None:
            if progress is None:
                return
            with summary_lock:
                done = progress_state["done"]
                if not force and (
                    done - progress_state["reported"] < 10
                    and time.monotonic() - progress_state["at"] < 30
                ):
                    return
                progress_state["reported"] = done
                progress_state["at"] = time.monotonic()
            try:
                progress(total, done)
            except Exception:
                logger.warning("QuotaWarden: could not record cycle progress", exc_info=True)

        def _process_account_safe(account_id: str) -> None:
            try:
                _process_account_inner(account_id)
            finally:
                with summary_lock:
                    progress_state["done"] += 1
                _report()

        def _process_account_inner(account_id: str) -> None:
            """Process a single account with error handling (thread-safe)."""
            try:
                self._process_account(account_id, summary, summary_lock)
                with summary_lock:
                    summary["accounts_processed"] += 1
                if on_account_done is not None:
                    try:
                        on_account_done(account_id)
                    except Exception:
                        logger.warning(
                            "QuotaWarden: per-account dispatch failed for %s", account_id,
                            exc_info=True,
                        )
            except ClientError as exc:
                error_code = exc.response.get("Error", {}).get("Code", "")
                with summary_lock:
                    if error_code == "AccessDeniedException":
                        logger.warning(
                            "AccessDeniedException for account %s — skipping",
                            account_id,
                        )
                        summary["accounts_skipped"] += 1
                        summary["errors"].append(
                            f"AccessDenied for account {account_id}"
                        )
                    else:
                        logger.error(
                            "Error processing account %s: %s", account_id, exc
                        )
                        summary["accounts_skipped"] += 1
                        summary["errors"].append(
                            f"Error for account {account_id}: {error_code}"
                        )
            except Exception as exc:
                with summary_lock:
                    logger.error(
                        "Unexpected error processing account %s: %s",
                        account_id,
                        exc,
                    )
                    summary["accounts_skipped"] += 1
                    summary["errors"].append(
                        f"Unexpected error for account {account_id}: {exc}"
                    )

        with ThreadPoolExecutor(max_workers=max_account_workers) as executor:
            futures = {
                executor.submit(_process_account_safe, account_id): account_id
                for account_id in account_ids
            }
            for future in as_completed(futures):
                pass
        _report(force=True)

        logger.info(
            "Collection cycle complete: %d processed, %d skipped, "
            "%d events, %d happy, %d unhappy, "
            "%d compliant, "
            "%d sns published, %d sns failed",
            summary["accounts_processed"],
            summary["accounts_skipped"],
            summary["events_collected"],
            summary["happy_path_count"],
            summary["unhappy_path_count"],
            summary["config_rules_compliant"],
            summary["sns_published_count"],
            summary["sns_failed_count"],
        )


        return summary

    def process_single_account(self, account_id: str) -> dict[str, Any]:
        """Run the orchestrator pipeline for one registered, active account.

        Used by per-account Collect Now. Returns that account's summary.
        Raises ValueError when the account is not active in the registry.
        """
        public = direct_accounts.get_public(self._db_client, account_id)
        if not public or public.get("status") != direct_accounts.STATUS_ACTIVE:
            raise ValueError(f"Account {account_id} is not active in the account registry")
        direct_prefix = getattr(self._config, "DIRECT_ROLE_NAME_PREFIX", "QuotaWarden-Direct-")
        entry = validate_entry(
            account_id, public.get("role_arn"), "-", direct_prefix,
            name=public.get("name"), am_mode=public.get("am_mode"),
        )
        self._direct_entries = {**self._direct_entries, account_id: entry}
        import threading
        summary: dict[str, Any] = {
            "accounts_discovered": 1, "accounts_processed": 0, "accounts_skipped": 0,
            "events_collected": 0, "happy_path_count": 0, "unhappy_path_count": 0,
            "config_rules_compliant": 0, "sns_published_count": 0, "sns_failed_count": 0,
            "discovery_succeeded": True, "errors": [],
        }
        self._process_account(account_id, summary, threading.Lock())
        summary["accounts_processed"] = 1
        return summary

    def discover_accounts(self) -> list[str]:
        """Return the IDs of the active accounts in the account registry.

        Only these accounts are monitored. Each one is tagged with
        ``credential_source="direct"`` in QuotaWardenAccountConfig.
        """
        return self._discover_direct_accounts(set())

    def _discover_direct_accounts(self, already_seen: set[str]) -> list[str]:
        """Tag and return the active registry accounts.

        Sets credential_source="direct", direct_role_arn and, when the
        registry item has a ``name``, customer_name. Stamps direct_since once
        (preserved on subsequent cycles). Reads only the public registry
        fields: the ExternalId is never read here or persisted.

        A registry read failure raises, so the cycle records a failed
        discovery and dispatches nothing. Paused, removed and invalid items
        are not monitored.
        """
        direct_prefix = getattr(
            self._config, "DIRECT_ROLE_NAME_PREFIX", "QuotaWarden-Direct-"
        )
        items = direct_accounts.list_public(
            self._db_client, direct_accounts.STATUS_ACTIVE
        )
        entries: dict[str, Any] = {}
        for item in items:
            account_id = str(item.get("account_id") or "")
            try:
                # The ExternalId is checked when the role is assumed; a
                # placeholder validates the account, role ARN and prefix.
                entries[account_id] = validate_entry(
                    account_id, item.get("role_arn"), "-", direct_prefix,
                    name=item.get("name"), am_mode=item.get("am_mode"),
                )
            except DirectRoleMappingError as exc:
                logger.error("QW_REGISTRY_INVALID: skipping account %s: %s", account_id, exc)
        self._direct_entries = dict(entries)

        now = datetime.now(timezone.utc).isoformat()
        discovered: list[str] = []
        for account_id, entry in entries.items():
            existing = self._db_client.get_item(
                "QuotaWardenAccountConfig", {"account_id": account_id}
            )
            direct_since = (existing or {}).get("direct_since") or now
            # The map name is written only when set, so an absent name
            # leaves an existing customer_name alone.
            self._update_account_config(
                account_id,
                credential_source="direct",
                direct_role_arn=entry.role_arn,
                direct_since=direct_since,
                customer_name=entry.name or None,
            )
            if account_id not in already_seen:
                discovered.append(account_id)
        return discovered

    def enable_auto_management(
        self, account_id: str, session: boto3.Session
    ) -> str:
        """Enable Automatic Management in "Notify and Auto-Adjust" mode.

        Uses ``get_auto_management_configuration`` to check current status,
        then ``start_auto_management`` to enable if not already active.

        Returns
        -------
        str
            ``"enabled"``, ``"already_enabled"``, ``"read_only"``,
            or ``"error"``.
        """
        now = datetime.now(timezone.utc).isoformat()

        try:
            sq_client = session.client("service-quotas")

            # Check if already enabled
            try:
                config = sq_client.get_auto_management_configuration()
                opt_status = config.get("OptInStatus", "")
                opt_type = config.get("OptInType", "")
                if opt_status == "ENABLED":
                    logger.info(
                        "Automatic Management already enabled for account %s "
                        "(mode: %s)",
                        account_id,
                        opt_type,
                    )
                    self._update_account_config(
                        account_id,
                        auto_management_status="enabled",
                        auto_management_mode=opt_type.lower() if opt_type else "notify_and_auto_adjust",
                        last_updated=now,
                    )
                    return "already_enabled"
            except ClientError as exc:
                error_code = exc.response.get("Error", {}).get("Code", "")
                if error_code == "AccessDeniedException":
                    logger.info(
                        "Account %s: ReadOnly role — cannot check/enable "
                        "Automatic Management",
                        account_id,
                    )
                    self._update_account_config(
                        account_id,
                        auto_management_status="read_only",
                        auto_management_mode="requires_power_user",
                        last_updated=now,
                    )
                    return "read_only"
                if error_code not in (
                    "NoSuchResourceException",
                    "OptInNotFoundException",
                ):
                    raise
                # Not enabled yet — proceed to enable

            # Observe mode / kill switch change nothing.
            block_reason = am_policy.auto_changes_blocked()
            opt_in_type = am_policy.default_opt_in_type()
            if block_reason:
                logger.info(
                    "Account %s: AM not enabled; would enable %s but %s",
                    account_id, opt_in_type, block_reason,
                )
                self._update_account_config(
                    account_id,
                    auto_management_status="not_enabled",
                    last_updated=now,
                )
                return "not_enabled"

            # Enable via StartAutoManagement
            try:
                sq_client.start_auto_management(
                    OptInLevel="ACCOUNT",
                    OptInType=opt_in_type,
                )
                logger.info(
                    "Enabled Automatic Management (%s) for account %s",
                    opt_in_type,
                    account_id,
                )
                self._update_account_config(
                    account_id,
                    auto_management_status="enabled",
                    auto_management_mode=am_policy.mode_label(opt_in_type),
                    enablement_timestamp=now,
                    last_updated=now,
                )
                # Log remediation event to DynamoDB for dashboard visibility
                self._log_remediation_event(
                    account_id,
                    "AM Enabled",
                    "Automatic Management was not configured. "
                    f"QuotaWarden enabled it in {opt_in_type} mode.",
                    now,
                )
                return "enabled"

            except ClientError as exc:
                error_code = exc.response.get("Error", {}).get("Code", "")
                if error_code in (
                    "IllegalArgumentException",
                    "OptInAlreadyExistsException",
                ):
                    # Already enabled — treat as success
                    logger.info(
                        "Automatic Management already enabled for account %s",
                        account_id,
                    )
                    self._update_account_config(
                        account_id,
                        auto_management_status="enabled",
                        auto_management_mode="notify_and_auto_adjust",
                        last_updated=now,
                    )
                    return "already_enabled"

                if error_code == "AccessDeniedException":
                    logger.info(
                        "Account %s: insufficient permissions to enable "
                        "Automatic Management",
                        account_id,
                    )
                    self._update_account_config(
                        account_id,
                        auto_management_status="read_only",
                        auto_management_mode="requires_power_user",
                        last_updated=now,
                    )
                    return "read_only"
                raise

        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code", "")
            logger.error(
                "Failed to enable Automatic Management for account %s "
                "(%s): %s",
                account_id,
                error_code,
                exc,
            )
            self._update_account_config(
                account_id,
                auto_management_status="error",
                last_updated=now,
            )
            return "error"
        except Exception as exc:
            logger.error(
                "Unexpected error enabling Automatic Management for "
                "account %s: %s",
                account_id,
                exc,
            )
            self._update_account_config(
                account_id,
                auto_management_status="error",
                last_updated=now,
            )
            return "error"

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_assumed_session(self, account_id: str) -> boto3.Session:
        """Get a cached boto3 Session assumed into *account_id* with the customer role.

        Caches sessions per account_id within a single collection cycle
        to avoid redundant ``sts:AssumeRole`` calls.

        Parameters
        ----------
        account_id:
            The AWS account ID to assume into.

        Returns
        -------
        boto3.Session
            A session with temporary credentials for the target account.

        Raises
        ------
        ClientError
            If ``sts:AssumeRole`` fails (e.g. AccessDenied).
        ValueError
            If the account is not active in the account registry, its
            entry is invalid, or its ExternalId can't be decrypted.
        """
        if account_id in self._session_cache:
            return self._session_cache[account_id]

        # Only active registry accounts are reachable: we assume their
        # customer role with a mandatory ExternalId (fail closed).
        session = self._assume_direct_session(account_id)

        with self._session_cache_lock:
            # Evict oldest entries if cache is at capacity
            while len(self._session_cache) >= self._MAX_SESSION_CACHE_SIZE:
                self._session_cache.popitem(last=False)
            self._session_cache[account_id] = session
        return session

    def _assume_direct_session(self, account_id: str) -> boto3.Session:
        """Assume into *account_id* by directly assuming its registered
        customer cross-account role.

        The role ARN and ExternalId come from the account registry
        (``direct_accounts.get_entry``: active, valid and decrypted, else
        ValueError before any STS call). The ExternalId is mandatory and
        always passed on ``sts:AssumeRole`` (confused-deputy protection).
        During a two-phase rotation an AccessDenied with the current
        ExternalId is retried once with the previous one.
        """
        try:
            entry = direct_accounts.get_entry(
                self._db_client, account_id, _kms_client(self._config.AWS_REGION)
            )
        except DirectRoleMappingError as exc:
            raise ValueError(str(exc)) from None

        # Synthetic load-test stacks only: fake clients, never STS. A refused
        # guard raises QW_FAKE_AWS_REFUSED and never falls back to STS.
        if os.environ.get("QW_FAKE_AWS") == "1":
            from app.services import fake_aws
            fake_aws.assert_allowed([account_id], Config.STACK_NAME)
            return fake_aws.FakeSession(account_id, self._config.AWS_REGION)

        # An empty value means the default (STS rejects an empty session name).
        session_name = getattr(
            self._config, "DIRECT_ROLE_SESSION_NAME", ""
        ) or "quotawarden-direct"
        sts_client = boto3.client(
            "sts",
            region_name=self._config.AWS_REGION,
            config=BotoConfig(
                connect_timeout=10,
                read_timeout=30,
                retries={"max_attempts": 3},
            ),
        )

        def _assume(external_id: str) -> dict:
            return sts_client.assume_role(
                RoleArn=entry.role_arn,
                RoleSessionName=session_name,
                ExternalId=external_id,  # MANDATORY
                DurationSeconds=3600,
            )

        try:
            response = _assume(entry.external_id)
        except ClientError as exc:
            if not entry.external_id_prev or _error_code(exc) not in _EXTERNAL_ID_REFUSED_CODES:
                raise
            logger.warning("QW_EXTERNAL_ID_FALLBACK account=%s", account_id)
            response = _assume(entry.external_id_prev)
        creds = response["Credentials"]
        return boto3.Session(
            aws_access_key_id=creds["AccessKeyId"],
            aws_secret_access_key=creds["SecretAccessKey"],
            aws_session_token=creds["SessionToken"],
            region_name=self._config.AWS_REGION,
        )

    def _discover_regions(
        self, account_id: str, session: boto3.Session
    ) -> list[str]:
        """Discover enabled regions for an account.

        Calls ``ec2.describe_regions(AllRegions=True)`` to get all regions
        including opt-in status, then filters to enabled ones for processing.
        Stores both enabled and all regions on QuotaWardenAccountConfig.
        Falls back to ``['us-east-1']`` on any error.

        Parameters
        ----------
        account_id:
            The AWS account ID.
        session:
            A boto3 Session assumed into the account.

        Returns
        -------
        list[str]
            List of enabled region codes to process.
        """
        try:
            ec2_client = session.client("ec2", region_name=self._config.AWS_REGION)
            response = ec2_client.describe_regions(AllRegions=True)
            all_regions_raw = response.get("Regions", [])

            # Separate enabled vs opt-in-not-enabled
            enabled = []
            opt_in_not_enabled = []
            for r in all_regions_raw:
                name = r.get("RegionName", "")
                status = r.get("OptInStatus", "")
                if not name:
                    continue
                if status == "not-opted-in":
                    opt_in_not_enabled.append(name)
                else:
                    enabled.append(name)

            if not enabled:
                enabled = [self._config.AWS_REGION]

            # Store opt-in regions in QuotaWardenRegionConfig as "not_opted_in"
            now = datetime.now(timezone.utc).isoformat()
            for region in opt_in_not_enabled:
                # Write only when the stored status differs.
                if (self._cached_region_row(account_id, region) or {}).get("am_status") == "not_opted_in":
                    continue
                self._update_region_config(
                    account_id,
                    region,
                    am_status="not_opted_in",
                    am_mode="",
                    compliance_status="not_applicable",
                    compliance_annotation="Region not enabled on account",
                    last_checked=now,
                    last_updated=now,
                )

        except Exception as exc:
            # A failed region read is not "the
            # account has one region". Keep the last known list (or the
            # partner's allowlist) and say the list is unconfirmed.
            error_code = (
                exc.response.get("Error", {}).get("Code", "") if isinstance(exc, ClientError)
                else type(exc).__name__
            )
            discovery_status = (
                "access_denied" if error_code in ("UnauthorizedOperation", "AccessDenied", "AccessDeniedException")
                else "failed"
            )
            previous = ""
            try:
                previous = (self._db_client.get_item(
                    "QuotaWardenAccountConfig", {"account_id": account_id}) or {}).get("enabled_regions", "")
            except Exception:
                previous = ""
            allowlist = [r.strip() for r in (self._config.QUOTAWARDEN_REGIONS or "").split(",") if r.strip()]
            if previous:
                enabled, source = [r for r in str(previous).split(",") if r], "last known list"
            elif allowlist:
                enabled, source = allowlist, "configured region allowlist"
            else:
                enabled, source = [self._config.AWS_REGION], "home region only"
            opt_in_not_enabled = []
            logger.warning(
                "QW_REGION_DISCOVERY_FAILED: account %s ec2.describe_regions %s (%s); using %s (%d regions)",
                account_id, discovery_status, error_code, source, len(enabled),
            )
            self._update_account_config(
                account_id,
                region_discovery_status=discovery_status,
                region_discovery_error=f"{error_code}: using {source}"[:200],
            )
        else:
            self._update_account_config(account_id, region_discovery_status="ok", region_discovery_error="")
            discovery_status = "ok"
        # Apply region filter. AM and compliance stay inside the
        # collected regions (REGION_ALLOWLIST) unless QUOTAWARDEN_REGIONS
        # says otherwise.
        regions_filter = self._config.QUOTAWARDEN_REGIONS or ",".join(
            sorted(getattr(self._config, "REGION_ALLOWLIST", ()) or ())
        )
        if regions_filter:
            allowed = {
                r.strip()
                for r in regions_filter.split(",")
                if r.strip()
            }
            effective = [r for r in enabled if r in allowed]
            if not effective:
                # Never fall back to the home
                # region. It may be outside the allowlist, and AM must stay
                # inside the regions the partner chose.
                logger.warning(
                    "QW_NO_ALLOWED_REGIONS: account %s has no enabled region in the "
                    "allowlist (%s); no AM change and no collection for it",
                    account_id, ",".join(sorted(allowed)),
                )
        else:
            effective = enabled

        # Store on account config (only a confirmed list replaces the stored one)
        if discovery_status == "ok":
            self._update_account_config(
                account_id,
                enabled_regions=",".join(effective),
                all_regions=",".join(sorted(effective + opt_in_not_enabled)),
            )

        logger.info(
            "Account %s: %d enabled regions, %d effective regions, %d opt-in regions",
            account_id,
            len(enabled),
            len(effective),
            len(opt_in_not_enabled),
        )
        return effective

    def _process_region(
        self, account_id: str, session: boto3.Session, region: str,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """Run :meth:`_process_region_am` and attach the AM configuration.

        The result carries ``am_config`` (``OptInStatus``, ``OptInType``,
        ``error``), the state after any change QuotaWarden made, so the
        compliance check does not read it again. It is absent when the state
        is unknown.
        """
        am_config: dict[str, str] = {}
        result = self._process_region_am(account_id, session, region, mode, am_config)
        if am_config and isinstance(result, dict):
            result = dict(result, am_config=dict(am_config))
        return result

    def _process_region_am(
        self, account_id: str, session: boto3.Session, region: str,
        mode: str | None, am_config: dict,
    ) -> dict[str, str]:
        """Enable AM in a single region and store result in QuotaWardenRegionConfig.

        Creates a regional ``service-quotas`` client from the same session
        credentials with a different ``region_name``.

        Parameters
        ----------
        account_id:
            The AWS account ID.
        session:
            A boto3 Session assumed into the account.
        region:
            The AWS region code to process.

        Returns
        -------
        dict[str, str]
            Dict with ``region``, ``am_status``, ``am_mode``.
        """
        now = datetime.now(timezone.utc).isoformat()

        # Check enforce flag — if not enforced, only record status, don't enable
        region_config = self._cached_region_row(account_id, region)
        # Only an explicit enforce=True lets QuotaWarden correct drift or
        # turn AM back on after someone else turned it off. enforce=False means
        # "never touch this region". Unset means "enable once if not configured".
        enforce = am_policy.enforce_is_explicit(region_config)
        enforce_disabled = (region_config or {}).get("enforce") is False
        block_reason = am_policy.auto_changes_blocked(mode)
        previous_status = (region_config or {}).get("am_status", "")
        # The desired mode is the configured
        # mode (deployment or per-customer tag), or one chosen by hand with
        # Enable. A mode seen on first contact is not adopted as
        # "desired", so the customer's own choice is never reverted unless
        # enforce is set explicitly.
        manual_desired = (
            (region_config or {}).get("desired_mode", "")
            if (region_config or {}).get("desired_mode_source") == "manual" else ""
        )

        try:
            sq_client = session.client(
                "service-quotas",
                region_name=region,
                config=BotoConfig(
                    connect_timeout=5,
                    read_timeout=10,
                    retries={"max_attempts": 1},
                ),
            )

            # Check if already enabled
            try:
                config = sq_client.get_auto_management_configuration()
                opt_status = config.get("OptInStatus", "")
                opt_type = config.get("OptInType", "")
                am_config.update(
                    OptInStatus=config.get("OptInStatus", "DISABLED"),
                    OptInType=opt_type, error="",
                )
                if opt_status == "ENABLED":
                    current_mode = opt_type.lower() if opt_type else "notify_and_auto_adjust"
                    if manual_desired:
                        desired_mode = manual_desired
                    elif am_policy.expected_opt_in_type(mode):
                        desired_mode = am_policy.mode_label(am_policy.expected_opt_in_type(mode))
                    else:
                        desired_mode = ""  # observe: whatever the customer set
                    # Mode drift: only with an explicit enforce, and compared
                    # as OptInTypes (labels differ between API and storage).
                    is_mode_drifted = bool(
                        enforce
                        and desired_mode
                        and am_policy.opt_in_type_for(current_mode, mode)
                        != am_policy.opt_in_type_for(desired_mode, mode)
                    )

                    if is_mode_drifted and block_reason:
                        logger.warning(
                            "Account %s region %s: mode drift (current=%s, desired=%s) "
                            "not corrected: %s",
                            account_id, region, current_mode, desired_mode, block_reason,
                        )
                        self._update_region_config(
                            account_id,
                            region,
                            am_status="already_enabled",
                            am_mode=current_mode,
                            compliance_annotation=(
                                f"Mode drift: {current_mode} (desired {desired_mode}); "
                                f"not corrected: {block_reason}"
                            ),
                            last_checked=now,
                            last_updated=now,
                        )
                        return {
                            "region": region,
                            "am_status": "already_enabled",
                            "am_mode": current_mode,
                        }

                    if is_mode_drifted:
                        opt_in_type = am_policy.opt_in_type_for(desired_mode, mode)
                        logger.warning(
                            "Account %s region %s: MODE DRIFT detected — "
                            "current=%s, desired=%s. Correcting.",
                            account_id,
                            region,
                            current_mode,
                            desired_mode,
                        )
                        try:
                            sq_client.stop_auto_management()
                        except ClientError:
                            pass
                        start_error = self._start_am_with_retry(sq_client, opt_in_type)
                        if start_error:
                            am_config.update(OptInStatus="DISABLED", OptInType="", error="")
                            # AM is now off. Never record it as enabled; alert.
                            self._update_region_config(
                                account_id,
                                region,
                                am_status="error",
                                am_mode="",
                                compliance_status="non_compliant",
                                compliance_annotation=(
                                    f"Drift correction stopped AM but could not start it "
                                    f"again ({opt_in_type}): {start_error}"
                                ),
                                last_checked=now,
                                last_updated=now,
                            )
                            self._raise_am_alert(
                                account_id,
                                region,
                                "AM Drift Correction Failed",
                                f"QuotaWarden stopped Automatic Management in {region} to change "
                                f"its mode from {current_mode} to {desired_mode}, but starting it "
                                f"again failed after retries: {start_error}. AM is OFF in this "
                                f"region until it is enabled again.",
                                now,
                            )
                            return {"region": region, "am_status": "error", "am_mode": ""}
                        am_config.update(OptInStatus="ENABLED", OptInType=opt_in_type, error="")
                        self._update_region_config(
                            account_id,
                            region,
                            am_status="enabled",
                            am_mode=desired_mode,
                            compliance_status="compliant",
                            compliance_annotation=f"Mode drift corrected from {current_mode} to {desired_mode}",
                            last_checked=now,
                            last_updated=now,
                        )
                        self._log_remediation_event(
                            account_id,
                            f"Mode Drift Corrected ({region})",
                            f"AM mode was '{current_mode}' in {region}. "
                            f"QuotaWarden corrected it to {desired_mode}.",
                            now,
                            region=region,
                        )
                        return {
                            "region": region,
                            "am_status": "enabled",
                            "am_mode": desired_mode,
                        }

                    # No drift — record current state
                    logger.info(
                        "Account %s region %s: AM already enabled (mode: %s)",
                        account_id,
                        region,
                        opt_type,
                    )
                    self._update_region_config(
                        account_id,
                        region,
                        am_status="already_enabled",
                        am_mode=current_mode,
                        last_checked=now,
                        last_updated=now,
                    )
                    return {
                        "region": region,
                        "am_status": "already_enabled",
                        "am_mode": current_mode,
                    }
            except ClientError as exc:
                error_code = exc.response.get("Error", {}).get("Code", "")
                if error_code in ("NoSuchResourceException", "OptInNotFoundException"):
                    am_config.update(OptInStatus="DISABLED", OptInType="", error="")
                else:
                    am_config.update(OptInStatus="UNKNOWN", OptInType="", error=f"{error_code}: {exc}")
                if error_code == "AccessDeniedException":
                    logger.info(
                        "Account %s region %s: ReadOnly — cannot check/enable AM",
                        account_id,
                        region,
                    )
                    self._update_region_config(
                        account_id,
                        region,
                        am_status="read_only",
                        am_mode="requires_power_user",
                        last_checked=now,
                        last_updated=now,
                    )
                    return {
                        "region": region,
                        "am_status": "read_only",
                        "am_mode": "requires_power_user",
                    }
                if error_code not in (
                    "NoSuchResourceException",
                    "OptInNotFoundException",
                ):
                    raise

            # Skip enablement if the partner set enforce=False for this region
            if enforce_disabled:
                logger.info(
                    "Account %s region %s: AM not enabled, enforce=False — skipping",
                    account_id,
                    region,
                )
                self._update_region_config(
                    account_id,
                    region,
                    am_status="disabled",
                    am_mode="",
                    last_checked=now,
                    last_updated=now,
                )
                return {
                    "region": region,
                    "am_status": "disabled",
                    "am_mode": "",
                }

            # OptInType comes from the stored desired mode, else the
            # deployment default (NotifyOnly unless the partner chose
            # notify_and_adjust).
            opt_in_type = am_policy.opt_in_type_for(manual_desired, mode)
            mode_label = am_policy.mode_label(opt_in_type)

            # Observe mode or kill switch: record what would happen, change nothing.
            if block_reason:
                logger.info(
                    "Account %s region %s: AM not enabled; would enable %s but %s",
                    account_id, region, opt_in_type, block_reason,
                )
                self._update_region_config(
                    account_id,
                    region,
                    am_status="not_enabled",
                    am_mode="",
                    compliance_annotation=f"Would enable AM ({opt_in_type}); {block_reason}",
                    last_checked=now,
                    last_updated=now,
                )
                return {"region": region, "am_status": "not_enabled", "am_mode": ""}

            # AM was on and someone turned it off outside QuotaWarden. Respect
            # that unless the partner explicitly set enforce=True; alert once.
            if previous_status in ("enabled", "already_enabled") and not enforce:
                logger.warning(
                    "Account %s region %s: AM was turned off outside QuotaWarden; "
                    "not re-enabling (enforce is not set)",
                    account_id, region,
                )
                self._update_region_config(
                    account_id,
                    region,
                    am_status="disabled_outside_quotawarden",
                    am_mode="",
                    compliance_status="non_compliant",
                    compliance_annotation=(
                        "AM was turned off outside QuotaWarden. Not re-enabled: set "
                        "enforce for this region to have QuotaWarden turn it back on."
                    ),
                    last_checked=now,
                    last_updated=now,
                )
                self._raise_am_alert(
                    account_id,
                    region,
                    "AM Turned Off Outside QuotaWarden",
                    f"Automatic Management was turned off in {region}. QuotaWarden did not "
                    f"turn it back on because enforce is not set for this region.",
                    now,
                )
                return {"region": region, "am_status": "disabled_outside_quotawarden", "am_mode": ""}
            if previous_status == "disabled_outside_quotawarden" and not enforce:
                self._update_region_config(account_id, region, last_checked=now)
                return {"region": region, "am_status": "disabled_outside_quotawarden", "am_mode": ""}

            try:
                sq_client.start_auto_management(
                    OptInLevel="ACCOUNT",
                    OptInType=opt_in_type,
                )
                am_config.update(OptInStatus="ENABLED", OptInType=opt_in_type, error="")
                logger.info(
                    "Account %s region %s: enabled AM (%s)",
                    account_id,
                    region,
                    opt_in_type,
                )
                self._update_region_config(
                    account_id,
                    region,
                    am_status="enabled",
                    am_mode=mode_label,
                    enablement_timestamp=now,
                    last_checked=now,
                    last_updated=now,
                )
                if previous_status in ("enabled", "already_enabled", "disabled_outside_quotawarden"):
                    title, text = (
                        f"AM Re-enabled ({region})",
                        f"Automatic Management was turned off in {region}. enforce is set, "
                        f"so QuotaWarden turned it back on in {opt_in_type} mode.",
                    )
                else:
                    title, text = (
                        f"AM Enabled ({region})",
                        f"Automatic Management was not configured in {region}. "
                        f"QuotaWarden enabled it in {opt_in_type} mode.",
                    )
                self._log_remediation_event(account_id, title, text, now, region=region)
                return {
                    "region": region,
                    "am_status": "enabled",
                    "am_mode": mode_label,
                }
            except ClientError as exc:
                error_code = exc.response.get("Error", {}).get("Code", "")
                if error_code in (
                    "IllegalArgumentException",
                    "OptInAlreadyExistsException",
                ):
                    am_config.clear()  # actual mode unknown: compliance reads it
                    self._update_region_config(
                        account_id,
                        region,
                        am_status="already_enabled",
                        am_mode="notify_and_auto_adjust",
                        last_checked=now,
                        last_updated=now,
                    )
                    return {
                        "region": region,
                        "am_status": "already_enabled",
                        "am_mode": "notify_and_auto_adjust",
                    }
                if error_code == "AccessDeniedException":
                    self._update_region_config(
                        account_id,
                        region,
                        am_status="read_only",
                        am_mode="requires_power_user",
                        last_checked=now,
                        last_updated=now,
                    )
                    return {
                        "region": region,
                        "am_status": "read_only",
                        "am_mode": "requires_power_user",
                    }
                raise

        except Exception as exc:
            error_msg = str(exc)
            if not am_config:
                am_config.update(OptInStatus="UNKNOWN", OptInType="", error=error_msg)
            # Treat HTTP 408, 5xx, and throttling as transient — don't write error status
            is_transient = any(t in error_msg for t in ("408", "500", "502", "503", "504", "TooManyRequests", "Throttl", "timed out", "timeout"))
            if is_transient:
                logger.warning(
                    "Account %s region %s: transient error (will retry next cycle): %s",
                    account_id,
                    region,
                    exc,
                )
                # Keep previous good status if it exists, otherwise mark as not_enabled
                existing_status = (region_config or {}).get("am_status", "")
                if existing_status in ("already_enabled", "enabled"):
                    # Previously known enabled — keep it, just update last_checked
                    self._update_region_config(
                        account_id, region, last_checked=now,
                    )
                    return {"region": region, "am_status": existing_status, "am_mode": (region_config or {}).get("am_mode", "")}
                else:
                    # No previous good status — mark as not enabled
                    self._update_region_config(
                        account_id, region,
                        am_status="not_enabled",
                        last_checked=now,
                    )
                    return {"region": region, "am_status": "not_enabled", "am_mode": ""}

            logger.error(
                "Account %s region %s: AM enablement error: %s",
                account_id,
                region,
                exc,
            )
            self._update_region_config(
                account_id,
                region,
                am_status="error",
                last_checked=now,
                last_updated=now,
            )
            return {"region": region, "am_status": "error", "am_mode": ""}

    # ------------------------------------------------------------------
    # Manual Enable/Disable AM, queued by the web tier
    # ------------------------------------------------------------------

    def process_pending_am_requests(self) -> int:
        """Run every queued manual AM request. Returns how many were processed."""
        from app.services import am_requests

        processed = 0
        for account_id, region in am_requests.pending_keys(self._db_client):
            row = am_requests.claim(self._db_client, account_id, region)
            if row is None:
                # Not pending any more (done, or claimed elsewhere) — tidy the index.
                current = self._db_client.get_item(
                    am_requests.REGION_TABLE, {"account_id": account_id, "region": region}
                ) or {}
                if current.get("pending_status") not in ("pending", "running"):
                    am_requests.drop(self._db_client, account_id, region)
                continue
            action = row.get("pending_action", "")
            requested_by = row.get("pending_requested_by", "dashboard")
            try:
                ok, result = self.apply_manual_am_action(account_id, region, action, requested_by)
            except Exception as exc:  # never let one request stop the loop
                logger.exception("Manual AM %s failed for %s %s", action, account_id, region)
                ok, result = False, f"Failed: {exc.__class__.__name__}"
            am_requests.finish(self._db_client, account_id, region, ok, result)
            processed += 1
        return processed

    def apply_manual_am_action(
        self, account_id: str, region: str, action: str, requested_by: str
    ) -> tuple[bool, str]:
        """Enable or disable AM in one region on behalf of *requested_by*."""
        blocked = am_policy.manual_changes_blocked()
        if blocked:
            return False, blocked
        requested_mode = ""
        if action.startswith("enable_"):
            requested_mode = am_policy.normalize_mode(action[len("enable_"):])
            if requested_mode not in (am_policy.MODE_NOTIFY_ONLY, am_policy.MODE_NOTIFY_AND_ADJUST):
                return False, f"Unknown action {action!r}"
            action = "enable"
        if action not in ("enable", "disable"):
            return False, f"Unknown action {action!r}"

        try:
            session = self._assume_direct_session(account_id)
        except ValueError as exc:
            return False, str(exc)

        sq_client = session.client("service-quotas", region_name=region)
        now = datetime.now(timezone.utc).isoformat()
        region_config = self._db_client.get_item(
            "QuotaWardenRegionConfig", {"account_id": account_id, "region": region}
        ) or {}
        not_enabled_codes = ("NoSuchResourceException", "OptInNotFoundException")

        if action == "disable":
            try:
                sq_client.stop_auto_management()
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code not in not_enabled_codes:
                    return False, f"Failed to disable AM: {code}"
            # Disable also turns enforcement off, so the next cycle
            # doesn't turn AM back on.
            self._update_region_config(
                account_id, region, am_status="disabled", am_mode="",
                enforce=False, desired_mode="", desired_mode_source="",
                compliance_annotation=f"AM disabled by {requested_by}",
                last_checked=now, last_updated=now,
            )
            # requested_by can be an email address, so it is not logged.
            logger.info("Manual AM disable for %s %s", account_id, region)
            return True, f"AM disabled by {requested_by}"

        if requested_mode:
            opt_in_type = am_policy.opt_in_type_for(requested_mode)
        else:
            cfg = self._db_client.get_item("QuotaWardenAccountConfig", {"account_id": account_id}) or {}
            manual = region_config.get("desired_mode") if region_config.get("desired_mode_source") == "manual" else ""
            opt_in_type = am_policy.opt_in_type_for(manual, cfg.get("am_mode_effective"))
        try:
            sq_client.stop_auto_management()
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code not in not_enabled_codes:
                return False, f"Failed to stop AM before enabling: {code}"
        start_error = self._start_am_with_retry(sq_client, opt_in_type)
        if start_error:
            self._update_region_config(
                account_id, region, am_status="error", am_mode="",
                compliance_annotation=f"Manual enable failed: {start_error}",
                last_checked=now, last_updated=now,
            )
            return False, "Failed to enable AM"
        label = am_policy.mode_label(opt_in_type)
        self._update_region_config(
            account_id, region, am_status="enabled", am_mode=label,
            desired_mode=label, desired_mode_source="manual",
            enablement_timestamp=now, compliance_status="compliant",
            compliance_annotation=f"AM enabled in {opt_in_type} mode by {requested_by}",
            last_checked=now, last_updated=now,
        )
        logger.info("Manual AM enable (%s) for %s %s", opt_in_type, account_id, region)
        return True, f"AM enabled ({opt_in_type}) by {requested_by}"

    # Retry delays for StartAutoManagement after a drift-correction stop.
    _AM_START_RETRY_DELAYS = (2.0, 5.0, 10.0)

    def _start_am_with_retry(self, sq_client: Any, opt_in_type: str) -> str | None:
        """Call StartAutoManagement with backoff. Return None on success, else the last error."""
        last_error = ""
        for attempt, delay in enumerate((0.0, *self._AM_START_RETRY_DELAYS)):
            if delay:
                time.sleep(delay)
            try:
                sq_client.start_auto_management(OptInLevel="ACCOUNT", OptInType=opt_in_type)
                return None
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code in ("IllegalArgumentException", "OptInAlreadyExistsException"):
                    return None
                last_error = f"{code or 'ClientError'}: {exc}"
            except Exception as exc:  # network/timeouts
                last_error = str(exc)
            logger.warning("StartAutoManagement attempt %d failed: %s", attempt + 1, last_error)
        return last_error or "unknown error"

    def _raise_am_alert(
        self, account_id: str, region: str, title: str, description: str, timestamp: str
    ) -> None:
        """Record an AM problem on the dashboard and publish it to the alerts topic."""
        self._log_remediation_event(account_id, f"{title} ({region})", description, timestamp, region=region)
        if not self._sns_publisher:
            return
        try:
            message = SNSPublisher.build_message(
                event_type="quotawarden_am_alert",
                account_id=account_id,
                customer_name=self._get_customer_name(account_id),
                service="Service Quotas",
                quota_name="Automatic Management",
                description=description,
                severity="critical",
                region=region,
            )
            self._sns_publisher.publish("alerts", message, f"QuotaWarden [{region}]: {title}"[:100])
        except Exception as exc:
            logger.error("Failed to publish AM alert for account %s: %s", account_id, exc)

    # ------------------------------------------------------------------
    # Per-account row cache and attribute-level writes
    # ------------------------------------------------------------------

    _REGION_CHANGE_FIELDS = (
        "am_status", "am_mode", "compliance_status", "enforce",
        "desired_mode", "desired_mode_source",
    )

    def _cache_lock(self):
        lock = getattr(self, "_row_cache_lock", None)
        if lock is None:
            self._init_row_cache()
            lock = self._row_cache_lock
        return lock

    def _load_row_cache(self, account_id: str) -> None:
        """One RegionConfig Query and one AccountConfig read for the account."""
        from boto3.dynamodb.conditions import Key

        entry: dict[str, Any] = {}
        try:
            items = self._db_client.query(
                "QuotaWardenRegionConfig", Key("account_id").eq(account_id)
            )
            if isinstance(items, list):
                entry["regions"] = {
                    str(i.get("region", "")): dict(i) for i in items if i.get("region")
                }
        except Exception:
            logger.warning("Could not read the RegionConfig rows of %s", account_id, exc_info=True)
        try:
            row = self._db_client.get_item(
                "QuotaWardenAccountConfig", {"account_id": account_id}
            )
            if row is None or isinstance(row, dict):
                entry["account"] = dict(row) if row else None
        except Exception:
            logger.warning("Could not read the AccountConfig row of %s", account_id, exc_info=True)
        with self._cache_lock():
            self._row_cache[account_id] = entry

    def _drop_row_cache(self, account_id: str) -> None:
        with self._cache_lock():
            self._row_cache.pop(account_id, None)

    def _cached_region_row(self, account_id: str, region: str) -> dict | None:
        """The cached RegionConfig row (None when absent), else one get_item."""
        with self._cache_lock():
            regions = self._row_cache.get(account_id, {}).get("regions")
            if regions is not None:
                row = regions.get(region)
                return dict(row) if row else None
        return self._db_client.get_item(
            "QuotaWardenRegionConfig", {"account_id": account_id, "region": region}
        )

    def _cached_account_row(self, account_id: str) -> dict | None:
        """The cached AccountConfig row (None when absent), else one get_item."""
        with self._cache_lock():
            entry = self._row_cache.get(account_id, {})
            if "account" in entry:
                row = entry["account"]
                return dict(row) if row else None
        return self._db_client.get_item(
            "QuotaWardenAccountConfig", {"account_id": account_id}
        )

    def _write_if_changed(
        self,
        table: str,
        key: dict,
        existing: dict | None,
        fields: dict,
        *,
        defaults: dict,
        change_fields,
    ) -> dict:
        """put_item_if_changed semantics with attribute-level writes.

        When the row is new or a change field differs, SET the given fields
        that differ (defaults with if_not_exists on a new row). Otherwise
        refresh only last_checked. Attributes written by others (the
        collector's coverage_*) are never overwritten. Returns the merged row.
        """
        fields = {k: v for k, v in fields.items() if v is not None}
        merged = dict(existing) if existing else {**defaults, **key}
        merged.update(fields)
        if existing is None or any(
            DynamoDBClient._values_differ(existing.get(f), merged.get(f))
            for f in change_fields
        ):
            self._db_client.update_fields(
                table, key, fields, existing=existing,
                create_defaults=None if existing else defaults,
            )
        elif fields.get("last_checked"):
            try:
                self._db_client.update_fields(
                    table, key, {"last_checked": fields["last_checked"]}, existing=existing,
                )
            except Exception:
                logger.debug("last_checked refresh failed on %s %s", table, key)
        return merged

    def _update_region_config(
        self, account_id: str, region: str, **fields: str | None
    ) -> None:
        """Update fields on the QuotaWardenRegionConfig record.

        Writes only when the row is new or am_status, am_mode,
        compliance_status, enforce or the desired mode changed, and then
        only the attributes that differ. Otherwise refreshes last_checked.
        """
        key = {"account_id": account_id, "region": region}
        existing = self._cached_region_row(account_id, region)
        merged = self._write_if_changed(
            "QuotaWardenRegionConfig", key, existing, fields,
            defaults={
                "am_status": "disabled",
                "am_mode": "",
                "compliance_status": "not_applicable",
                "compliance_annotation": "",
                "enablement_timestamp": "",
                "last_checked": "",
                "last_updated": "",
            },
            change_fields=self._REGION_CHANGE_FIELDS,
        )
        with self._cache_lock():
            regions = self._row_cache.get(account_id, {}).get("regions")
            if regions is not None:
                regions[region] = merged

    def _process_account(
        self, account_id: str, summary: dict[str, Any], summary_lock=None
    ) -> None:
        """Process one account with its RegionConfig/AccountConfig rows cached."""
        self._load_row_cache(account_id)
        try:
            self._process_account_body(account_id, summary, summary_lock)
        finally:
            self._drop_row_cache(account_id)

    def _process_account_body(
        self, account_id: str, summary: dict[str, Any], summary_lock=None
    ) -> None:
        """Process a single account through the full QuotaWarden pipeline.

        Parameters
        ----------
        account_id:
            The AWS account ID.
        summary:
            The running summary dict (mutated in place, thread-safe with lock).
        summary_lock:
            Optional threading.Lock for thread-safe summary mutations.
        """
        import contextlib

        @contextlib.contextmanager
        def _lock():
            if summary_lock:
                summary_lock.acquire()
                try:
                    yield
                finally:
                    summary_lock.release()
            else:
                yield

        now = datetime.now(timezone.utc).isoformat()

        # 2a. Get assumed session (cached). Record
        # whether access works, so dispatch pauses while it doesn't.
        try:
            session = self._get_assumed_session(account_id)
        except Exception as exc:
            if _is_access_missing(exc):
                self._update_account_config(
                    account_id, access_status="access_missing",
                    access_error=f"Credentials refused: {_error_code(exc) or type(exc).__name__}"[:200],
                    access_checked_at=now,
                )
                logger.error("QW_ACCESS_MISSING: account %s: %s", account_id, exc)
            raise
        self._update_account_config(account_id, access_status="ok", access_error="", access_checked_at=now)

        # 2b. Detect support level
        support_level = self._support_level_detector.detect_support_level(
            session
        )
        self._update_account_config(
            account_id,
            support_level=support_level,
            last_checked=now,
            last_updated=now,
        )
        logger.info(
            "Account %s support level: %s", account_id, support_level
        )

        # 2c. Discover regions
        regions = self._discover_regions(account_id, session)
        # The AM mode for this customer (account map am_mode, else deployment).
        mode = am_policy.effective_mode(
            getattr((getattr(self, "_direct_entries", None) or {}).get(account_id), "am_mode", "")
            or None
        )
        self._update_account_config(account_id, am_mode_effective=mode)

        # 2d. Enable AM across all regions in parallel
        max_workers = getattr(self._config, "QUOTAWARDEN_REGION_WORKERS", 10)
        region_results: list[dict[str, str]] = []
        # The AM configuration read by _process_region, reused for
        # compliance so each region is read once per cycle.
        am_configs: dict[str, dict] = {}

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(
                    self._process_region, account_id, session, region, mode
                ): region
                for region in regions
            }
            for future in as_completed(futures):
                region = futures[future]
                try:
                    result = future.result()
                    region_results.append(result)
                    if isinstance(result, dict) and isinstance(result.get("am_config"), dict):
                        am_configs[region] = result["am_config"]

                    # SNS publish for newly enabled regions
                    if result.get("am_status") == "enabled":
                        customer_name = self._get_customer_name(account_id)
                        self._publish_sns(
                            "remediation",
                            "am_re_enabled",
                            account_id,
                            customer_name,
                            "Service Quotas",
                            "Automatic Management",
                            f"AM enabled in region {region} "
                            f"({am_policy.opt_in_type_for(result.get('am_mode'), mode)} mode).",
                            summary,
                            region=region,
                        )
                except Exception as exc:
                    logger.error(
                        "Account %s region %s: thread error: %s",
                        account_id,
                        region,
                        exc,
                    )
                    with _lock():
                        summary["errors"].append(
                            f"Region {region} error for {account_id}: {exc}"
                        )

        # Also update the account-level AM status from the primary region
        primary_result = next(
            (r for r in region_results if r.get("region") == self._config.AWS_REGION),
            region_results[0] if region_results else None,
        )
        if primary_result:
            self._update_account_config(
                account_id,
                auto_management_status=primary_result.get("am_status", ""),
                auto_management_mode=primary_result.get("am_mode", ""),
                last_updated=now,
            )

        # 2d2. Spend in regions QuotaWarden does not scan.
        self._maybe_check_region_gap(account_id, session, region_results)

        # 2e. Collect compliance across all regions
        if self._config_compliance_collector:
            try:
                if hasattr(self._config_compliance_collector, "collect_compliance_all_regions"):
                    compliance_result = (
                        self._config_compliance_collector.collect_compliance_all_regions(
                            account_id, session, regions,
                            expected_mode=am_policy.expected_opt_in_type(mode),
                            am_configs=am_configs,
                        )
                    )
                else:
                    # Fallback to single-region compliance
                    compliance_result = (
                        self._config_compliance_collector.collect_compliance(
                            account_id, session
                        )
                    )

                agg_status = compliance_result.get("aggregate_compliance_status",
                                                    compliance_result.get("compliance_status", ""))
                if agg_status == "compliant":
                    summary.setdefault("config_rules_compliant", 0)
                    summary["config_rules_compliant"] += 1
                elif agg_status == "non_compliant":
                    customer_name_for_compliance = self._get_customer_name(account_id)
                    # Find non-compliant regions for SNS
                    # Alert when a region becomes non-compliant, not
                    # on every cycle it stays that way.
                    non_compliant_regions = compliance_result.get(
                        "newly_non_compliant_regions",
                        compliance_result.get("non_compliant_regions", []),
                    )
                    for nc_region in non_compliant_regions:
                        self._publish_sns(
                            "compliance",
                            "non_compliant",
                            account_id,
                            customer_name_for_compliance,
                            "AWS Config",
                            "AM Compliance Rule",
                            f"AM non-compliant in region {nc_region}",
                            summary,
                            region=nc_region,
                        )
                    if not non_compliant_regions and "newly_non_compliant_regions" not in compliance_result:
                        self._publish_sns(
                            "compliance",
                            "non_compliant",
                            account_id,
                            customer_name_for_compliance,
                            "AWS Config",
                            "AM Compliance Rule",
                            compliance_result.get("annotation", "Non-compliant"),
                            summary,
                        )
            except Exception as exc:
                logger.error(
                    "Account %s: Config compliance collection failed: %s",
                    account_id,
                    exc,
                )
                with _lock():
                    summary["errors"].append(
                        f"Config compliance error for {account_id}: {exc}"
                    )

        # 2g. The monthly AM-coverage assessment runs in the quota collector
        #, not here.

        # 2h. Collect Health events (skip basic support accounts)
        if support_level == "basic":
            logger.info(
                "Account %s has basic support — skipping Health event "
                "collection",
                account_id,
            )
            return

        self._route_events(account_id, session, summary, summary_lock)

    def _route_events(
        self,
        account_id: str,
        session: boto3.Session,
        summary: dict[str, Any],
        summary_lock=None,
    ) -> None:
        """Collect one account's quota Health events and route/notify them."""
        import contextlib

        @contextlib.contextmanager
        def _lock():
            if summary_lock:
                summary_lock.acquire()
                try:
                    yield
                finally:
                    summary_lock.release()
            else:
                yield

        # Incremental poll since the last successful one; a full poll
        # when there is none or it is older than HEALTH_FULL_POLL_DAYS.
        poll_started = datetime.now(timezone.utc)
        since = self._health_since(account_id, poll_started)
        if since is None:
            events = self._health_event_collector.collect_events(account_id, session)
        else:
            events = self._health_event_collector.collect_events(account_id, session, since=since)
        if getattr(self._health_event_collector, "last_collect_ok", False) is True:
            try:
                self._update_account_config(account_id, health_polled_at=poll_started.isoformat())
            except Exception:
                logger.warning("Could not store health_polled_at for %s", account_id, exc_info=True)
        with _lock():
            summary["events_collected"] += len(events)

        # 2i. Classify and route each event
        customer_name = self._get_customer_name(account_id)
        # Latest collector readings, loaded only if an event
        # arrives without a utilization value.
        readings = CollectorReadings(self._db_client, account_id)
        max_age_days = int(
            getattr(self._config, "QUOTAWARDEN_MAX_EVENT_AGE_DAYS", 7) or 0
        )

        touched: set[str] = set()
        for event in events:
            type_code = (
                event.get("type_code", "")
                or event.get("eventTypeCode", "")
            )
            is_auto = HealthEventCollector.is_auto_adjustable(event)
            classification = HealthEventCollector.classify_event(
                type_code, is_auto
            )

            try:
                # Notify only for a new/changed event version,
                # claimed atomically, and never for events older than the
                # configured max age. Unchanged events just refresh the record.
                details = HealthEventCollector.parse_event_details(event)
                region = details.get("region", "")
                if details.get("utilization_pct") is None:
                    reading = readings.find(details["service_code"], details["quota_name"], region)
                    if reading:
                        event = dict(event, collector_reading=reading)
                record_key = {
                    "account_id": account_id,
                    "quota_key": (
                        f"{details['service_code']}#{details['quota_name']}#{region}"
                    ),
                }
                version = event_version(event)
                existing = self._db_client.get_item("QuotaWardenRecords", record_key) or {}
                if not isinstance(existing, Mapping):
                    existing = {}
                now_dt = self._now()
                decision = None
                utilization = details.get("utilization_pct")
                if utilization is None and isinstance(event.get("collector_reading"), Mapping):
                    utilization = event["collector_reading"].get("utilization_pct")
                if classification != "happy_path":
                    # Per quota, not per event: a closed event, or a new event
                    # for a quota that already has an open record, is linked
                    # to the record and sends nothing.
                    decision = gate.decide(existing, event, utilization_pct=utilization,
                                           delta_pct=self._escalation_delta(),
                                           thresholds=self._thresholds())
                    if decision in (gate.CLOSED, gate.LINKED):
                        self._db_client.link_event(
                            "QuotaWardenRecords", record_key, arn=gate.event_arn(event),
                            at=now_dt.isoformat(),
                            closed=gate.event_status(event) == "closed",
                        )
                        with _lock():
                            summary["unhappy_path_count"] += 1
                            summary["notifications_linked"] = summary.get("notifications_linked", 0) + 1
                        logger.info(
                            "Account %s: %s event for %s linked to its record, nothing sent",
                            account_id, decision, record_key["quota_key"],
                        )
                        continue
                too_old = is_too_old(event, max_age_days, now=now_dt)
                claimed = self._db_client.claim_notification(
                    "QuotaWardenRecords", record_key, version, now=now_dt
                )
                notify = bool(claimed) and not too_old
                if claimed and too_old:
                    logger.info(
                        "Account %s: event %s is older than %d days — recorded, "
                        "not notified",
                        account_id, record_key["quota_key"], max_age_days,
                    )
                skipped_sns = {
                    "status": (
                        "skipped_too_old" if too_old
                        else existing.get("sns_delivery_status") or "skipped_unchanged"
                    ),
                    "message_id": existing.get("sns_message_id"),
                }

                retry = (
                    set() if notify or too_old
                    else channels_to_retry(existing, version, ("sns", "slack", "jira"), now=now_dt)
                )
                # Each retry takes an attempt on the claim first, so retries
                # stop even when a delivery result can't be stored.
                if retry and self._db_client.take_notify_retry(
                        "QuotaWardenRecords", record_key, version, MAX_DELIVERY_ATTEMPTS,
                        now=now_dt) is None:
                    retry = set()
                touched.add(record_key["quota_key"])
                if retry:
                    logger.info("Account %s: retrying %s for %s", account_id,
                                ",".join(sorted(retry)), record_key["quota_key"])
                if classification == "happy_path":
                    record = self._happy_path_processor.process_event(
                        account_id, event, notified_version=version
                    )
                    with _lock():
                        summary["happy_path_count"] += 1

                    sns_result = skipped_sns
                    sns_attempted = notify or "sns" in retry
                    if sns_attempted:
                        sns_result = self._publish_sns(
                            "happy_path",
                            record.get("path_status", ""),
                            account_id,
                            customer_name,
                            record.get("service_name", ""),
                            record.get("quota_name", ""),
                            self._sns_description(
                                event, details,
                                f"Quota event auto-adjusted ({record.get('path_status', '')})",
                                auto_adjustable=True,
                            ),
                            summary,
                            region=region,
                        )
                    record["sns_delivery_status"] = sns_result["status"]
                    record["sns_message_id"] = sns_result.get("message_id")
                    self._db_client.merge_item("QuotaWardenRecords", record_key, record)
                    self._record_sns_delivery(record_key, version, sns_result, sns_attempted)
                else:
                    record = self._unhappy_path_processor.process_event(
                        account_id,
                        event,
                        customer_name,
                        notify=notify,
                        notified_version=version,
                        channels=({"slack", "jira"} if notify else retry & {"slack", "jira"}),
                    )
                    with _lock():
                        summary["unhappy_path_count"] += 1

                    sns_result = skipped_sns
                    sns_attempted = False
                    if record.get("path_status") == "needs_investigation":
                        # Same rule as Slack/Jira, an
                        # unidentified quota is kept for investigation and
                        # never sent as an actionable message.
                        sns_result = {"status": "skipped_needs_investigation", "message_id": None}
                        with _lock():
                            summary["needs_investigation_count"] = summary.get("needs_investigation_count", 0) + 1
                    elif record.get("path_status") == "unhappy_path_resolved":
                        # Resolved by hand on the dashboard and AWS sent nothing
                        # new: keep the last SNS result, send nothing.
                        pass
                    elif notify or "sns" in retry:
                        sns_attempted = True
                        sns_result = self._publish_sns(
                            "unhappy_path",
                            (
                                "increase_request_failed"
                                if event_kind(type_code) == "increase_request_failed"
                                else "manual_intervention"
                            ),
                            account_id,
                            customer_name,
                            record.get("service_name", ""),
                            record.get("quota_name", ""),
                            self._sns_description(
                                event, details,
                                "Quota requires manual intervention — not auto-adjustable",
                            ),
                            summary,
                            region=region,
                        )
                    record["sns_delivery_status"] = sns_result["status"]
                    record["sns_message_id"] = sns_result.get("message_id")
                    self._db_client.merge_item("QuotaWardenRecords", record_key, record)
                    self._record_sns_delivery(record_key, version, sns_result, sns_attempted)
                    if notify and record.get("path_status") == "unhappy_path_alert":
                        self._db_client.record_notified(
                            "QuotaWardenRecords", record_key, at=now_dt.isoformat(),
                            level=gate.level_of(utilization, self._thresholds()),
                            utilization_pct=utilization, family=gate.event_family(type_code),
                            arn=gate.event_arn(event), reset=decision != gate.ESCALATE,
                        )
            except Exception as exc:
                event_arn = event.get("event_arn", "") or event.get("arn", "")
                logger.error(
                    "Error processing event %s for account %s: %s",
                    event_arn,
                    account_id,
                    exc,
                )
                with _lock():
                    summary["errors"].append(
                        f"Event processing error for {account_id}: {exc}"
                    )

        self._follow_up_records(account_id, customer_name, summary, touched, readings, _lock)

    # ------------------------------------------------------------------
    # Open records: retries, reminders and the optional auto-resolve
    # ------------------------------------------------------------------

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    def _thresholds(self):
        from app.quota_insights import thresholds_from
        cached = getattr(self, "_quota_thresholds", None)
        if cached is None:
            cached = self._quota_thresholds = thresholds_from(os.environ)
        return cached

    def _escalation_delta(self) -> float:
        return _setting(self._config, "QUOTAWARDEN_ESCALATION_DELTA_PCT",
                        gate.DEFAULT_ESCALATION_DELTA_PCT, float)

    def _follow_up_records(self, account_id: str, customer_name: str, summary: dict,
                           touched: set[str], readings, lock) -> None:
        """One pass over the account's Action required records.

        For each record not handled in this cycle's event loop: auto-resolve
        it when enabled and utilization stayed below the warning threshold;
        else retry a channel that failed (or whose claim went stale), at most
        MAX_DELIVERY_ATTEMPTS sends; else send the reminder when it is due.
        """
        from boto3.dynamodb.conditions import Key

        reminder_days = _setting(self._config, "QUOTAWARDEN_REMINDER_DAYS", gate.DEFAULT_REMINDER_DAYS)
        auto_resolve = _flag(self._config, "QUOTAWARDEN_AUTO_RESOLVE_BELOW_THRESHOLD")
        collections = max(1, _setting(self._config, "QUOTAWARDEN_AUTO_RESOLVE_COLLECTIONS", 2))
        try:
            records = self._db_client.query("QuotaWardenRecords", Key("account_id").eq(account_id))
            records = [r for r in (records if isinstance(records, list) else []) if isinstance(r, Mapping)]
        except Exception:
            logger.warning("Account %s: could not read its records for reminders and retries",
                           account_id, exc_info=True)
            return
        now = self._now()
        for rec in records:
            if rec.get("path_status") != "unhappy_path_alert" or rec.get("quota_key") in touched:
                continue
            key = {"account_id": account_id, "quota_key": rec["quota_key"]}
            try:
                if auto_resolve and self._auto_resolve(key, rec, readings, collections, now):
                    continue
                version = rec.get("notified_version") or ""
                retry = channels_to_retry(rec, version, ("sns", "slack", "jira"), now=now) if version else set()
                if retry:
                    if self._db_client.take_notify_retry("QuotaWardenRecords", key, version,
                                                         MAX_DELIVERY_ATTEMPTS, now=now) is not None:
                        logger.info("Account %s: retrying %s for %s", account_id,
                                    ",".join(sorted(retry)), key["quota_key"])
                        days = reminder_days if version.startswith(gate.REMINDER_PREFIX) else 0
                        self._send_for_record(key, rec, customer_name, retry, version, summary, days)
                    continue
                if gate.reminder_due(rec, reminder_days, now):
                    sent = int(rec.get("reminders_sent") or 0) + 1
                    reminder = f"{gate.REMINDER_PREFIX}{sent}|{rec.get('last_notified_at', '')}"
                    if self._db_client.claim_notification("QuotaWardenRecords", key, reminder, now=now):
                        self._send_for_record(key, rec, customer_name, {"sns", "slack", "jira"},
                                              reminder, summary, reminder_days)
                        self._db_client.record_reminder("QuotaWardenRecords", key, now.isoformat())
                        with lock():
                            summary["reminders_sent"] = summary.get("reminders_sent", 0) + 1
            except Exception as exc:
                logger.error("Account %s: follow-up of %s failed: %s", account_id, key["quota_key"], exc)
                with lock():
                    summary["errors"].append(f"Record follow-up error for {account_id}: {exc}")

    def _send_for_record(self, key: dict, rec: dict, customer_name: str, channels: set[str],
                         version: str, summary: dict, reminder_days: int) -> None:
        """SNS, Slack and/or Jira for a stored record (a reminder or a retry)."""
        if "sns" in channels:
            type_code = rec.get("event_type", "") or ""
            lead = f"Reminder: still open after {reminder_days} days. " if reminder_days else ""
            event = {"type_code": type_code, "collector_reading": rec.get("collector_reading")}
            details = {"utilization_pct": rec.get("utilization_pct"), "request_id": rec.get("request_id")}
            result = self._publish_sns(
                "unhappy_path",
                "increase_request_failed" if event_kind(type_code) == "increase_request_failed"
                else "manual_intervention",
                key["account_id"], customer_name, rec.get("service_name", ""), rec.get("quota_name", ""),
                lead + self._sns_description(event, details,
                                             "Quota requires manual intervention — not auto-adjustable"),
                summary, region=rec.get("region", ""),
            )
            self._record_sns_delivery(key, version, result, True)
        rest = channels & {"slack", "jira"}
        if rest:
            self._unhappy_path_processor.notify_record(
                key, rec, customer_name, channels=rest, version=version, reminder_days=reminder_days)

    def _auto_resolve(self, key: dict, rec: dict, readings, collections: int, now: datetime) -> bool:
        """Resolve a record after *collections* collections below the warning threshold.

        A collection counts once: it is identified by the Region summary's
        ``last_collected_at``. A reading at or above the threshold starts the
        count again. Health event closures never resolve a record.
        """
        reading = readings.find(rec.get("service_code", ""), rec.get("quota_name", ""), rec.get("region", ""))
        pct = gate._pct((reading or {}).get("utilization_pct"))
        if pct is None:
            return False
        summary_row = self._db_client.get_item(
            "Summaries", {"scope": f"acct#{key['account_id']}", "kind": f"region#{rec.get('region', '')}"})
        collected_at = str((summary_row or {}).get("last_collected_at") or "")
        if not collected_at or collected_at == str(rec.get("below_threshold_reading_at") or ""):
            return False
        warning = self._thresholds().warning
        count = int(rec.get("below_threshold_count") or 0) + 1 if pct < warning else 0
        resolve = count >= collections
        # A resolve starts the count over, so a reopened record needs N new collections.
        self._db_client.update_item(
            "QuotaWardenRecords", key, "SET below_threshold_count = :c, below_threshold_reading_at = :at",
            {":c": 0 if resolve else count, ":at": collected_at})
        if not resolve:
            return False
        stamp = now.isoformat()
        self._db_client.merge_item("QuotaWardenRecords", key, {
            "path_status": "unhappy_path_resolved",
            "resolved_by": "QuotaWarden (below threshold)",
            "resolved_at": stamp,
            "resolved_note": f"Utilization below {warning:g}% for {count} collections",
            "resolved_version": rec.get("notified_version") or stamp,
            "last_updated": stamp,
        })
        logger.info("Account %s: %s resolved automatically (below %g%% for %d collections)",
                    key["account_id"], key["quota_key"], warning, count)
        return True

    HEALTH_FULL_POLL_DAYS = 7

    def _health_since(self, account_id: str, now: datetime) -> datetime | None:
        """The last successful Health poll, or None for a full poll."""
        try:
            raw = (self._cached_account_row(account_id) or {}).get("health_polled_at")
            if not isinstance(raw, str) or not raw:
                return None
            polled = datetime.fromisoformat(raw)
            if polled.tzinfo is None:
                polled = polled.replace(tzinfo=timezone.utc)
        except Exception:
            return None
        if now - polled >= timedelta(days=self.HEALTH_FULL_POLL_DAYS) or polled > now:
            return None
        return polled

    @staticmethod
    def _sns_description(event: dict, details: dict, default: str, *, auto_adjustable: bool = False) -> str:
        """SNS text that says what kind of event this is.

        A failed AWS-initiated increase names the request and asks for a check
        before a new request; a missing utilization shows "unknown" plus the
        latest collector reading.
        """
        type_code = event.get("type_code", "") or event.get("eventTypeCode", "")
        request_id = details.get("request_id")
        if event_kind(type_code) == "increase_request_failed":
            lead = headline(type_code)
        else:
            lead = default
        return (
            f"{lead}. Utilization: "
            f"{utilization_text(details.get('utilization_pct'), event.get('collector_reading'))}. "
            + action_text(type_code, auto_adjustable=auto_adjustable, request_id=request_id)
        )

    def _record_sns_delivery(
        self, record_key: dict, version: str, sns_result: dict, attempted: bool
    ) -> None:
        """Keep the SNS outcome per event version.

        A failed publish stays claimed and is retried on the next cycles
        (see notification_gate.channels_to_retry) instead of being released.
        """
        if not attempted:
            return
        status = {"published": "delivered", "failed": "failed"}.get(
            sns_result.get("status"), "not_configured"
        )
        try:
            entry = self._db_client.record_delivery(
                "QuotaWardenRecords", record_key, "sns", version, status, sns_result.get("message_id")
            )
        except Exception:
            logger.warning("Could not record SNS delivery for %s", record_key, exc_info=True)
            return
        if status == "failed":
            logger.warning(
                "QW_NOTIFY_FAILED: SNS publish failed for %s (attempt %s of %s); retried next cycle",
                record_key.get("quota_key"), entry.get("attempts"), MAX_DELIVERY_ATTEMPTS,
            )

    def _get_customer_name(self, account_id: str) -> str:
        """Look up the customer name from DynamoDB.

        Falls back to the account ID if no record is found.
        """
        config = self._db_client.get_item(
            "QuotaWardenAccountConfig", {"account_id": account_id}
        )
        if config:
            return config.get("customer_name", account_id)
        return account_id

    def _maybe_check_region_gap(
        self, account_id: str, session: boto3.Session, region_results: list[dict]
    ) -> None:
        """Run the region gap check at most once per QUOTAWARDEN_REGION_GAP_INTERVAL_DAYS. Never raises."""
        if not getattr(self._config, "QUOTAWARDEN_REGION_GAP_CHECK", True):
            return
        try:
            from app.services.quota_dispatcher import QuotaDispatcher
            from app.services.region_gap import check_region_gap

            existing = self._cached_account_row(account_id) or {}
            last = existing.get("region_gap_checked_at", "")
            now = datetime.now(timezone.utc)
            interval_days = float(
                getattr(self._config, "QUOTAWARDEN_REGION_GAP_INTERVAL_DAYS", 7) or 7
            )
            if last:
                try:
                    if now - datetime.fromisoformat(last) < timedelta(days=interval_days):
                        return
                except ValueError:
                    pass
            scanned = {
                r.get("region", "") for r in region_results
                if r.get("am_status") in QuotaDispatcher._COLLECTIBLE_REGION_STATUSES
            }
            result = check_region_gap(session, account_id, scanned, now.date())
            self._update_account_config(
                account_id,
                region_gap_status=result["status"],
                region_gap_regions=result["regions"],
                region_gap_reason=result["reason"],
                region_gap_checked_at=now.isoformat(),
            )
            if result["status"] == "gap":
                logger.warning(
                    "Account %s has spend in %d region(s) QuotaWarden does not scan: %s",
                    account_id, len(result["regions"]),
                    ", ".join(g["region"] for g in result["regions"]),
                )
        except Exception:
            logger.warning("Region gap check skipped for %s", account_id, exc_info=True)

    def _update_account_config(
        self, account_id: str, **fields: str | None
    ) -> None:
        """Update fields on the QuotaWardenAccountConfig record.

        Writes only when the row is new or one of the change fields below
        differs, and then only the attributes that differ (no full put,
        so the collector's assessment_* writes survive). Otherwise refreshes
        last_checked.
        """
        key = {"account_id": account_id}
        existing = self._cached_account_row(account_id)
        merged = self._write_if_changed(
            "QuotaWardenAccountConfig", key, existing, fields,
            defaults={
                # Left blank (not the account ID) so the display logic can
                # detect an unset name and show the account ID instead.
                "customer_name": "",
                "auto_management_status": "disabled",
                "auto_management_mode": "",
                "support_level": "",
                "enablement_timestamp": "",
                "drift_status": "ok",
                "drift_detected_at": None,
                "last_checked": "",
                "last_updated": "",
            },
            change_fields=[
                "support_level",
                "auto_management_status",
                "auto_management_mode",
                "drift_status",
                "region_discovery_status",
                "region_discovery_error",
                "access_status",
                "access_error",
                "tenant_id",
                "customer_name",
                "custom_name",
                "tenant_custom_name",
                "credential_source",
                "direct_role_arn",
                "direct_since",
                "assessment_total",
                "assessment_managed_auto_adjust",
                "assessment_managed_notify_only",
                "assessment_unmanaged",
                "assessment_unmanaged_in_use",
                "assessment_unmanaged_unused",
                "last_assessment_date",
                "assessment_status",
                "assessment_issues",
                "aggregate_compliance_status",
                "enabled_regions",
                "region_gap_status",
                "region_gap_regions",
                "region_gap_reason",
                "region_gap_checked_at",
                "am_mode_effective",
                "health_polled_at",
            ],
        )
        with self._cache_lock():
            entry = self._row_cache.get(account_id)
            if entry is not None and "account" in entry:
                entry["account"] = merged

    def _counter_lock(self):
        lock = getattr(self, "_summary_lock", None)
        if lock is None:
            self._init_row_cache()
            lock = self._summary_lock
        return lock

    def _publish_sns(
        self,
        classification: str,
        event_context: str,
        account_id: str,
        customer_name: str,
        service: str,
        quota_name: str,
        description: str,
        summary: dict[str, Any],
        region: str = "",
    ) -> dict:
        """Publish an SNS notification and update summary counters.

        Returns the delivery result dict.
        """
        if not self._sns_publisher:
            return {"status": "skipped", "message_id": None}

        try:
            topic = SNSPublisher.determine_topic(classification, event_context)
            severity = SNSPublisher.determine_severity(classification, event_context)
            message = SNSPublisher.build_message(
                event_type=f"{classification}_{event_context}" if event_context else classification,
                account_id=account_id,
                customer_name=customer_name,
                service=service,
                quota_name=quota_name,
                description=description,
                severity=severity,
                region=region,
            )
            # Region goes first so SNS's 100-char subject cap never cuts it.
            prefix = f"QuotaWarden [{region}]" if region else "QuotaWarden"
            subject = f"{prefix}: {classification} — {service} {quota_name}"
            result = self._sns_publisher.publish(topic, message, subject)

            with self._counter_lock():
                if result["status"] == "published":
                    summary["sns_published_count"] += 1
                elif result["status"] == "failed":
                    summary["sns_failed_count"] += 1

            return result
        except Exception as exc:
            logger.error(
                "SNS publish error for account %s: %s", account_id, exc
            )
            with self._counter_lock():
                summary["sns_failed_count"] += 1
            return {"status": "failed", "message_id": None}

    def _log_remediation_event(
        self,
        account_id: str,
        event_type: str,
        description: str,
        timestamp: str,
        region: str = "",
    ) -> None:
        """Store a remediation event in DynamoDB for dashboard display."""
        import uuid

        event_id = f"remediation-{account_id}-{uuid.uuid4().hex[:8]}"
        try:
            self._db_client.put_item(
                "HealthEvents",
                {
                    "event_arn": event_id,
                    "account_id": account_id,
                    "type_code": f"QUOTAWARDEN_REMEDIATION_{event_type.upper().replace(' ', '_')}",
                    "status_code": "resolved",
                    "service": "Service Quotas",
                    "description": description,
                    "start_time": timestamp,
                    "last_updated": timestamp,
                    "region": region or self._config.AWS_REGION,
                    # Expire after 90 days (DynamoDB TTL).
                    "expires_ttl": int(datetime.now(timezone.utc).timestamp()) + 90 * 86400,
                },
            )
        except Exception as exc:
            logger.warning(
                "Failed to log remediation event for account %s: %s",
                account_id,
                exc,
            )


