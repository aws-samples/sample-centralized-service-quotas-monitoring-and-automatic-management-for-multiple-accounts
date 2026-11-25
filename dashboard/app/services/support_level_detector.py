"""Support Level Detector — detects AWS Support plan level for customer accounts.

Calls the AWS Support API ``describe_severity_levels`` with a session assumed
into the customer role to determine whether an account has Basic, Business, or Enterprise
support.  The classification logic is:

- ``SubscriptionRequiredException`` → ``"basic"`` (no Support API access)
- Severity levels include ``"critical"`` (15-min response) → ``"enterprise"``
- Otherwise → ``"business"``

Requirements: 2.1, 2.2, 2.3, 2.4
"""

from __future__ import annotations

import logging

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)


class SupportLevelDetector:
    """Detect the AWS Support plan level for a customer account."""

    def detect_support_level(self, session: boto3.Session) -> str:
        """Return the support level for the account behind *session*.

        Parameters
        ----------
        session:
            A boto3 ``Session`` already assumed into the target customer
            account (with the customer role).

        Returns
        -------
        str
            One of ``"basic"``, ``"business"``, or ``"enterprise"``.
        """
        try:
            support_client = session.client("support", region_name="us-east-1")
            response = support_client.describe_severity_levels(language="en")
            severity_levels = response.get("severityLevels", [])
            return self.classify_severity_levels(severity_levels)
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code", "")
            if error_code == "SubscriptionRequiredException":
                logger.info(
                    "Account has Basic support (SubscriptionRequiredException)."
                )
                return "basic"
            # A denied or failed read is "unknown",
            # never a guessed plan.
            logger.warning(
                "Support level unknown (%s): %s", error_code or "error", exc
            )
            return "unknown"
        except Exception as exc:  # noqa: BLE001
            logger.warning("Support level unknown: %s", exc)
            return "unknown"

    @staticmethod
    def classify_severity_levels(severity_levels: list[dict]) -> str:
        """Classify the support level from a ``describe_severity_levels`` response.

        This is a **pure function** — no side-effects, no API calls.

        Parameters
        ----------
        severity_levels:
            The ``severityLevels`` list returned by the AWS Support API.
            Each element is a dict with at least a ``"code"`` key.

        Returns
        -------
        str
            ``"enterprise"`` if any severity level has ``code == "critical"``,
            otherwise ``"business"``.
        """
        for level in severity_levels:
            if level.get("code") == "critical":
                return "enterprise"
        return "business"
