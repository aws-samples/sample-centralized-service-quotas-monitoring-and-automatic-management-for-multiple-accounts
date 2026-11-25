#!/usr/bin/env python3
"""Validate and merge direct accounts into a QuotaWarden parameters file.

Usage:
    merge-direct-accounts.py check <parameters-file.json> <rows-file>
    merge-direct-accounts.py apply <parameters-file.json> <rows-file>

The rows file is either CSV with a header row (columns account_id, role_arn,
external_id, name, am_mode in any order; only account_id is required; '#'
comment lines and blank lines are skipped) or JSON (a list of objects with
those keys, or the account map format {"<account_id>": {...}}).

Environment:
    QW_EXTERNAL_ID  ExternalId for rows that leave external_id empty.
    QW_ROLE_NAME    Role name for rows that leave role_arn empty
                    (default QuotaWarden-Direct-Collector).

The parameters file supplies DirectRoleNamePrefix only; it is never written.
``check`` validates every row and prints a summary. ``normalize`` also writes
the validated rows (with their ExternalIds) as a JSON list to out-file,
created with mode 0600, for lib/accounts_registry.py. Nothing is written
when any row is invalid. ExternalIds are never printed.

Exit codes: 0 ok, 1 invalid input (every error is listed), 2 usage,
3 some rows need QW_EXTERNAL_ID and it is not set.
"""
from __future__ import annotations

import csv
import importlib.util
import io
import json
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "qw_direct_role_mapping", REPO / "dashboard" / "app" / "direct_role_mapping.py"
)
drm = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = drm  # dataclasses look the module up by name
_spec.loader.exec_module(drm)

COLUMNS = ("account_id", "role_arn", "external_id", "name", "am_mode")
DEFAULT_ROLE_NAME = "QuotaWarden-Direct-Collector"
_ACCOUNT_ID = re.compile(r"^[0-9]{12}$")
_EXTERNAL_ID = re.compile(r"^[\w+=,.@:/-]+$")
_PARTITION = re.compile(r"^arn:(aws[a-z-]*):")


class InputError(Exception):
    pass


def _read_rows(path: str) -> list[dict]:
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise InputError(f"cannot read {path}: {exc.strerror}") from exc
    if text.lstrip()[:1] in ("[", "{"):
        return _json_rows(text, path)
    return _csv_rows(text, path)


def _json_rows(text: str, path: str) -> list[dict]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InputError(f"{path} is not valid JSON (line {exc.lineno})") from exc
    if isinstance(data, dict):
        rows = []
        for account_id, entry in data.items():
            if not isinstance(entry, dict):
                raise InputError(f"{path}: entry for {account_id} must be an object")
            rows.append({**entry, "account_id": account_id})
    elif isinstance(data, list):
        rows = data
    else:
        raise InputError(f"{path} must hold a JSON list or object")
    out = []
    for n, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise InputError(f"{path}: item {n} must be an object")
        unknown = sorted(set(row) - set(COLUMNS))
        if unknown:
            raise InputError(f"{path}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(COLUMNS)}")
        out.append({"_where": f"item {n}", **row})
    return out


