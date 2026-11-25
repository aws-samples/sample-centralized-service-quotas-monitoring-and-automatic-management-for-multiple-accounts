"""Environment-based configuration for QuotaWarden."""

import os


def _csv_set(name: str) -> frozenset[str]:
    """Return a normalized set from a comma-separated environment variable."""
    return frozenset(
        value.strip() for value in os.getenv(name, "").split(",") if value.strip()
    )


class Config:
    """Application configuration loaded from environment variables."""

    # AWS Region
    AWS_REGION = os.getenv("AWS_REGION", "us-east-1")

    # The scheduler is controlled by ENABLE_SCHEDULER.
    # Default on (single-service installs).
    ENABLE_SCHEDULER = os.getenv("ENABLE_SCHEDULER", "true").strip().lower() in (
        "1", "true", "yes", "on",
    )
    # How often the scheduler checks for Collect Now requests
    # and whether a scheduled cycle is due.
    QUOTAWARDEN_SCHEDULER_POLL_SECONDS = int(
        os.getenv("QUOTAWARDEN_SCHEDULER_POLL_SECONDS", "30")
    )

    # Regions QuotaWarden collects in, comma-separated.
    # Fails closed when unset/empty (nothing is collected).
    REGION_ALLOWLIST = _csv_set("REGION_ALLOWLIST")

    # --- Direct cross-account onboarding ---------------------------------------
    # The monitored accounts live in the account registry (the Accounts
    # table, see app/direct_accounts.py). Each one is collected by assuming a
    # customer cross-account role with a mandatory ExternalId.
    # Protocols the dashboard may subscribe to the notification topics.
    NOTIFICATION_PROTOCOLS = os.getenv("NOTIFICATION_PROTOCOLS", "email")
    # Partner-set level thresholds (Watch / Warning / Critical).
    from app.quota_insights import thresholds_from as _thresholds_from
    QUOTA_THRESHOLDS = _thresholds_from(os.environ)
    # Role-name prefix guardrail so the assumable surface (and IAM Resource)
    # stays constrained. Registered direct roles must start with this.
    # An empty value (e.g. a blank CloudFormation parameter) means the default:
    # STS rejects an empty RoleSessionName.
    DIRECT_ROLE_NAME_PREFIX = (
        os.getenv("DIRECT_ROLE_NAME_PREFIX", "").strip() or "QuotaWarden-Direct-"
    )
    DIRECT_ROLE_SESSION_NAME = (
        os.getenv("DIRECT_ROLE_SESSION_NAME", "").strip() or "quotawarden-direct"
    )

    # DynamoDB table name prefix (for isolated deployments)
    # E.g. "qg-dev-" → tables become "qg-dev-QuotaWardenAccountConfig", etc.
    TABLE_PREFIX = os.getenv("TABLE_PREFIX", "")

    # Scale: stack name (KMS encryption context, key alias) and full-name
    # overrides for the scale tables. Unset overrides fall back to
    # TABLE_PREFIX + logical name.
    STACK_NAME = os.getenv("QW_STACK_NAME") or TABLE_PREFIX.rstrip("-")
    TABLE_ACCOUNTS = os.getenv("TABLE_ACCOUNTS", "")
    TABLE_SUMMARIES = os.getenv("TABLE_SUMMARIES", "")
    TABLE_AM_REQUESTS = os.getenv("TABLE_AM_REQUESTS", "")
    TABLE_OUTBOX = os.getenv("TABLE_OUTBOX", "")
    TABLE_SESSIONS = os.getenv("TABLE_SESSIONS", "")
    USAGE_INDEX_NAME = os.getenv("USAGE_INDEX_NAME", "UsageIndex")
    EXTERNAL_ID_KEY_ALIAS = (
        os.getenv("EXTERNAL_ID_KEY_ALIAS") or f"alias/{STACK_NAME}-externalid"
    )

    # API key for REST API authentication
    API_KEY = os.getenv("API_KEY", "")


    # Flask settings
    DEBUG = os.getenv("FLASK_DEBUG", "false").lower() in ("true", "1", "yes")
    # Local dev server only (the container uses gunicorn). Loopback by default.
    HOST = os.getenv("FLASK_HOST", "127.0.0.1")
    PORT = int(os.getenv("FLASK_PORT", "5000"))

    # QuotaWarden settings
    QUOTAWARDEN_COLLECTION_INTERVAL = int(
        os.getenv("QUOTAWARDEN_COLLECTION_INTERVAL", "86400")
    )  # 24 hours (quota utilization)
    QUOTAWARDEN_COLLECT_COOLDOWN = int(
        os.getenv("QUOTAWARDEN_COLLECT_COOLDOWN", "28800")
    )  # 8 hours — minimum interval between manual "Collect Now" triggers
    # Rolling dispatch and the scheduler's request thread.
    QUOTAWARDEN_DISPATCH_TICK_SECONDS = int(os.getenv("QUOTAWARDEN_DISPATCH_TICK_SECONDS", "300"))
    QUOTAWARDEN_DISPATCH_MAX_PER_TICK = int(os.getenv("QUOTAWARDEN_DISPATCH_MAX_PER_TICK", "2000"))
    QUOTAWARDEN_JOB_INFLIGHT_SECONDS = int(os.getenv("QUOTAWARDEN_JOB_INFLIGHT_SECONDS", "3600"))
    QUOTAWARDEN_REQUEST_WORKERS = int(os.getenv("QUOTAWARDEN_REQUEST_WORKERS", "10"))
    QUOTAWARDEN_LEASE_SECONDS = int(os.getenv("QUOTAWARDEN_LEASE_SECONDS", "900"))
    # The Outbox digest is sent this often, with at most this many lines.
    QUOTAWARDEN_DIGEST_INTERVAL_SECONDS = int(os.getenv("QUOTAWARDEN_DIGEST_INTERVAL_SECONDS", "3600"))
    QUOTAWARDEN_DIGEST_MAX_ITEMS = int(os.getenv("QUOTAWARDEN_DIGEST_MAX_ITEMS", "50"))
    SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", "")
    JIRA_BASE_URL = os.getenv("JIRA_BASE_URL", "")
    JIRA_EMAIL = os.getenv("JIRA_EMAIL", "")
    JIRA_API_TOKEN = os.getenv("JIRA_API_TOKEN", "")
    JIRA_PROJECT_KEY = os.getenv("JIRA_PROJECT_KEY", "")
    # Jira ticket creation mode: "issue" (default, REST API v3) or "jsm" (Service Management request)
    JIRA_MODE = os.getenv("JIRA_MODE", "issue")
    # JSM-specific: service desk ID and request type ID (required when JIRA_MODE=jsm)
    JIRA_SERVICE_DESK_ID = os.getenv("JIRA_SERVICE_DESK_ID", "")
    JIRA_REQUEST_TYPE_ID = os.getenv("JIRA_REQUEST_TYPE_ID", "")

    # QuotaWarden SQS Dispatcher settings
    SQS_QUEUE_URL = os.getenv("SQS_QUEUE_URL", "")
    DISPATCH_METADATA_TABLE = os.getenv(
        "DISPATCH_METADATA_TABLE", "QuotaWardenAccountConfig"
    )

    # QuotaWarden Multi-Region settings
    # Health events whose latest change is older than this
    # are recorded but never notified (Slack/Jira/SNS). 0 disables the cutoff.
    QUOTAWARDEN_MAX_EVENT_AGE_DAYS = int(
        os.getenv("QUOTAWARDEN_MAX_EVENT_AGE_DAYS", "7")
    )
    # Notifications per quota: an open Action required record gets one
    # reminder per channel every QUOTAWARDEN_REMINDER_DAYS days (0: none). A
    # new event for that quota notifies again only when the level rises,
    # utilization rises by more than QUOTAWARDEN_ESCALATION_DELTA_PCT points,
    # or another event family appears.
    QUOTAWARDEN_REMINDER_DAYS = int(os.getenv("QUOTAWARDEN_REMINDER_DAYS", "7") or 7)
    QUOTAWARDEN_ESCALATION_DELTA_PCT = float(os.getenv("QUOTAWARDEN_ESCALATION_DELTA_PCT", "2") or 2)
    # Optional: resolve an Action required record once the collector reads
    # utilization below the warning threshold in this many collections in a row.
    QUOTAWARDEN_AUTO_RESOLVE_BELOW_THRESHOLD = os.getenv(
        "QUOTAWARDEN_AUTO_RESOLVE_BELOW_THRESHOLD", "false").strip().lower() in ("1", "true", "yes", "on")
    QUOTAWARDEN_AUTO_RESOLVE_COLLECTIONS = int(os.getenv("QUOTAWARDEN_AUTO_RESOLVE_COLLECTIONS", "2") or 2)

    QUOTAWARDEN_REGIONS = os.getenv("QUOTAWARDEN_REGIONS", "")
    QUOTAWARDEN_REGION_WORKERS = int(os.getenv("QUOTAWARDEN_REGION_WORKERS", "10"))
    # Weekly Cost Explorer check for spend in regions QuotaWarden does not
    # scan (USD 0.01 per account per day). "false" turns it off.
    QUOTAWARDEN_REGION_GAP_CHECK = os.getenv("QUOTAWARDEN_REGION_GAP_CHECK", "true").strip().lower() in (
        "1", "true", "yes", "on")
    # Days between two region gap checks of one account.
    QUOTAWARDEN_REGION_GAP_INTERVAL_DAYS = int(os.getenv("QUOTAWARDEN_REGION_GAP_INTERVAL_DAYS", "7"))
    QUOTAWARDEN_ACCOUNT_WORKERS = int(os.getenv("QUOTAWARDEN_ACCOUNT_WORKERS", "20"))

    # SNS Notification Topics (optional)
    SNS_HEALTH_TOPIC_ARN = os.getenv("SNS_HEALTH_TOPIC_ARN", "")
    SNS_ALERTS_TOPIC_ARN = os.getenv("SNS_ALERTS_TOPIC_ARN", "")

    # CORS
    CORS_ORIGINS = os.getenv("CORS_ORIGINS", "http://localhost:5173")

    # Cognito authentication
    COGNITO_USER_POOL_ID = os.getenv("COGNITO_USER_POOL_ID", "")
    COGNITO_APP_CLIENT_ID = os.getenv("COGNITO_APP_CLIENT_ID", "")
    COGNITO_APP_CLIENT_SECRET = os.getenv("COGNITO_APP_CLIENT_SECRET", "")
    COGNITO_DOMAIN = os.getenv("COGNITO_DOMAIN", "")
    CLOUDFRONT_DOMAIN = os.getenv("CLOUDFRONT_DOMAIN", "")
    # Public hostname of the dashboard (the API Gateway execute-api host).
    # CLOUDFRONT_DOMAIN is the older name and still works.
    DASHBOARD_DOMAIN = os.getenv("DASHBOARD_DOMAIN", "") or os.getenv("CLOUDFRONT_DOMAIN", "")
    # URL prefix the dashboard is served under (the API Gateway stage, /prod).
    QW_BASE_PATH = os.getenv("QW_BASE_PATH", "").rstrip("/")
    FLASK_SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "")
