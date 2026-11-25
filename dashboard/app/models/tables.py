"""DynamoDB table definitions and creation helpers for QuotaWarden."""


TABLE_DEFINITIONS = {
    "HealthEvents": {
        "KeySchema": [
            {"AttributeName": "event_arn", "KeyType": "HASH"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": "event_arn", "AttributeType": "S"},
            {"AttributeName": "account_id", "AttributeType": "S"},
            {"AttributeName": "start_time", "AttributeType": "S"},
        ],
        "GlobalSecondaryIndexes": [
            {
                "IndexName": "EventsByAccount",
                "KeySchema": [
                    {"AttributeName": "account_id", "KeyType": "HASH"},
                    {"AttributeName": "start_time", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
    },
    # pk "<account_id>#<region>", sk "<service_code>#<quota_code>"; sparse
    # UsageIndex on usage_pk/usage_sk and AccountUsageIndex on usage_acct/sk
    # (00-database.yaml).
    "ServiceQuotas": {
        "KeySchema": [
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "usage_pk", "AttributeType": "S"},
            {"AttributeName": "usage_sk", "AttributeType": "S"},
            {"AttributeName": "usage_acct", "AttributeType": "S"},
        ],
        "GlobalSecondaryIndexes": [
            {
                "IndexName": "UsageIndex",
                "KeySchema": [
                    {"AttributeName": "usage_pk", "KeyType": "HASH"},
                    {"AttributeName": "usage_sk", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": "AccountUsageIndex",
                "KeySchema": [
                    {"AttributeName": "usage_acct", "KeyType": "HASH"},
                    {"AttributeName": "sk", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
    },
    "QuotaWardenRecords": {
        "KeySchema": [
            {"AttributeName": "account_id", "KeyType": "HASH"},
            {"AttributeName": "quota_key", "KeyType": "RANGE"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": "account_id", "AttributeType": "S"},
            {"AttributeName": "quota_key", "AttributeType": "S"},
            {"AttributeName": "path_status", "AttributeType": "S"},
            {"AttributeName": "last_updated", "AttributeType": "S"},
        ],
        "GlobalSecondaryIndexes": [
            {
                "IndexName": "QuotasByStatus",
                "KeySchema": [
                    {"AttributeName": "path_status", "KeyType": "HASH"},
                    {"AttributeName": "last_updated", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
    },
    # Holds the ``_direct_scope`` row: the registered account IDs the
    # scheduler publishes for the web tier. Written only by the scheduler.
    "AccountScope": {
        "KeySchema": [
            {"AttributeName": "account_id", "KeyType": "HASH"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": "account_id", "AttributeType": "S"},
        ],
    },
    "QuotaWardenAccountConfig": {
        "KeySchema": [
            {"AttributeName": "account_id", "KeyType": "HASH"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": "account_id", "AttributeType": "S"},
        ],
    },
    "QuotaWardenRegionConfig": {
        "KeySchema": [
            {"AttributeName": "account_id", "KeyType": "HASH"},
            {"AttributeName": "region", "KeyType": "RANGE"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": "account_id", "AttributeType": "S"},
            {"AttributeName": "region", "AttributeType": "S"},
        ],
    },
    "QuotaWardenAssessments": {
        "KeySchema": [
            {"AttributeName": "account_id", "KeyType": "HASH"},
            {"AttributeName": "quota_key", "KeyType": "RANGE"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": "account_id", "AttributeType": "S"},
            {"AttributeName": "quota_key", "AttributeType": "S"},
        ],
    },
    # Account registry. ByStatus projects only the non-secret fields.
    "Accounts": {
        "KeySchema": [
            {"AttributeName": "account_id", "KeyType": "HASH"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": "account_id", "AttributeType": "S"},
            {"AttributeName": "status", "AttributeType": "S"},
        ],
        "GlobalSecondaryIndexes": [
            {
                "IndexName": "ByStatus",
                "KeySchema": [
                    {"AttributeName": "status", "KeyType": "HASH"},
                    {"AttributeName": "account_id", "KeyType": "RANGE"},
                ],
                "Projection": {
                    "ProjectionType": "INCLUDE",
                    "NonKeyAttributes": [
                        "role_arn", "name", "am_mode", "created_at", "updated_at", "tags",
                    ],
                },
            },
        ],
    },
    "Summaries": {
        "KeySchema": [
            {"AttributeName": "scope", "KeyType": "HASH"},
            {"AttributeName": "kind", "KeyType": "RANGE"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": "scope", "AttributeType": "S"},
            {"AttributeName": "kind", "AttributeType": "S"},
        ],
    },
    "AmRequests": {
        "KeySchema": [
            {"AttributeName": "request_id", "KeyType": "HASH"},
            {"AttributeName": "target", "KeyType": "RANGE"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": "request_id", "AttributeType": "S"},
            {"AttributeName": "target", "AttributeType": "S"},
            {"AttributeName": "status", "AttributeType": "S"},
            {"AttributeName": "requested_at", "AttributeType": "S"},
        ],
        "GlobalSecondaryIndexes": [
            {
                "IndexName": "ByStatus",
                "KeySchema": [
                    {"AttributeName": "status", "KeyType": "HASH"},
                    {"AttributeName": "requested_at", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
    },
    "Outbox": {
        "KeySchema": [
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
    },
    "Sessions": {
        "KeySchema": [
            {"AttributeName": "session_id", "KeyType": "HASH"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": "session_id", "AttributeType": "S"},
        ],
    },
}


def get_table_names() -> list[str]:
    """Return all table names."""
    return list(TABLE_DEFINITIONS.keys())


def get_table_definition(table_name: str) -> dict:
    """Return the definition dict for a single table, or raise KeyError."""
    return TABLE_DEFINITIONS[table_name]
