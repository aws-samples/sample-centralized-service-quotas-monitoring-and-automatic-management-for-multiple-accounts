#!/usr/bin/env python3
"""Write QuotaWarden account registry items (the ``<stack>-Accounts`` table).

Used by the onboarding scripts in deploy/scripts. Each account is one
DynamoDB item; nothing else in the deployment changes, so adding or removing
an account needs no stack update and no restart.

Usage:
    accounts_registry.py --stack S --region R [--prefix P] [--requested-by NAME] <command> ...

Commands:
    add <rows-file>                 add or update the accounts in a rows file
    bulk-add <rows-file>            same as add (one line per account)
    remove <account-id> [--purge] [--yes]
    bulk-remove <ids-file> [--purge] [--yes]
    rotate <account-id|--all|ids-file>
                                    start a two-phase ExternalId rotation;
                                    the new ExternalId comes from
                                    QW_NEW_EXTERNAL_ID
    rotate-finish <account-id|--all|ids-file>
                                    drop the previous ExternalId

The rows file is the JSON list written by ``merge-direct-accounts.py
normalize`` (mode 0600). ExternalIds come only from that file or from the
environment (QW_EXTERNAL_ID, QW_NEW_EXTERNAL_ID), never from argv, and are
never printed: the output holds counts and account IDs only.

Write rules (two operators can run the scripts at the same time without
losing a field):
- a new (or removed) account: PutItem conditioned on
  ``attribute_not_exists(account_id) OR status = removed``;
- an existing account: UpdateItem of the changed attributes only,
  conditioned on the ``updated_at`` that was read; a conflict re-reads the
  item (at most 3 times);
- remove: status ``removed`` and the ciphertexts deleted, conditioned on the
  item existing and not being removed already. The last registered account
  can't be removed.

Exit codes: 0 ok, 1 an account failed or invalid input, 2 usage.
"""
from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import re
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "qw_direct_role_mapping", REPO / "dashboard" / "app" / "direct_role_mapping.py"
)
drm = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = drm  # dataclasses look the module up by name
_spec.loader.exec_module(drm)

WORKERS = 16
UPDATE_ATTEMPTS = 3
REQUEST_TTL_DAYS = 30
_ACCOUNT_ID = re.compile(r"^[0-9]{12}$")
_EXTERNAL_ID = re.compile(r"^[\w+=,.@:/-]+$")
ACTIVE, PAUSED, REMOVED = "active", "paused", "removed"


