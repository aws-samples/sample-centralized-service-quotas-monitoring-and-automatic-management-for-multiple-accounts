"""DynamoDB client wrapper providing CRUD methods for all portal tables."""

import logging
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key

from app.config import Config
from app.models.tables import TABLE_DEFINITIONS

logger = logging.getLogger(__name__)

_DEFAULT_THROUGHPUT = {"ReadCapacityUnits": 5, "WriteCapacityUnits": 5}


class DynamoDBClient:
    """Thin wrapper around a boto3 DynamoDB resource scoped to the Infrastructure account."""

    def __init__(
        self,
        profile_name: str | None = None,
        region: str | None = None,
        endpoint_url: str | None = None,
    ):
        session_kwargs: dict[str, Any] = {}
        profile = profile_name or ""
        if profile:
            session_kwargs["profile_name"] = profile
        session_kwargs["region_name"] = region or Config.AWS_REGION

        session = boto3.Session(**session_kwargs)
        resource_kwargs: dict[str, Any] = {}
        if endpoint_url:
            resource_kwargs["endpoint_url"] = endpoint_url
        self._resource = session.resource("dynamodb", **resource_kwargs)

    # ------------------------------------------------------------------
    # Table management
    # ------------------------------------------------------------------

    def create_tables(self) -> list[str]:
        """Create all 9 DynamoDB tables. Returns the list of created table names."""
        created: list[str] = []
        existing = {t.name for t in self._resource.tables.all()}

        for table_name, definition in TABLE_DEFINITIONS.items():
            if table_name in existing:
                logger.info("Table %s already exists, skipping", table_name)
                continue

            create_kwargs: dict[str, Any] = {
                "TableName": table_name,
                "KeySchema": definition["KeySchema"],
                "AttributeDefinitions": definition["AttributeDefinitions"],
                "BillingMode": "PAY_PER_REQUEST",
            }

            if "GlobalSecondaryIndexes" in definition:
                gsis = []
                for gsi in definition["GlobalSecondaryIndexes"]:
                    gsis.append(
                        {
                            "IndexName": gsi["IndexName"],
                            "KeySchema": gsi["KeySchema"],
                            "Projection": gsi["Projection"],
                        }
                    )
                create_kwargs["GlobalSecondaryIndexes"] = gsis

            self._resource.create_table(**create_kwargs)
            logger.info("Created table %s", table_name)
            created.append(table_name)

        return created

    # Logical table -> Config attribute holding a full-name override.
    _TABLE_OVERRIDES = {
        "Accounts": "TABLE_ACCOUNTS",
        "Summaries": "TABLE_SUMMARIES",
        "AmRequests": "TABLE_AM_REQUESTS",
        "Outbox": "TABLE_OUTBOX",
        "Sessions": "TABLE_SESSIONS",
    }

    def _table(self, name: str):
        """Return a Table resource handle (full-name override, else prefix)."""
        override = getattr(Config, self._TABLE_OVERRIDES.get(name, ""), "") or ""
        return self._resource.Table(override or f"{Config.TABLE_PREFIX}{name}")

    # ------------------------------------------------------------------
    # Generic CRUD helpers
    # ------------------------------------------------------------------

    def put_item(self, table_name: str, item: dict) -> None:
        """Put a single item into *table_name*."""
        self._table(table_name).put_item(Item=item)

    @staticmethod
    def _values_differ(existing_val, new_val) -> bool:
        """Compare two values, handling Decimal/float/int equivalence.

        DynamoDB returns numbers as Decimal. Application code may pass float or int.
        This method normalises both sides to str for comparison to avoid
        Decimal('87.3') != 87.3 false positives.
        """
        from decimal import Decimal
        if existing_val is None and new_val is None:
            return False
        if existing_val is None or new_val is None:
            return True
        # Boolean guard — bool is subclass of int, must check before numeric
        if isinstance(existing_val, bool) or isinstance(new_val, bool):
            return existing_val != new_val
        # Normalise numeric types to string for comparison
        if isinstance(existing_val, (Decimal, float, int)) and isinstance(new_val, (Decimal, float, int)):
            return str(existing_val) != str(Decimal(str(new_val)))
        return existing_val != new_val

    def put_item_if_changed(
        self,
        table_name: str,
        key: dict,
        item: dict,
        change_fields: list[str],
    ) -> bool:
        """Write *item* only if any of *change_fields* differ from the stored value.

        Always updates ``last_checked`` via a cheap ``update_item`` call to keep
        the timestamp current without a full write when nothing has changed.

        Returns ``True`` if a full ``put_item`` was performed, ``False`` if only
        ``last_checked`` was touched (or the record was unchanged with no
        ``last_checked`` field to update).
        """
        existing = self.get_item(table_name, key)
        if existing is None or any(
            self._values_differ(existing.get(f), item.get(f)) for f in change_fields
        ):
            self._table(table_name).put_item(Item=item)
            return True

        # State unchanged — touch last_checked cheaply if present in item
        last_checked = item.get("last_checked")
        if last_checked:
            try:
                self._table(table_name).update_item(
                    Key=key,
                    UpdateExpression="SET last_checked = :ts",
                    ExpressionAttributeValues={":ts": last_checked},
                )
            except Exception:
                logger.debug(
                    "put_item_if_changed: update_item for last_checked failed "
                    "on %s %s — ignoring",
                    table_name,
                    key,
                )
        return False

    def update_item(
        self,
        table_name: str,
        key: dict,
        update_expression: str,
        values: dict,
        names: dict | None = None,
    ) -> None:
        """Unconditional UpdateItem (creates the item if absent)."""
        kwargs: dict[str, Any] = {
            "Key": key,
            "UpdateExpression": update_expression,
            "ExpressionAttributeValues": values,
        }
        if names:
            kwargs["ExpressionAttributeNames"] = names
        self._table(table_name).update_item(**kwargs)

    def update_item_conditional(
        self,
        table_name: str,
        key: dict,
        update_expression: str,
        condition_expression: str,
        values: dict,
        names: dict | None = None,
    ) -> bool:
        """Conditional UpdateItem. Returns False if the condition failed."""
        from botocore.exceptions import ClientError

        kwargs: dict[str, Any] = {
            "Key": key,
            "UpdateExpression": update_expression,
            "ConditionExpression": condition_expression,
            "ExpressionAttributeValues": values,
        }
        if names:
            kwargs["ExpressionAttributeNames"] = names
        try:
            self._table(table_name).update_item(**kwargs)
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == (
                "ConditionalCheckFailedException"
            ):
                return False
            raise

    def claim_notification(
        self, table_name: str, key: dict, version: str, now=None
    ) -> bool:
        """Atomically claim the right to notify for *version* of an event.

        Every version that was
        ever notified is kept in ``notified_versions``, so A -> B -> A does not
        notify A twice. ``notified_version`` still holds the latest one.
        ``notify_attempts`` starts at 1: the claim itself counts the sends,
        so retries stay bounded even when no delivery result can be stored.
        Returns True for the single caller that wins, False when this version
        was already claimed.
        """
        from datetime import datetime, timezone

        from botocore.exceptions import ClientError

        now = now or datetime.now(timezone.utc)
        try:
            self._table(table_name).update_item(
                Key=key,
                # notified_at lets a claim whose delivery never got
                # recorded (crash in between) be retried later.
                UpdateExpression=(
                    "SET notified_version = :v, notified_at = :t, notify_attempts = :one "
                    "ADD notified_versions :vs REMOVE notify_state"
                ),
                ConditionExpression=(
                    "(attribute_not_exists(notified_versions) OR NOT contains(notified_versions, :v)) "
                    "AND (attribute_not_exists(notified_version) OR notified_version <> :v)"
                ),
                ExpressionAttributeValues={
                    ":v": version, ":vs": {version}, ":one": 1, ":t": now.isoformat(),
                },
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == (
                "ConditionalCheckFailedException"
            ):
                return False
            raise

    def take_notify_retry(
        self, table_name: str, key: dict, version: str, max_attempts: int, now=None
    ) -> int | None:
        """Take one more send attempt on the claim of *version*.

        A conditional UpdateItem adds 1 to ``notify_attempts`` while it is
        below *max_attempts* and the claim is still for *version*. Returns
        the new attempt number, or None when no attempt is left (the claim is
        then marked ``notify_state = failed_permanent``) or the claim moved
        to another version.
        """
        from datetime import datetime, timezone

        from botocore.exceptions import ClientError

        now = now or datetime.now(timezone.utc)
        table = self._table(table_name)
        try:
            resp = table.update_item(
                Key=key,
                UpdateExpression="SET notify_attempts = if_not_exists(notify_attempts, :one) + :one, notified_at = :t",
                ConditionExpression=(
                    "notified_version = :v AND attribute_not_exists(notify_state) "
                    "AND (attribute_not_exists(notify_attempts) OR notify_attempts < :max)"
                ),
                ExpressionAttributeValues={":v": version, ":one": 1, ":max": int(max_attempts),
                                           ":t": now.isoformat()},
                ReturnValues="UPDATED_NEW",
            )
            return int(resp.get("Attributes", {}).get("notify_attempts", 0))
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
        try:
            table.update_item(
                Key=key,
                UpdateExpression="SET notify_state = :perm",
                ConditionExpression=(
                    "notified_version = :v AND attribute_not_exists(notify_state) "
                    "AND notify_attempts >= :max"
                ),
                ExpressionAttributeValues={":v": version, ":perm": "failed_permanent",
                                           ":max": int(max_attempts)},
            )
            logger.error("QW_NOTIFY_GIVE_UP: %s %s: no delivery after %d attempts; not retried again",
                         table_name, key, int(max_attempts))
            from app.services import metrics
            metrics.notify_give_up()
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
        return None

    def record_notified(self, table_name: str, key: dict, *, at: str, level: str,
                        utilization_pct, family: str, arn: str, reset: bool) -> None:
        """Quota-level notification state after an initial alert, escalation or reminder.

        ``reset`` (a new alert) starts the families, reminders and the
        auto-resolve count of collections below the threshold over.
        """
        from decimal import Decimal

        sets = ["last_notified_at = :at", "notified_level = :lvl", "notified_utilization_pct = :u"]
        values: dict = {":at": at, ":lvl": level,
                        ":u": None if utilization_pct is None else Decimal(str(utilization_pct))}
        adds = []
        if family:
            values[":fam"] = {family}
            if reset:
                sets.append("notified_families = :fam")
            else:
                adds.append("notified_families :fam")
        if arn:
            values[":arn"] = {arn}
            adds.append("event_arns :arn")
        if reset:
            sets += ["reminders_sent = :zero", "below_threshold_count = :zero"]
            values[":zero"] = 0
        expr = "SET " + ", ".join(sets) + (" ADD " + ", ".join(adds) if adds else "")
        if reset:
            expr += " REMOVE below_threshold_reading_at"
        self._table(table_name).update_item(Key=key, UpdateExpression=expr,
                                            ExpressionAttributeValues=values)

    def record_reminder(self, table_name: str, key: dict, at: str) -> None:
        self._table(table_name).update_item(
            Key=key, UpdateExpression="SET last_notified_at = :at ADD reminders_sent :one",
            ExpressionAttributeValues={":at": at, ":one": 1})

    def link_event(self, table_name: str, key: dict, *, arn: str, at: str, closed: bool) -> None:
        """Link a quiet event to the quota's record: ARN history and last seen time."""
        sets = ["last_seen_at = :at"]
        values: dict = {":at": at}
        if closed:
            sets.append("last_event_closed_at = :at")
        expr = "SET " + ", ".join(sets)
        if arn:
            expr += " ADD event_arns :arn"
            values[":arn"] = {arn}
        self._table(table_name).update_item(Key=key, UpdateExpression=expr,
                                            ExpressionAttributeValues=values)

    def record_delivery(
        self, table_name: str, key: dict, channel: str, version: str,
        status: str, ref: str | None = None,
    ) -> dict:
        """Store one channel's outcome for a version.

        Each channel has its own attribute (``delivery_sns``, ``delivery_slack``,
        ``delivery_jira``) written with a single SET, so concurrent updates of
        other channels or of the record can't erase it.
        """
        from datetime import datetime, timezone

        attr = f"delivery_{channel}"
        previous = (self.get_item(table_name, key) or {}).get(attr) or {}
        attempts = int(previous.get("attempts", 0)) + 1 if previous.get("version") == version else 1
        entry = {
            "version": version,
            "status": status,
            "attempts": attempts,
            "at": datetime.now(timezone.utc).isoformat(),
        }
        if ref:
            entry["ref"] = ref
        self._table(table_name).update_item(
            Key=key,
            UpdateExpression="SET #d = :d",
            ExpressionAttributeNames={"#d": attr},
            ExpressionAttributeValues={":d": entry},
        )
        return entry

    # Attributes owned by the notification bookkeeping. merge_item never
    # writes them, so a record refresh can't erase a delivery marker.
    NOTIFICATION_MARKERS = (
        "notified_version", "notified_versions", "notified_at",
        "notify_attempts", "notify_state",
        "delivery_sns", "delivery_slack", "delivery_jira",
        # Notifications per quota (notification_gate.decide / reminders).
        "last_notified_at", "notified_level", "notified_utilization_pct",
        "notified_families", "event_arns", "reminders_sent",
        "last_seen_at", "last_event_closed_at", "below_threshold_count",
        "below_threshold_reading_at",
    )

    def merge_item(self, table_name: str, key: dict, item: dict,
                   protected: tuple[str, ...] = NOTIFICATION_MARKERS) -> None:
        """SET the given attributes on a row (creating it if needed).

        Unlike put_item, attributes not in *item*, and the *protected* ones,
        are left as they are.
        """
        fields = {k: v for k, v in item.items() if k not in key and k not in protected}
        if not fields:
            return
        names = {f"#a{i}": k for i, k in enumerate(fields)}
        values = {f":v{i}": v for i, v in enumerate(fields.values())}
        expr = "SET " + ", ".join(f"#a{i} = :v{i}" for i in range(len(fields)))
        self._table(table_name).update_item(
            Key=key, UpdateExpression=expr,
            ExpressionAttributeNames=names, ExpressionAttributeValues=values,
        )

    def get_item(self, table_name: str, key: dict) -> dict | None:
        """Get a single item by primary key. Returns ``None`` when not found."""
        resp = self._table(table_name).get_item(Key=key)
        return resp.get("Item")

    def delete_item(self, table_name: str, key: dict) -> None:
        """Delete a single item by primary key."""
        self._table(table_name).delete_item(Key=key)

    def query(
        self,
        table_name: str,
        key_condition: Any,
        index_name: str | None = None,
        filter_expression: Any | None = None,
        scan_forward: bool = True,
        limit: int | None = None,
    ) -> list[dict]:
        """Query a table or GSI and follows every page."""
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": key_condition,
            "ScanIndexForward": scan_forward,
        }
        if index_name:
            kwargs["IndexName"] = index_name
        if filter_expression is not None:
            kwargs["FilterExpression"] = filter_expression
        if limit is not None:
            kwargs["Limit"] = limit

        table = self._table(table_name)
        items: list[dict] = []
        while True:
            resp = table.query(**kwargs)
            items.extend(resp.get("Items", []))
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
            kwargs["ExclusiveStartKey"] = last_key
        return items

    def scan(
        self,
        table_name: str,
        filter_expression: Any | None = None,
    ) -> list[dict]:
        """Full-table scan and follows every page."""
        kwargs: dict[str, Any] = {}
        if filter_expression is not None:
            kwargs["FilterExpression"] = filter_expression

        table = self._table(table_name)
        items: list[dict] = []
        while True:
            resp = table.scan(**kwargs)
            items.extend(resp.get("Items", []))
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
            kwargs["ExclusiveStartKey"] = last_key
        return items

    @staticmethod
    def _projection(projection) -> tuple[str, dict]:
        """Attribute names -> (ProjectionExpression, ExpressionAttributeNames)."""
        names = {f"#p{i}": attr for i, attr in enumerate(projection)}
        return ", ".join(names), names

    def update_fields(
        self,
        table_name: str,
        key: dict,
        fields: dict,
        *,
        existing: dict | None = None,
        create_defaults: dict | None = None,
    ) -> bool:
        """SET only the attributes of *fields* that differ from *existing*.

        *create_defaults* are written with ``if_not_exists`` (kept when the
        row already has them). Returns False and writes nothing when no
        attribute of *fields* differs.
        """
        existing = existing or {}
        changed = {
            k: v for k, v in fields.items()
            if k not in key and self._values_differ(existing.get(k), v)
        }
        if not changed:
            return False
        defaults = {
            k: v for k, v in (create_defaults or {}).items()
            if k not in key and k not in changed
        }
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        parts: list[str] = []
        for i, (attr, value) in enumerate(changed.items()):
            names[f"#f{i}"] = attr
            values[f":f{i}"] = value
            parts.append(f"#f{i} = :f{i}")
        for i, (attr, value) in enumerate(defaults.items()):
            names[f"#d{i}"] = attr
            values[f":d{i}"] = value
            parts.append(f"#d{i} = if_not_exists(#d{i}, :d{i})")
        self._table(table_name).update_item(
            Key=key,
            UpdateExpression="SET " + ", ".join(parts),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
        return True

    def query_page(
        self,
        table_name: str,
        key_condition: Any,
        index_name: str | None = None,
        projection=None,
        limit: int | None = None,
        start_key: dict | None = None,
        scan_forward: bool = True,
    ) -> tuple[list[dict], dict | None]:
        """One Query page. Returns (items, LastEvaluatedKey or None)."""
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": key_condition,
            "ScanIndexForward": scan_forward,
        }
        if index_name:
            kwargs["IndexName"] = index_name
        if projection:
            kwargs["ProjectionExpression"], kwargs["ExpressionAttributeNames"] = (
                self._projection(projection)
            )
        if limit is not None:
            kwargs["Limit"] = limit
        if start_key:
            kwargs["ExclusiveStartKey"] = start_key
        resp = self._table(table_name).query(**kwargs)
        return resp.get("Items", []), resp.get("LastEvaluatedKey")

    def query_count(
        self,
        table_name: str,
        key_condition: Any,
        index_name: str | None = None,
    ) -> int:
        """Number of items matching *key_condition* (Select=COUNT, paginated)."""
        kwargs: dict[str, Any] = {"KeyConditionExpression": key_condition, "Select": "COUNT"}
        if index_name:
            kwargs["IndexName"] = index_name
        table = self._table(table_name)
        total = 0
        while True:
            resp = table.query(**kwargs)
            total += int(resp.get("Count", 0))
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                return total
            kwargs["ExclusiveStartKey"] = last_key

    def scan_projected(
        self,
        table_name: str,
        projection,
        filter_expression: Any | None = None,
    ) -> list[dict]:
        """Paginated scan returning only the *projection* attributes."""
        kwargs: dict[str, Any] = {}
        kwargs["ProjectionExpression"], kwargs["ExpressionAttributeNames"] = (
            self._projection(projection)
        )
        if filter_expression is not None:
            kwargs["FilterExpression"] = filter_expression
        table = self._table(table_name)
        items: list[dict] = []
        while True:
            resp = table.scan(**kwargs)
            items.extend(resp.get("Items", []))
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
            kwargs["ExclusiveStartKey"] = last_key
        return items

    # ------------------------------------------------------------------
    # HealthEvents
    # ------------------------------------------------------------------

    def put_health_event(self, item: dict) -> None:
        self.put_item("HealthEvents", item)

    def get_health_event(self, event_arn: str) -> dict | None:
        return self.get_item("HealthEvents", {"event_arn": event_arn})

    # ------------------------------------------------------------------
    # ServiceQuotas
    # ------------------------------------------------------------------

    @staticmethod
    def service_quota_key(account_id: str, quota_key: str) -> dict:
        """``"<svc>#<code>#<region>"`` -> ``{pk, sk}``."""
        service_code, quota_code, region = quota_key.split("#", 2)
        return {"pk": f"{account_id}#{region}", "sk": f"{service_code}#{quota_code}"}

    def put_service_quota(self, item: dict) -> None:
        """Put a quota row; fills ``pk``/``sk`` from the row when absent."""
        if "pk" not in item or "sk" not in item:
            item = dict(item)
            parts = str(item.get("quota_key", "")).split("#")
            region = item.get("region") or (parts[2] if len(parts) > 2 else "")
            service_code = item.get("service_code") or parts[0]
            quota_code = item.get("quota_code") or (parts[1] if len(parts) > 1 else "")
            item.setdefault("pk", f"{item['account_id']}#{region}")
            item.setdefault("sk", f"{service_code}#{quota_code}")
        self.put_item("ServiceQuotas", item)

    def get_service_quota(self, account_id: str, quota_key: str) -> dict | None:
        return self.get_item("ServiceQuotas", self.service_quota_key(account_id, quota_key))

    def query_service_quotas(self, account_id: str) -> list[dict]:
        """All quota rows of an account: one partition per allowed region."""
        rows: list[dict] = []
        for region in sorted(Config.REGION_ALLOWLIST or ()):
            rows.extend(self.query("ServiceQuotas", Key("pk").eq(f"{account_id}#{region}")))
        return rows
