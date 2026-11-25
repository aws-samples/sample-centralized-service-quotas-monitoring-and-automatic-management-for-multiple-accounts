"""Jira REST API v3 client for QuotaWarden ticket management.

Creates, retrieves, and closes Jira issues for unhappy-path quota events.
Uses basic authentication (email + API token) and urllib for HTTP calls
to avoid adding an external dependency.

Error handling:
- HTTP 401/403: Log authentication error, no retry.
- HTTP 404: Log not-found error, no retry.
- HTTP 5xx: Retry up to 2 times with 2-second delay.

Requirements: 6.4, 6.6
"""

from __future__ import annotations

import base64
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)

_MAX_RETRIES = 2


def _require_https(url: str) -> str:
    """Return *url* if its scheme is https, else raise ValueError.

    The Jira API token is sent in the Authorization header, so it never goes
    to a file:, ftp: or plain-http URL.
    """
    if urllib.parse.urlsplit(str(url or "")).scheme.lower() != "https":
        raise ValueError("Refusing a non-https Jira URL")
    return url
_RETRY_DELAY_SECONDS = 2


class JiraClient:
    """Thin wrapper around the Jira REST API v3 and JSM Service Management API.

    Supports two modes (configured via JIRA_MODE environment variable):
    - "issue" (default): Creates tickets via REST API v3 (POST /rest/api/3/issue)
    - "jsm": Creates tickets via JSM Service Management API
      (POST /rest/servicedeskapi/request) with configurable request type
    """

    def __init__(
        self,
        base_url: str,
        email: str,
        api_token: str,
        project_key: str,
        mode: str = "issue",
        service_desk_id: str = "",
        request_type_id: str = "",
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._project_key = project_key
        self._mode = mode  # "issue" or "jsm"
        self._service_desk_id = service_desk_id
        self._request_type_id = request_type_id
        # Basic auth header: base64(email:api_token)
        credentials = base64.b64encode(
            f"{email}:{api_token}".encode()
        ).decode()
        self._auth_header = f"Basic {credentials}"

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create_issue(
        self,
        summary: str,
        description: str,
        priority: str = "High",
    ) -> str:
        """Create a Jira issue or JSM request and return the issue key.

        When mode is "jsm" and service_desk_id + request_type_id are configured,
        creates a JSM customer request instead of a plain Jira issue.

        Parameters
        ----------
        summary:
            One-line issue summary.
        description:
            Full issue description (plain text).
        priority:
            Jira priority name (default ``"High"``).

        Returns
        -------
        str
            The created issue key, or ``""`` on failure.
        """
        if self._mode == "jsm" and self._service_desk_id and self._request_type_id:
            return self._create_jsm_request(summary, description)
        return self._create_jira_issue(summary, description, priority)

    def _create_jira_issue(
        self,
        summary: str,
        description: str,
        priority: str = "High",
    ) -> str:
        """Create a standard Jira issue via REST API v3."""
        payload: dict[str, Any] = {
            "fields": {
                "project": {"key": self._project_key},
                "summary": summary,
                "description": {
                    "type": "doc",
                    "version": 1,
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [
                                {"type": "text", "text": description},
                            ],
                        }
                    ],
                },
                "issuetype": {"name": "Task"},
                "priority": {"name": priority},
            }
        }

        url = f"{self._base_url}/rest/api/3/issue"
        resp = self._request("POST", url, payload)
        if resp is None:
            return ""

        issue_key = resp.get("key", "")
        logger.info("Created Jira issue %s (mode=issue)", issue_key)
        return issue_key

    def _create_jsm_request(
        self,
        summary: str,
        description: str,
    ) -> str:
        """Create a JSM (Jira Service Management) customer request.

        Uses POST /rest/servicedeskapi/request with the configured
        service desk ID and request type ID.
        """
        payload: dict[str, Any] = {
            "serviceDeskId": self._service_desk_id,
            "requestTypeId": self._request_type_id,
            "requestFieldValues": {
                "summary": summary,
                "description": description,
            },
        }

        url = f"{self._base_url}/rest/servicedeskapi/request"
        resp = self._request("POST", url, payload)
        if resp is None:
            return ""

        issue_key = resp.get("issueKey", "")
        logger.info("Created JSM request %s (mode=jsm)", issue_key)
        return issue_key

    def add_comment(self, issue_key: str, text: str) -> bool:
        """Add a comment to an existing issue. Returns True on success."""
        payload: dict[str, Any] = {
            "body": {
                "type": "doc",
                "version": 1,
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
            }
        }
        url = f"{self._base_url}/rest/api/3/issue/{issue_key}/comment"
        return self._request("POST", url, payload) is not None

    def close_issue(
        self, issue_key: str, resolution_comment: str
    ) -> None:
        """Transition a Jira issue to *Done* with a resolution comment.

        Steps:
        1. Add a comment with the resolution text.
        2. Find the "Done" transition ID.
        3. Execute the transition.

        If any step fails the issue remains open for manual closure.
        """
        # Step 1 — add resolution comment
        comment_payload: dict[str, Any] = {
            "body": {
                "type": "doc",
                "version": 1,
                "content": [
                    {
                        "type": "paragraph",
                        "content": [
                            {"type": "text", "text": resolution_comment},
                        ],
                    }
                ],
            }
        }
        comment_url = (
            f"{self._base_url}/rest/api/3/issue/{issue_key}/comment"
        )
        self._request("POST", comment_url, comment_payload)

        # Step 2 — find the "Done" transition
        transitions_url = (
            f"{self._base_url}/rest/api/3/issue/{issue_key}/transitions"
        )
        transitions_resp = self._request("GET", transitions_url)
        if transitions_resp is None:
            logger.warning(
                "Could not retrieve transitions for %s — issue remains open",
                issue_key,
            )
            return

        done_id: str | None = None
        for t in transitions_resp.get("transitions", []):
            if t.get("name", "").lower() == "done":
                done_id = t["id"]
                break

        if done_id is None:
            logger.warning(
                "No 'Done' transition found for %s — issue remains open",
                issue_key,
            )
            return

        # Step 3 — execute the transition
        transition_url = (
            f"{self._base_url}/rest/api/3/issue/{issue_key}/transitions"
        )
        self._request("POST", transition_url, {"transition": {"id": done_id}})
        logger.info("Closed Jira issue %s", issue_key)

    def get_issue(self, issue_key: str) -> dict:
        """Retrieve issue details.

        Returns
        -------
        dict
            The Jira issue JSON, or ``{}`` on failure.
        """
        url = f"{self._base_url}/rest/api/3/issue/{issue_key}"
        resp = self._request("GET", url)
        return resp if resp is not None else {}

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _request(
        self,
        method: str,
        url: str,
        body: dict | None = None,
    ) -> dict | None:
        """Execute an HTTP request with retry logic for 5xx errors.

        Returns the parsed JSON response, or ``None`` on failure.
        """
        try:
            _require_https(url)
        except ValueError:
            logger.error("Jira base URL is not https; %s request not sent", method)
            return None
        headers = {
            "Authorization": self._auth_header,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        data = json.dumps(body).encode() if body is not None else None

        last_error: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                req = urllib.request.Request(
                    _require_https(url), data=data, headers=headers, method=method
                )
                # B310 reviewed: _require_https() above allows only the https scheme.
                with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310
                    resp_body = resp.read().decode()
                    if resp_body:
                        return json.loads(resp_body)
                    return {}

            except urllib.error.HTTPError as exc:
                status = exc.code
                if status in (401, 403):
                    logger.error(
                        "Jira authentication error (%d) for %s %s",
                        status,
                        method,
                        url,
                    )
                    return None
                if status == 404:
                    logger.error(
                        "Jira resource not found (404) for %s %s",
                        method,
                        url,
                    )
                    return None
                if 500 <= status < 600:
                    last_error = exc
                    if attempt < _MAX_RETRIES:
                        logger.warning(
                            "Jira server error (%d) for %s %s — "
                            "retrying in %ds (attempt %d/%d)",
                            status,
                            method,
                            url,
                            _RETRY_DELAY_SECONDS,
                            attempt + 1,
                            _MAX_RETRIES,
                        )
                        time.sleep(_RETRY_DELAY_SECONDS)
                        continue
                    logger.error(
                        "Jira server error (%d) for %s %s — "
                        "all retries exhausted",
                        status,
                        method,
                        url,
                    )
                    return None
                # Other 4xx — no retry
                logger.error(
                    "Jira HTTP error (%d) for %s %s", status, method, url
                )
                return None

            except (urllib.error.URLError, OSError) as exc:
                last_error = exc
                if attempt < _MAX_RETRIES:
                    logger.warning(
                        "Connection error for %s %s — retrying in %ds "
                        "(attempt %d/%d): %s",
                        method,
                        url,
                        _RETRY_DELAY_SECONDS,
                        attempt + 1,
                        _MAX_RETRIES,
                        exc,
                    )
                    time.sleep(_RETRY_DELAY_SECONDS)
                    continue
                logger.error(
                    "Connection error for %s %s — all retries exhausted: %s",
                    method,
                    url,
                    exc,
                )
                return None

        logger.error("Unexpected retry loop exit for %s %s: %s", method, url, last_error)
        return None