class RegistryError(Exception):
    """An input or state problem; the message never holds an ExternalId."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def valid_external_id(value: str) -> bool:
    return 8 <= len(value) <= 1224 and bool(_EXTERNAL_ID.fullmatch(value))


def read_ids(path: str) -> list[str]:
    """Account IDs from a text file (one per line), CSV with an account_id
    column, or JSON (list of IDs or objects, or the account map format)."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise RegistryError(f"cannot read {path}: {exc.strerror}") from None
    ids: list[str] = []
    stripped = text.lstrip()
    if stripped[:1] in ("[", "{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise RegistryError(f"{path} is not valid JSON") from None
        if isinstance(data, dict):
            ids = [str(k) for k in data]
        elif isinstance(data, list):
            ids = [str(v.get("account_id", "")) if isinstance(v, dict) else str(v) for v in data]
        else:
            raise RegistryError(f"{path} must hold a JSON list or object")
    else:
        lines = [ln.strip() for ln in text.splitlines()
                 if ln.strip() and not ln.lstrip().startswith("#")]
        if lines and "account_id" in lines[0].lower():
            header = [h.strip().lower() for h in lines[0].split(",")]
            col = header.index("account_id")
            ids = [ln.split(",")[col].strip() if len(ln.split(",")) > col else "" for ln in lines[1:]]
        else:
            ids = lines
    bad = [i for i in ids if not _ACCOUNT_ID.fullmatch(i)]
    if bad:
        raise RegistryError(f"{path}: account IDs must be 12 digits (got {bad[0]!r})")
    seen: set[str] = set()
    out = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            out.append(i)
    if not out:
        raise RegistryError(f"no account IDs in {path}")
    return out


def read_rows(path: str) -> list[dict]:
    """Validated rows written by ``merge-direct-accounts.py normalize``."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise RegistryError(f"cannot read the rows file {path}") from None
    if not isinstance(data, list) or not data:
        raise RegistryError(f"{path} must hold a non-empty JSON list")
    env_external_id = os.environ.get("QW_EXTERNAL_ID", "")
    rows = []
    for row in data:
        if not isinstance(row, dict):
            raise RegistryError(f"{path}: every row must be an object")
        rows.append({
            "account_id": str(row.get("account_id") or ""),
            "role_arn": str(row.get("role_arn") or ""),
            "external_id": str(row.get("external_id") or "") or env_external_id,
            "name": str(row.get("name") or ""),
            "am_mode": str(row.get("am_mode") or ""),
        })
    return rows


class Registry:
    """The registry tables of one stack."""

    def __init__(self, stack: str, region: str, prefix: str = "", requested_by: str = "",
                 session=None, out=None):
        import boto3
        self.stack = stack
        self.region = region
        self.prefix = prefix or drm.DEFAULT_DIRECT_ROLE_NAME_PREFIX
        self.requested_by = requested_by or "accounts_registry.py"
        self._session = session or boto3.session.Session(region_name=region)
        self._local = threading.local()
        self._out = out or sys.stdout
        self._print_lock = threading.Lock()
        self.kms = self._session.client("kms", region_name=region)
        self.alias = f"alias/{stack}-externalid"

    # -- plumbing ---------------------------------------------------------

    def table(self, logical: str):
        """Per-thread DynamoDB Table resource (resources aren't thread-safe)."""
        cache = getattr(self._local, "tables", None)
        if cache is None:
            cache = self._local.tables = {}
            self._local.resource = self._session.resource("dynamodb", region_name=self.region)
        if logical not in cache:
            cache[logical] = self._local.resource.Table(f"{self.stack}-{logical}")
        return cache[logical]

    def say(self, line: str) -> None:
        with self._print_lock:
            print(line, file=self._out)

    def _context(self, account_id: str) -> dict:
        return {"qw_stack": self.stack, "account_id": account_id}

    def encrypt(self, account_id: str, value: str) -> str:
        resp = self.kms.encrypt(KeyId=self.alias, Plaintext=value.encode("utf-8"),
                                EncryptionContext=self._context(account_id))
        return base64.b64encode(resp["CiphertextBlob"]).decode("ascii")

    def decrypt(self, account_id: str, ciphertext) -> str | None:
        """Plaintext, or None when the ciphertext can't be decrypted."""
        try:
            resp = self.kms.decrypt(CiphertextBlob=base64.b64decode(str(ciphertext)),
                                    EncryptionContext=self._context(account_id),
                                    KeyId=self.alias)
            return resp["Plaintext"].decode("utf-8")
        except Exception:  # noqa: BLE001 - treated as "changed"
            return None

    def read_item(self, account_id: str) -> dict | None:
        return self.table("Accounts").get_item(
            Key={"account_id": account_id}, ConsistentRead=True
        ).get("Item")

    @staticmethod
    def _conflict(exc: Exception) -> bool:
        code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code", "")
        return code == "ConditionalCheckFailedException"

    def _update(self, account_id: str, seen: dict, sets: dict, removes=(),
                extra_condition: str = "", extra_values: dict | None = None,
                extra_names: dict | None = None) -> None:
        """UpdateItem conditioned on the updated_at that was read."""
        names = {"#u": "updated_at", **(extra_names or {})}
        values = {**(extra_values or {})}
        parts = []
        for n, (key, value) in enumerate(sets.items()):
            names[f"#a{n}"] = key
            values[f":v{n}"] = value
            parts.append(f"#a{n} = :v{n}")
        expr = "SET " + ", ".join(parts)
        if removes:
            expr += " REMOVE " + ", ".join(removes)
        if seen.get("updated_at") is not None:
            cond = "#u = :seen"
            values[":seen"] = seen["updated_at"]
        else:
            cond = "attribute_exists(account_id) AND attribute_not_exists(#u)"
        if extra_condition:
            cond = f"({cond}) AND {extra_condition}"
        self.table("Accounts").update_item(
            Key={"account_id": account_id}, UpdateExpression=expr,
            ConditionExpression=cond, ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )

    def registered_ids(self) -> set[str]:
        from boto3.dynamodb.conditions import Key
        ids: set[str] = set()
        for status in (ACTIVE, PAUSED):
            kwargs = {"IndexName": "ByStatus", "KeyConditionExpression": Key("status").eq(status),
                      "ProjectionExpression": "account_id"}
            while True:
                page = self.table("Accounts").query(**kwargs)
                ids.update(i["account_id"] for i in page.get("Items", []))
                if not page.get("LastEvaluatedKey"):
                    break
                kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return ids

    def _pool(self, fn, items):
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            return list(pool.map(fn, items))

    # -- add --------------------------------------------------------------

    def _validate(self, row: dict):
        external_id = row["external_id"]
        if not external_id:
            raise RegistryError(f"{row['account_id']}: no ExternalId (set QW_EXTERNAL_ID)")
        if not valid_external_id(external_id):
            raise RegistryError(
                f"{row['account_id']}: ExternalId must be 8 to 1224 characters of "
                "letters, digits and +=,.@:/-_"
            )
        try:
            return drm.validate_entry(row["account_id"], row["role_arn"], external_id,
                                      self.prefix, name=row["name"], am_mode=row["am_mode"])
        except drm.DirectRoleMappingError as exc:
            raise RegistryError(str(exc)) from None

    def add_one(self, row: dict) -> str:
        """Add or update one account; returns added | updated | unchanged."""
        from botocore.exceptions import ClientError
        entry = self._validate(row)
        account_id = entry.account_id
        for _ in range(UPDATE_ATTEMPTS + 1):
            item = self.read_item(account_id)
            now = _now()
            if not item or item.get("status") == REMOVED:
                new = {"account_id": account_id, "status": ACTIVE, "role_arn": entry.role_arn,
                       "external_id_ct": self.encrypt(account_id, entry.external_id),
                       "created_at": now, "updated_at": now}
                if entry.name:
                    new["name"] = entry.name
                if entry.am_mode:
                    new["am_mode"] = entry.am_mode
                if item and item.get("tags"):
                    new["tags"] = item["tags"]
                try:
                    self.table("Accounts").put_item(
                        Item=new,
                        ConditionExpression="attribute_not_exists(account_id) OR #s = :removed",
                        ExpressionAttributeNames={"#s": "status"},
                        ExpressionAttributeValues={":removed": REMOVED},
                    )
                    return "added"
                except ClientError as exc:
                    if not self._conflict(exc):
                        raise
                    continue
            sets: dict = {}
            if item.get("role_arn") != entry.role_arn:
                sets["role_arn"] = entry.role_arn
            for key in ("name", "am_mode"):
                value = getattr(entry, key)
                if value and item.get(key) != value:
                    sets[key] = value
            if self.decrypt(account_id, item.get("external_id_ct", "")) != entry.external_id:
                sets["external_id_ct"] = self.encrypt(account_id, entry.external_id)
            if not sets:
                return "unchanged"
            sets["updated_at"] = now
            try:
                self._update(account_id, item, sets)
                return "updated"
            except ClientError as exc:
                if not self._conflict(exc):
                    raise
        raise RegistryError(f"{account_id}: changed by someone else {UPDATE_ATTEMPTS} times; run again")

    def queue_collect_now(self, account_ids: list[str]) -> int:
        """One collect_now AmRequests item per account (shared batch_id)."""
        if not account_ids:
            return 0
        now = datetime.now(timezone.utc)
        batch_id = str(uuid.uuid4())
        ttl = int((now + timedelta(days=REQUEST_TTL_DAYS)).timestamp())
        with self.table("AmRequests").batch_writer() as batch:
            for account_id in account_ids:
                batch.put_item(Item={
                    "request_id": str(uuid.uuid4()), "target": f"{account_id}#*",
                    "action": "collect_now", "status": "pending",
                    "requested_by": self.requested_by, "requested_at": now.isoformat(),
                    "batch_id": batch_id, "expires_ttl": ttl,
                })
        return len(account_ids)

    def add_rows(self, rows: list[dict], collect: bool = True) -> int:
        counts = {"added": 0, "updated": 0, "unchanged": 0, "failed": 0}
        changed: list[str] = []
        lock = threading.Lock()

        def run(row):
            try:
                status = self.add_one(row)
            except RegistryError as exc:
                self.say(f"  {row['account_id'] or '?'}  failed: {exc}")
                status = "failed"
            except Exception as exc:  # noqa: BLE001
                self.say(f"  {row['account_id']}  failed: {_code(exc)}")
                status = "failed"
            else:
                self.say(f"  {row['account_id']}  {status}")
            with lock:
                counts[status] += 1
                if status in ("added", "updated"):
                    changed.append(row["account_id"])

        self._pool(run, rows)
        self.say(f"added {counts['added']}, updated {counts['updated']}, "
                 f"unchanged {counts['unchanged']}, failed {counts['failed']}")
        if collect and changed:
            try:
                n = self.queue_collect_now(sorted(changed))
                self.say(f"Collect Now queued for {n} account(s)")
            except Exception as exc:  # noqa: BLE001
                self.say(f"Collect Now not queued ({_code(exc)}); use the dashboard button")
        return 1 if counts["failed"] else 0

    # -- remove -----------------------------------------------------------

    def _purge(self, account_id: str) -> int:
        """Delete the account's ServiceQuotas partitions and Summaries items."""
        from boto3.dynamodb.conditions import Key
        regions = set()
        kwargs = {"KeyConditionExpression": Key("account_id").eq(account_id),
                  "ProjectionExpression": "#r", "ExpressionAttributeNames": {"#r": "region"}}
        while True:
            page = self.table("QuotaWardenRegionConfig").query(**kwargs)
            regions.update(i["region"] for i in page.get("Items", []) if i.get("region"))
            if not page.get("LastEvaluatedKey"):
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        deleted = 0
        targets = [("ServiceQuotas", "pk", "sk", f"{account_id}#{r}") for r in sorted(regions)]
        targets.append(("Summaries", "scope", "kind", f"acct#{account_id}"))
        for logical, pk, sk, value in targets:
            table = self.table(logical)
            kwargs = {"KeyConditionExpression": Key(pk).eq(value),
                      "ProjectionExpression": "#p, #k",
                      "ExpressionAttributeNames": {"#p": pk, "#k": sk}}
            with table.batch_writer() as batch:
                while True:
                    page = table.query(**kwargs)
                    for i in page.get("Items", []):
                        batch.delete_item(Key={pk: i[pk], sk: i[sk]})
                        deleted += 1
                    if not page.get("LastEvaluatedKey"):
                        break
                    kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return deleted

    def remove_one(self, account_id: str, purge: bool) -> str:
        from botocore.exceptions import ClientError
        try:
            self.table("Accounts").update_item(
                Key={"account_id": account_id},
                UpdateExpression=("SET #s = :removed, updated_at = :now "
                                  "REMOVE external_id_ct, external_id_prev_ct, rotation_started_at"),
                ConditionExpression="attribute_exists(account_id) AND #s <> :removed",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":removed": REMOVED, ":now": _now()},
            )
        except ClientError as exc:
            if self._conflict(exc):
                return "not registered"
            raise
        if purge:
            return f"removed, {self._purge(account_id)} stored item(s) deleted"
        return "removed"

    def remove(self, account_ids: list[str], purge: bool = False, yes: bool = False,
               confirm=input) -> int:
        registered = self.registered_ids()
        if registered and not (registered - set(account_ids)):
            raise RegistryError(
                "this would remove the last registered account; QuotaWarden would have "
                "nothing to collect. Use destroy.sh to remove the deployment."
            )
        if purge and not yes:
            answer = confirm(
                f"Delete the stored quota data and summaries of {len(account_ids)} "
                "account(s)? This can't be undone. Type yes: "
            )
            if answer.strip().lower() != "yes":
                raise RegistryError("not confirmed; nothing changed")
        counts = {"removed": 0, "not registered": 0, "failed": 0}
        lock = threading.Lock()

        def run(account_id):
            try:
                status = self.remove_one(account_id, purge)
            except Exception as exc:  # noqa: BLE001
                self.say(f"  {account_id}  failed: {_code(exc)}")
                key = "failed"
            else:
                self.say(f"  {account_id}  {status}")
                key = "removed" if status.startswith("removed") else status
            with lock:
                counts[key] += 1

        self._pool(run, account_ids)
        self.say(f"removed {counts['removed']}, not registered {counts['not registered']}, "
                 f"failed {counts['failed']}")
        return 1 if counts["failed"] else 0

    # -- rotation -----------------------------------------------------------

    def _targets(self, target: str) -> list[str]:
        if target == "--all":
            return sorted(self.registered_ids())
        if _ACCOUNT_ID.fullmatch(target):
            return [target]
        return read_ids(target)

    def rotate_one(self, account_id: str, new_external_id: str) -> str:
        from botocore.exceptions import ClientError
        for _ in range(UPDATE_ATTEMPTS + 1):
            item = self.read_item(account_id)
            if not item or item.get("status") not in (ACTIVE, PAUSED) or not item.get("external_id_ct"):
                return "not registered"
            if item.get("external_id_prev_ct"):
                return "rotation already started (finish it first)"
            if self.decrypt(account_id, item["external_id_ct"]) == new_external_id:
                return "unchanged"
            now = _now()
            try:
                self._update(account_id, item, {
                    "external_id_prev_ct": item["external_id_ct"],
                    "external_id_ct": self.encrypt(account_id, new_external_id),
                    "rotation_started_at": now, "updated_at": now,
                }, extra_condition="attribute_not_exists(external_id_prev_ct)")
                return "rotation started"
            except ClientError as exc:
                if not self._conflict(exc):
                    raise
        raise RegistryError(f"{account_id}: changed by someone else {UPDATE_ATTEMPTS} times; run again")

    def finish_one(self, account_id: str) -> str:
        from botocore.exceptions import ClientError
        try:
            self.table("Accounts").update_item(
                Key={"account_id": account_id},
                UpdateExpression="SET updated_at = :now REMOVE external_id_prev_ct, rotation_started_at",
                ConditionExpression="attribute_exists(external_id_prev_ct)",
                ExpressionAttributeValues={":now": _now()},
            )
        except ClientError as exc:
            if self._conflict(exc):
                return "no rotation in progress"
            raise
        return "rotation finished"

    def _run_each(self, account_ids, fn, ok_statuses) -> int:
        failed = [0]
        done = [0]
        lock = threading.Lock()

        def run(account_id):
            try:
                status = fn(account_id)
            except Exception as exc:  # noqa: BLE001
                status = f"failed: {exc if isinstance(exc, RegistryError) else _code(exc)}"
            self.say(f"  {account_id}  {status}")
            with lock:
                if status in ok_statuses:
                    done[0] += 1
                elif status.startswith("failed"):
                    failed[0] += 1

        self._pool(run, account_ids)
        self.say(f"done {done[0]}, failed {failed[0]}, total {len(account_ids)}")
        return 1 if failed[0] else 0

    def rotate(self, target: str) -> int:
        new_external_id = os.environ.get("QW_NEW_EXTERNAL_ID", "")
        if not valid_external_id(new_external_id):
            raise RegistryError(
                "QW_NEW_EXTERNAL_ID must be 8 to 1224 characters of letters, digits and +=,.@:/-_"
            )
        return self._run_each(self._targets(target),
                              lambda a: self.rotate_one(a, new_external_id),
                              ("rotation started", "unchanged"))

    def rotate_finish(self, target: str) -> int:
        return self._run_each(self._targets(target), self.finish_one,
                              ("rotation finished", "no rotation in progress"))


def _code(exc: Exception) -> str:
    """Error code or exception type only (never a message that could hold a value)."""
    code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code", "")
    return code or type(exc).__name__


def main(argv: list[str] | None = None, session=None, out=None, confirm=input) -> int:
    parser = argparse.ArgumentParser(prog="accounts_registry.py")
    parser.add_argument("--stack", required=True)
    parser.add_argument("--region", default=os.environ.get("AWS_REGION") or "us-east-1")
    parser.add_argument("--prefix", default="")
    parser.add_argument("--requested-by", default="")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("add", "bulk-add"):
        sub.add_parser(name).add_argument("rows_file")
    p = sub.add_parser("remove")
    p.add_argument("account_id")
    p.add_argument("--purge", action="store_true")
    p.add_argument("--yes", action="store_true")
    p = sub.add_parser("bulk-remove")
    p.add_argument("ids_file")
    p.add_argument("--purge", action="store_true")
    p.add_argument("--yes", action="store_true")
    for name in ("rotate", "rotate-finish"):
        p = sub.add_parser(name)
        p.add_argument("target", nargs="?", default="")
        p.add_argument("--all", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    out = out or sys.stdout
    try:
        reg = Registry(args.stack, args.region, args.prefix, args.requested_by,
                       session=session, out=out)
        if args.command in ("add", "bulk-add"):
            return reg.add_rows(read_rows(args.rows_file))
        if args.command == "remove":
            if not _ACCOUNT_ID.fullmatch(args.account_id):
                raise RegistryError("account ID must be 12 digits")
            return reg.remove([args.account_id], args.purge, args.yes, confirm)
        if args.command == "bulk-remove":
            return reg.remove(read_ids(args.ids_file), args.purge, args.yes, confirm)
        target = "--all" if args.all else args.target
        if not target:
            raise RegistryError("give an account ID, --all or an accounts file")
        return reg.rotate(target) if args.command == "rotate" else reg.rotate_finish(target)
    except RegistryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
