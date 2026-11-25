"""Config Compliance Collector — retrieves Config rule evaluation results.

Assumes into each customer account with the customer role, checks AM status via the
Service Quotas API, pushes evaluation results via AWS Config
``put_evaluations``, and stores compliance status in DynamoDB.

Requirements: 3.1–3.5
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

from app.models.db_client import DynamoDBClient
from app.services.config_rule_evaluator import evaluate_am_compliance

logger = logging.getLogger(__name__)


class ConfigComplianceCollector:
    """Collect Config rule compliance evaluations from customer accounts."""

    CONFIG_RULE_NAME = "quotawarden-am-compliance"

    def __init__(self, db_client: DynamoDBClient) -> None:
        self._db_client = db_client

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def collect_compliance(
        self, account_id: str, session: boto3.Session
    ) -> dict[str, Any]:
        """Collect the latest compliance evaluation for the Config rule.

        1. Check deployment_status — skip if not deployed
        2. Check AM status via Service Quotas API
        3. Push evaluation via Config ``put_evaluations``
        4. Store result in QuotaWardenAccountConfig

        Returns dict with ``compliance_status``, ``annotation``,
        ``evaluation_timestamp``.
        """
        now = datetime.now(timezone.utc).isoformat()

        config = self._db_client.get_item(
            "QuotaWardenAccountConfig", {"account_id": account_id}
        )
        if config is None:
            config = {}

        deployment_status = config.get(
            "config_rule_deployment_status", ""
        )

        # Skip if rule not deployed
        if self.should_skip_collection(deployment_status):
            logger.info(
                "Account %s: skipping compliance collection "
                "(deployment_status=%s)",
                account_id,
                deployment_status,
            )
            self._update_config(
                account_id,
                config_rule_compliance="not_applicable",
                compliance_annotation="Config rule not deployed",
                compliance_evaluation_timestamp=now,
            )
            return {
                "compliance_status": "not_applicable",
                "annotation": "Config rule not deployed",
                "evaluation_timestamp": now,
            }

        expected_mode = config.get(
            "config_rule_expected_mode", "NotifyAndAdjust"
        )

        # Check AM status
        try:
            sq_client = session.client("service-quotas")
            am_config = sq_client.get_auto_management_configuration()
            am_status = am_config.get("OptInStatus", "DISABLED")
            am_mode = am_config.get("OptInType", "")
            error = None
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code", "")
            if error_code in (
                "NoSuchResourceException",
                "OptInNotFoundException",
            ):
                am_status = "DISABLED"
                am_mode = ""
                error = None
            else:
                am_status = "UNKNOWN"
                am_mode = ""
                error = f"{error_code}: {exc}"
        except Exception as exc:
            am_status = "UNKNOWN"
            am_mode = ""
            error = str(exc)

        # Evaluate compliance
        compliance_type, annotation = evaluate_am_compliance(
            am_status, am_mode, expected_mode, error
        )

        # Store evaluation locally (push to AWS Config only if rule is deployed)
        config_record = self._db_client.get_item(
            "QuotaWardenAccountConfig", {"account_id": account_id}
        )
        rule_deployed = (config_record or {}).get(
            "config_rule_deployment_status"
        ) == "deployed"

        if rule_deployed:
            try:
                config_client = session.client("config")
                config_client.put_evaluations(
                    Evaluations=[
                        {
                            "ComplianceResourceType": "AWS::::Account",
                            "ComplianceResourceId": account_id,
                            "ComplianceType": compliance_type,
                            "Annotation": annotation[:255],
                            "OrderingTimestamp": datetime.now(timezone.utc),
                        }
                    ],
                    ResultToken="NONE",
                )
            except Exception as exc:
                logger.warning(
                    "Account %s: failed to push evaluation to Config: %s",
                    account_id,
                    exc,
                )
                # Continue — we still store the result locally

        # Store in DynamoDB
        compliance_field = self.determine_compliance_field(compliance_type)
        self._update_config(
            account_id,
            config_rule_compliance=compliance_field,
            compliance_annotation=annotation,
            compliance_evaluation_timestamp=now,
        )

        logger.info(
            "Account %s: compliance=%s — %s",
            account_id,
            compliance_field,
            annotation,
        )

        return {
            "compliance_status": compliance_field,
            "annotation": annotation,
            "evaluation_timestamp": now,
        }

    # ------------------------------------------------------------------
    # Pure static functions
    # ------------------------------------------------------------------

    @staticmethod
    def determine_compliance_field(compliance_status: str) -> str:
        """Map AWS Config compliance status to our field value.

        - ``"COMPLIANT"`` → ``"compliant"``
        - ``"NON_COMPLIANT"`` → ``"non_compliant"``
        - anything else → ``"not_applicable"``
        """
        mapping = {
            "COMPLIANT": "compliant",
            "NON_COMPLIANT": "non_compliant",
            "INSUFFICIENT_DATA": "unknown",
        }
        return mapping.get(compliance_status, "not_applicable")

    @staticmethod
    def should_skip_collection(deployment_status: str) -> bool:
        """Determine if compliance collection should be skipped.

        Returns ``True`` if deployment_status is in
        ``{"not_deployed", "read_only", "removed", "cleanup_failed"}``.
        """
        skip_statuses = {
            "not_deployed",
            "read_only",
            "removed",
            "cleanup_failed",
        }
        return deployment_status in skip_statuses

    @staticmethod
    def extract_evaluation(
        evaluation_results: list[dict],
    ) -> dict | None:
        """Extract the most recent evaluation from a list of results.

        Returns dict with ``compliance_type``, ``annotation``,
        ``config_rule_invoked_time``, or ``None`` if list is empty.
        """
        if not evaluation_results:
            return None

        # Sort by ConfigRuleInvokedTime descending, pick first
        sorted_results = sorted(
            evaluation_results,
            key=lambda e: e.get("ConfigRuleInvokedTime", ""),
            reverse=True,
        )
        latest = sorted_results[0]

        return {
            "compliance_type": latest.get("ComplianceType", ""),
            "annotation": latest.get("Annotation", ""),
            "config_rule_invoked_time": str(
                latest.get("ConfigRuleInvokedTime", "")
            ),
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def collect_compliance_all_regions(
        self,
        account_id: str,
        session: boto3.Session,
        regions: list[str],
        expected_mode: str | None = None,
        am_configs: dict[str, dict] | None = None,
    ) -> dict[str, Any]:
        """Check AM compliance in each region and compute aggregate status.

        ``expected_mode`` is the OptInType of the configured AM mode
        ("" in observe mode: nothing is expected, regions are not_applicable).
        ``newly_non_compliant_regions`` lists regions that were not
        non-compliant before, so alerts go out once per change.

        For each region, checks AM status via a regional Service Quotas
        client, stores per-region results in QuotaWardenRegionConfig, and
        computes an aggregate compliance status for the account.

        Parameters
        ----------
        account_id:
            The AWS account ID.
        session:
            A boto3 Session assumed into the account.
        regions:
            List of region codes to check.
        am_configs:
            ``{region: {"OptInStatus", "OptInType", "error"}}`` already
            read this cycle; the API is called only for regions missing here.

        Returns
        -------
        dict
            ``aggregate_compliance_status``, ``non_compliant_regions``,
            ``per_region`` results, ``annotation``.
        """
        now = datetime.now(timezone.utc).isoformat()

        config = self._db_client.get_item(
            "QuotaWardenAccountConfig", {"account_id": account_id}
        )
        if config is None:
            config = {}
        if expected_mode is None:
            expected_mode = config.get("config_rule_expected_mode", "NotifyAndAdjust")
        per_region: list[dict[str, str]] = []
        non_compliant_regions: list[str] = []
        newly_non_compliant: list[str] = []

        am_configs = am_configs or {}
        for region in regions:
            known = am_configs.get(region)
            if isinstance(known, dict):
                am_status = known.get("OptInStatus") or "DISABLED"
                am_mode = known.get("OptInType") or ""
                error = known.get("error") or None
            else:
                am_status, am_mode, error = self._read_am_config(session, region)

            compliance_type, annotation = evaluate_am_compliance(
                am_status, am_mode, expected_mode, error
            )
            compliance_field = self.determine_compliance_field(compliance_type)
            # Update per-region record
            existing = self._db_client.get_item(
                "QuotaWardenRegionConfig",
                {"account_id": account_id, "region": region},
            )
            if compliance_field == "non_compliant":
                non_compliant_regions.append(region)
                if (existing or {}).get("compliance_status") != "non_compliant":
                    newly_non_compliant.append(region)
            if existing is None:
                existing = {"account_id": account_id, "region": region}

            # SET only these fields, so a concurrent write by the
            # collector (coverage_*) or the orchestrator is not lost.
            self._db_client.merge_item(
                "QuotaWardenRegionConfig",
                {"account_id": account_id, "region": region},
                {"compliance_status": compliance_field, "compliance_annotation": annotation,
                 "last_checked": now, "last_updated": now},
                protected=(),
            )

            per_region.append({
                "region": region,
                "compliance_status": compliance_field,
                "annotation": annotation,
            })

        # Compute aggregate
        if not per_region:
            aggregate = "not_applicable"
        elif any(r["compliance_status"] == "non_compliant" for r in per_region):
            aggregate = "non_compliant"
        elif all(r["compliance_status"] == "compliant" for r in per_region):
            aggregate = "compliant"
        elif all(r["compliance_status"] == "not_applicable" for r in per_region):
            aggregate = "not_applicable"  # Observe mode, nothing enforced
        else:
            aggregate = "unknown"  # Some regions could not be read

        # Store aggregate on account config
        self._update_config(
            account_id,
            aggregate_compliance_status=aggregate,
            compliance_evaluation_timestamp=now,
        )

        logger.info(
            "Account %s: aggregate compliance=%s (%d regions, %d non-compliant)",
            account_id,
            aggregate,
            len(per_region),
            len(non_compliant_regions),
        )

        return {
            "aggregate_compliance_status": aggregate,
            "non_compliant_regions": non_compliant_regions,
            "newly_non_compliant_regions": newly_non_compliant,
            "per_region": per_region,
            "annotation": f"{len(non_compliant_regions)} non-compliant regions"
            if non_compliant_regions
            else "All regions compliant",
        }

    @staticmethod
    def _read_am_config(session: boto3.Session, region: str) -> tuple[str, str, str | None]:
        """One get_auto_management_configuration call: (status, mode, error)."""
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
            am_config = sq_client.get_auto_management_configuration()
            return am_config.get("OptInStatus", "DISABLED"), am_config.get("OptInType", ""), None
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code", "")
            if error_code in (
                "NoSuchResourceException",
                "OptInNotFoundException",
            ):
                return "DISABLED", "", None
            return "UNKNOWN", "", f"{error_code}: {exc}"
        except Exception as exc:
            return "UNKNOWN", "", str(exc)

    def _update_config(
        self, account_id: str, **fields: str | None
    ) -> None:
        """Update fields on the QuotaWardenAccountConfig record.

        SETs only the given attributes that differ, so concurrent writes
        by the scheduler or the collector are not lost.
        """
        key = {"account_id": account_id}
        existing = self._db_client.get_item("QuotaWardenAccountConfig", key)
        self._db_client.update_fields(
            "QuotaWardenAccountConfig",
            key,
            {k: v for k, v in fields.items() if v is not None},
            existing=existing,
        )
