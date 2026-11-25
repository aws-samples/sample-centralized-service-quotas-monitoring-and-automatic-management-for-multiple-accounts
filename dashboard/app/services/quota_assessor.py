"""QuotaWarden Quota Assessor — per-account quota classification.

Discovers all quotas in an account via the Service Quotas API and
classifies each into one of three scenarios based on Automatic
Management (AM) status and quota capabilities.

Scenarios:
- managed_auto_adjust:  AM enabled + NotifyAndAdjust + adjustable + has usage metric
- managed_notify_only:  AM enabled + (NotifyOnly OR not adjustable) + has usage metric
- unmanaged_in_use:     Unmanaged but the service has active CloudWatch usage metrics
- unmanaged_unused:     Unmanaged and no CloudWatch usage data for the service
- unmanaged:            (legacy) AM not enabled OR no usage metric
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from app import quota_insights
from app.models.db_client import DynamoDBClient

logger = logging.getLogger(__name__)

# Maximum services to process per assessment cycle.
# Set to None to process all services (no cap).
MAX_SERVICES_PER_CYCLE = None

# Throttling controls (mirrors the Lambda collector's approach).
# Adaptive client-side retries absorb most ListServiceQuotas throttling; the
# explicit bounded per-service retry below handles the residual with
# exponential backoff instead of a crude fixed 30s sleep + single retry.
SERVICE_API_ATTEMPTS = min(max(int(os.getenv("SERVICE_API_ATTEMPTS", "4")), 1), 6)
_ADAPTIVE_RETRY_CONFIG = BotoConfig(retries={"max_attempts": 5, "mode": "adaptive"})
_THROTTLE_ERROR_CODES = ("TooManyRequestsException", "ThrottlingException")


def _is_throttle_error(exc: Exception) -> bool:
    """Return True if the exception represents API throttling."""
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        if code in _THROTTLE_ERROR_CODES:
            return True
    # Throttling can also surface wrapped as a non-ClientError.
    return any(c in str(exc) for c in _THROTTLE_ERROR_CODES)


class QuotaAssessor:
    """Assess all quotas for an account and classify into 3 scenarios."""

    def __init__(self, db_client: DynamoDBClient) -> None:
        self._db_client = db_client

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def assess_account(
        self,
        account_id: str,
        session: boto3.Session,
        am_status: str,
        am_mode: str,
    ) -> dict[str, Any]:
        """Assess all quotas for an account and classify into scenarios.

        For each service in use:
        1. List all quotas via service-quotas API
        2. Check if quota has UsageMetric (AM can monitor it)
        3. Check if quota is adjustable (AM can auto-adjust it)
        4. Classify into scenario based on AM status/mode + quota capabilities
        5. For unmanaged quotas, check CloudWatch AWS/Usage to determine
           if the service is actually in use (unmanaged_in_use vs unmanaged_unused)

        Returns assessment summary dict.
        """
        now = datetime.now(timezone.utc).isoformat()

        services = self._discover_services(session)
        services_to_process = services if MAX_SERVICES_PER_CYCLE is None else services[:MAX_SERVICES_PER_CYCLE]
        logger.info(
            "Account %s: discovered %d services (processing %d)",
            account_id,
            len(services),
            len(services_to_process),
        )

        # Discover which services have active CloudWatch usage data.
        # One API call per account — used to sub-classify unmanaged quotas.
        services_with_usage = self._discover_services_with_usage(session)
        logger.info(
            "Account %s: %s services with CloudWatch usage data",
            account_id,
            "unknown" if services_with_usage is None else len(services_with_usage),
        )

        all_assessed: list[dict] = []
        errors: list[str] = []

        services_throttled = 0
        for svc in services_to_process:
            service_code = svc.get("ServiceCode", "")
            # Bounded exponential per-service retry. Adaptive client retries
            # (above) absorb most throttling; this handles the residual without
            # the previous crude fixed-30s sleep + single retry.
            quotas: list[dict] | None = None
            for attempt in range(1, SERVICE_API_ATTEMPTS + 1):
                try:
                    quotas = self._assess_quotas(
                        session, service_code, am_status, am_mode,
                        services_with_usage=services_with_usage,
                    )
                    break
                except Exception as exc:
                    if _is_throttle_error(exc):
                        if attempt == SERVICE_API_ATTEMPTS:
                            services_throttled += 1
                            errors.append(
                                f"{service_code}: throttled "
                                f"(exhausted {SERVICE_API_ATTEMPTS} attempts)"
                            )
                            logger.warning(
                                "Account %s: throttled on service %s — exhausted "
                                "%d attempts (%d services completed so far)",
                                account_id, service_code,
                                SERVICE_API_ATTEMPTS, len(all_assessed),
                            )
                            break
                        delay = min(2 ** (attempt - 1), 30)
                        logger.warning(
                            "Account %s: throttled on service %s — retry "
                            "%d/%d in %ds",
                            account_id, service_code,
                            attempt, SERVICE_API_ATTEMPTS, delay,
                        )
                        time.sleep(delay)
                        continue
                    # Non-throttle error: record and stop retrying this service.
                    logger.warning(
                        "Account %s: failed to assess service %s: %s",
                        account_id, service_code, exc,
                    )
                    errors.append(f"{service_code}: {exc}")
                    break

            if quotas:
                for q in quotas:
                    q["account_id"] = account_id
                    q["last_assessed"] = now
                    q["am_status"] = am_status
                    q["am_mode"] = am_mode
                    self._db_client.put_item("QuotaWardenAssessments", q)
                all_assessed.extend(quotas)

            # Light pacing between services to smooth request rate.
            time.sleep(0.2)

        # Compute summary counts
        managed_auto = sum(
            1 for q in all_assessed if q["scenario"] == "managed_auto_adjust"
        )
        managed_notify = sum(
            1 for q in all_assessed if q["scenario"] == "managed_notify_only"
        )
        unmanaged_in_use = sum(
            1 for q in all_assessed if q["scenario"] == "unmanaged_in_use"
        )
        unmanaged_unused = sum(
            1 for q in all_assessed if q["scenario"] == "unmanaged_unused"
        )
        unmanaged_usage_unknown = sum(
            1 for q in all_assessed if q["scenario"] == "unmanaged_usage_unknown"
        )
        # Total unmanaged = all sub-types (backward compat)
        unmanaged = unmanaged_in_use + unmanaged_unused + unmanaged_usage_unknown

        summary = {
            "account_id": account_id,
            "total_assessed": len(all_assessed),
            "managed_auto_adjust": managed_auto,
            "managed_notify_only": managed_notify,
            "unmanaged": unmanaged,
            "unmanaged_in_use": unmanaged_in_use,
            "unmanaged_unused": unmanaged_unused,
            "unmanaged_usage_unknown": unmanaged_usage_unknown,
            "usage_discovery": "failed" if services_with_usage is None else "ok",
            "services_processed": len(services_to_process),
            "services_total": len(services),
            "services_with_usage": len(services_with_usage or ()),
            "services_throttled": services_throttled,
            "errors": errors,
            "last_assessed": now,
        }

        logger.info(
            "Account %s assessment: %d quotas — %d auto-adjust, "
            "%d notify-only, %d unmanaged (%d in-use, %d unused)",
            account_id,
            len(all_assessed),
            managed_auto,
            managed_notify,
            unmanaged,
            unmanaged_in_use,
            unmanaged_unused,
        )

        return summary

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _discover_services(self, session: boto3.Session) -> list[dict]:
        """List all AWS services that have quotas in this account."""
        sq_client = session.client("service-quotas", config=_ADAPTIVE_RETRY_CONFIG)
        services: list[dict] = []
        paginator = sq_client.get_paginator("list_services")

        try:
            for page in paginator.paginate():
                services.extend(page.get("Services", []))
        except ClientError as exc:
            logger.error("Failed to list services: %s", exc)
            raise

        return services

    def _discover_services_with_usage(
        self, session: boto3.Session
    ) -> set[str]:
        """Discover which AWS services have active CloudWatch usage data.

        Calls ``cloudwatch.list_metrics(Namespace="AWS/Usage")`` once per
        account.  The ``AWS/Usage`` namespace contains metrics for services
        the account is actually using.  Each metric has a ``Service``
        dimension whose value is the service code (e.g. ``"EC2"``,
        ``"Lambda"``).

        Returns a **set** of lower-cased service codes that have at least
        one usage metric, or ``None`` when the list could not be read
        ("unknown", not "unused").
        """
        try:
            cw_client = session.client("cloudwatch", config=_ADAPTIVE_RETRY_CONFIG)
            services: set[str] = set()
            paginator = cw_client.get_paginator("list_metrics")

            for page in paginator.paginate(Namespace="AWS/Usage"):
                for metric in page.get("Metrics", []):
                    for dim in metric.get("Dimensions", []):
                        if dim.get("Name") == "Service":
                            services.add(dim["Value"].lower())

            return services
        except ClientError as exc:
            logger.warning(
                "Failed to list CloudWatch AWS/Usage metrics: %s", exc
            )
            return None
        except Exception as exc:
            logger.warning(
                "Unexpected error listing CloudWatch usage metrics: %s", exc
            )
            return None

    def _assess_quotas(
        self,
        session: boto3.Session,
        service_code: str,
        am_status: str,
        am_mode: str,
        services_with_usage: set[str] | None = None,
    ) -> list[dict]:
        """Assess all quotas for a single service."""
        sq_client = session.client("service-quotas", config=_ADAPTIVE_RETRY_CONFIG)
        quotas: list[dict] = []
        paginator = sq_client.get_paginator("list_service_quotas")
        usage_known = services_with_usage is not None
        usage_set = services_with_usage or set()

        try:
            for page in paginator.paginate(ServiceCode=service_code):
                for raw_quota in page.get("Quotas", []):
                    quota_code = raw_quota.get("QuotaCode", "")
                    quota_name = raw_quota.get("QuotaName", "")
                    service_name = raw_quota.get("ServiceName", "")
                    is_adjustable = raw_quota.get("Adjustable", False)
                    usage_metric = raw_quota.get("UsageMetric")
                    has_usage_metric = usage_metric is not None and bool(
                        usage_metric
                    )

                    # Shared with the Lambda collector (quota_insights).
                    scenario = quota_insights.classify_quota(
                        has_usage_metric, is_adjustable, am_status, am_mode,
                        service_code, usage_set if usage_known else None,
                    )

                    quota_key = f"{service_code}#{quota_code}"

                    quotas.append(
                        {
                            "quota_key": quota_key,
                            "service_code": service_code,
                            "service_name": service_name,
                            "quota_name": quota_name,
                            "quota_code": quota_code,
                            "has_usage_metric": has_usage_metric,
                            "is_adjustable": is_adjustable,
                            "scenario": scenario,
                        }
                    )
        except ClientError as exc:
            logger.warning(
                "Failed to list quotas for service %s: %s",
                service_code,
                exc,
            )
            raise

        return quotas

    # ------------------------------------------------------------------
    # Classification (pure static)
    # ------------------------------------------------------------------

    @staticmethod
    def classify_quota(
        has_usage_metric: bool,
        is_adjustable: bool,
        am_status: str,
        am_mode: str,
    ) -> str:
        """Classify a quota into one of 3 scenarios.

        - ``'managed_auto_adjust'``: AM enabled + NotifyAndAdjust +
          quota is adjustable + has usage metric
        - ``'managed_notify_only'``: AM enabled + (NotifyOnly OR quota
          not adjustable) + has usage metric
        - ``'unmanaged'``: AM not enabled OR no usage metric
        """
        return quota_insights.am_scenario(has_usage_metric, is_adjustable, am_status, am_mode)