def _csv_rows(text: str, path: str) -> list[dict]:
    lines = [
        (n, line) for n, line in enumerate(text.splitlines(), 1)
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not lines:
        return []
    reader = csv.reader(io.StringIO("\n".join(line for _, line in lines)))
    header = [h.strip().lower() for h in next(reader)]
    unknown = sorted(set(header) - set(COLUMNS))
    if unknown:
        raise InputError(f"{path}: unknown column(s) {', '.join(unknown)}; allowed: {', '.join(COLUMNS)}")
    if "account_id" not in header:
        raise InputError(f"{path}: the header must include account_id")
    if len(set(header)) != len(header):
        raise InputError(f"{path}: duplicate column in the header")
    out = []
    for (n, _), values in zip(lines[1:], reader):
        if len(values) > len(header):
            raise InputError(f"{path} line {n}: more values than columns")
        row = dict(zip(header, (v.strip() for v in values)))
        out.append({"_where": f"line {n}", **row})
    return out


def _text(row: dict, key: str, errors: list, where: str) -> str:
    value = row.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        errors.append(f"{where}: {key} must be a string")
        return ""
    return value.strip()


def main(argv: list[str]) -> int:
    if not ((len(argv) == 4 and argv[1:2] == ["check"])
            or (len(argv) == 5 and argv[1:2] == ["normalize"])):
        print("usage: merge-direct-accounts.py check <parameters-file.json> <rows-file>\n"
              "       merge-direct-accounts.py normalize <parameters-file.json> <rows-file> <out-file>",
              file=sys.stderr)
        return 2
    mode, params_path, rows_path = argv[1:4]
    out_path = argv[4] if mode == "normalize" else ""
    try:
        with open(params_path, encoding="utf-8") as f:
            params = json.load(f)
        if not isinstance(params, dict):
            raise InputError(f"{params_path} must hold a JSON object")
        rows = _read_rows(rows_path)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: cannot read {params_path}: {exc}", file=sys.stderr)
        return 1
    except InputError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if not rows:
        print(f"ERROR: no accounts in {rows_path}", file=sys.stderr)
        return 1

    prefixes = tuple(
        p.strip() for p in str(params.get("DirectRoleNamePrefix") or "").split(",") if p.strip()
    ) or (drm.DEFAULT_DIRECT_ROLE_NAME_PREFIX,)
    env_external_id = os.environ.get("QW_EXTERNAL_ID", "")
    role_name_default = os.environ.get("QW_ROLE_NAME", "") or DEFAULT_ROLE_NAME

    errors: list[str] = []
    needs_external_id = False
    partition = ""
    for row in rows:
        arn = row.get("role_arn")
        m = _PARTITION.match(arn) if isinstance(arn, str) else None
        if m:
            partition = m.group(1)
            break
    partition = partition or "aws"

    clean: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        where = row["_where"]
        account_id = _text(row, "account_id", errors, where)
        if not _ACCOUNT_ID.fullmatch(account_id):
            errors.append(f"{where}: account_id {account_id!r} must be 12 digits")
            continue
        where = f"{where} ({account_id})"
        if account_id in seen:
            errors.append(f"{where}: duplicate account_id")
            continue
        seen.add(account_id)

        role_arn = _text(row, "role_arn", errors, where) or (
            f"arn:{partition}:iam::{account_id}:role/{role_name_default}"
        )
        arn_match = re.fullmatch(rf"arn:aws[a-z-]*:iam::{account_id}:role/(.+)", role_arn)
        if not arn_match:
            errors.append(f"{where}: role_arn must be an IAM role in account {account_id}")
        elif not arn_match.group(1).rsplit("/", 1)[-1].startswith(prefixes):
            errors.append(f"{where}: role name must start with one of {', '.join(prefixes)}")

        external_id = _text(row, "external_id", errors, where)
        if not external_id:
            if env_external_id:
                external_id = env_external_id
            else:
                needs_external_id = True
        if external_id and not (8 <= len(external_id) <= 1224 and _EXTERNAL_ID.fullmatch(external_id)):
            errors.append(
                f"{where}: ExternalId must be 8 to 1224 characters of letters, digits and +=,.@:/-_"
            )

        name = _text(row, "name", errors, where)
        if len(name) > 100 or any(c in "<>" or ord(c) < 32 or ord(c) == 127 for c in name):
            errors.append(f"{where}: name must be at most 100 characters without < > or control characters")

        am_mode_raw = _text(row, "am_mode", errors, where)
        am_mode = drm.normalize_am_mode(am_mode_raw) if am_mode_raw else ""
        if am_mode_raw and not am_mode:
            errors.append(
                f"{where}: unknown am_mode {am_mode_raw!r}; use one of {', '.join(drm.ACCEPTED_AM_MODES)}"
            )
        clean.append({"account_id": account_id, "role_arn": role_arn, "external_id": external_id,
                      "name": name, "am_mode": am_mode})

    if needs_external_id:
        errors.append("rows without external_id need QW_EXTERNAL_ID")
    if errors:
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        return 3 if needs_external_id and len(errors) == 1 else 1

    print(f"valid {len(clean)} account(s)")
    for row in clean:
        print(f"  {row['account_id']}  {row['name'] or '-'}  {row['am_mode'] or '-'}")
    if mode == "normalize":
        old_umask = os.umask(0o077)
        try:
            fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(clean, f)
        finally:
            os.umask(old_umask)
        os.chmod(out_path, 0o600)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
