"""deploy/scripts/lib/accounts_registry.py against moto (KMS + DynamoDB +
Secrets Manager), and the onboarding shell scripts' argv (stubbed aws/python3)."""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from app.models.tables import TABLE_DEFINITIONS

REPO = Path(__file__).resolve().parents[3]
SCRIPTS = REPO / "deploy" / "scripts"
STACK = "qg-test"
A1, A2, A3 = "111111111111", "222222222222", "333333333333"
EXT = "ext-secret-ABCDEF123"
NEW_EXT = "ext-rotated-XYZ98765"
PATH = "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"

_spec = importlib.util.spec_from_file_location("qw_accounts_registry", SCRIPTS / "lib" / "accounts_registry.py")
ar = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ar
_spec.loader.exec_module(ar)


def _arn(acct: str) -> str:
    return f"arn:aws:iam::{acct}:role/QuotaWarden-Direct-Collector"


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.delenv("QW_EXTERNAL_ID", raising=False)
    monkeypatch.delenv("QW_NEW_EXTERNAL_ID", raising=False)
    monkeypatch.delenv("QW_KEEP_PARAMS", raising=False)
    with mock_aws():
        kms = boto3.client("kms", region_name="us-east-1")
        key_id = kms.create_key()["KeyMetadata"]["KeyId"]
        kms.create_alias(AliasName=f"alias/{STACK}-externalid", TargetKeyId=key_id)
        ddb = boto3.client("dynamodb", region_name="us-east-1")
        for logical in ("Accounts", "AmRequests", "ServiceQuotas", "Summaries", "QuotaWardenRegionConfig"):
            d = TABLE_DEFINITIONS[logical]
            kwargs = {"TableName": f"{STACK}-{logical}", "KeySchema": d["KeySchema"],
                      "AttributeDefinitions": d["AttributeDefinitions"], "BillingMode": "PAY_PER_REQUEST"}
            if d.get("GlobalSecondaryIndexes"):
                kwargs["GlobalSecondaryIndexes"] = d["GlobalSecondaryIndexes"]
            ddb.create_table(**kwargs)
        yield {"kms": kms, "ddb": boto3.resource("dynamodb", region_name="us-east-1"),
               "sm": boto3.client("secretsmanager", region_name="us-east-1")}


def _run(*argv, confirm=lambda prompt: "no"):
    out = io.StringIO()
    rc = ar.main(["--stack", STACK, "--region", "us-east-1", "--requested-by", "test.sh", *argv],
                 session=boto3.session.Session(region_name="us-east-1"), out=out, confirm=confirm)
    return rc, out.getvalue()


def _rows(tmp_path, *rows, name="rows.json"):
    path = tmp_path / name
    path.write_text(json.dumps([
        {"account_id": a, "role_arn": _arn(a), "external_id": EXT, "name": "", "am_mode": "", **extra}
        for a, extra in rows
    ]))
    return path


def _item(aws, acct):
    return aws["ddb"].Table(f"{STACK}-Accounts").get_item(Key={"account_id": acct}).get("Item")


def _plain(aws, acct, ct):
    return aws["kms"].decrypt(
        CiphertextBlob=base64.b64decode(ct),
        EncryptionContext={"qw_stack": STACK, "account_id": acct},
    )["Plaintext"].decode()


def _requests(aws):
    return aws["ddb"].Table(f"{STACK}-AmRequests").scan()["Items"]


# --- add / update ---------------------------------------------------------------------

def test_add_writes_one_encrypted_item_and_queues_collect_now(aws, tmp_path, capsys):
    rc, out = _run("add", str(_rows(tmp_path, (A1, {"name": "Example", "am_mode": "notify_only"}))))
    assert rc == 0
    assert f"  {A1}  added" in out and "added 1, updated 0, unchanged 0, failed 0" in out
    item = _item(aws, A1)
    assert item["status"] == "active" and item["role_arn"] == _arn(A1)
    assert item["name"] == "Example" and item["am_mode"] == "notify_only"
    assert EXT not in json.dumps(item, default=str)
    assert _plain(aws, A1, item["external_id_ct"]) == EXT
    (req,) = _requests(aws)
    assert req["target"] == f"{A1}#*" and req["action"] == "collect_now"
    assert req["status"] == "pending" and req["requested_by"] == "test.sh"
    assert req["batch_id"] and req["expires_ttl"] > 0
    captured = capsys.readouterr()
    assert EXT not in out + captured.out + captured.err


def test_update_uses_updated_at_and_keeps_unset_fields(aws, tmp_path):
    _run("add", str(_rows(tmp_path, (A1, {"name": "Example", "am_mode": "notify_only"}))))
    first = _item(aws, A1)
    rc, out = _run("add", str(_rows(tmp_path, (A1, {"name": "Renamed"}))))
    assert rc == 0 and f"  {A1}  updated" in out
    second = _item(aws, A1)
    assert second["name"] == "Renamed" and second["am_mode"] == "notify_only"
    assert second["created_at"] == first["created_at"]
    assert second["updated_at"] != first["updated_at"]
    assert second["external_id_ct"] == first["external_id_ct"]  # same ExternalId: not re-encrypted
    rc, out = _run("add", str(_rows(tmp_path, (A1, {}))))
    assert "unchanged 1" in out
    assert len(_requests(aws)) == 2  # added + updated; unchanged queues nothing


def test_concurrent_update_is_retried_without_losing_fields(aws, tmp_path, monkeypatch):
    _run("add", str(_rows(tmp_path, (A1, {}))))
    real_read = ar.Registry.read_item
    calls = {"n": 0}

    def racing_read(self, account_id):
        item = real_read(self, account_id)
        calls["n"] += 1
        if calls["n"] == 1:
            # Another operator changes am_mode between our read and our write.
            aws["ddb"].Table(f"{STACK}-Accounts").update_item(
                Key={"account_id": account_id},
                UpdateExpression="SET am_mode = :m, updated_at = :u",
                ExpressionAttributeValues={":m": "observe", ":u": "2099-01-01T00:00:00+00:00"},
            )
        return item

    monkeypatch.setattr(ar.Registry, "read_item", racing_read)
    rc, out = _run("add", str(_rows(tmp_path, (A1, {"name": "Mine"}))))
    assert rc == 0 and f"  {A1}  updated" in out
    assert calls["n"] == 2  # conflict -> one re-read
    item = _item(aws, A1)
    assert item["name"] == "Mine" and item["am_mode"] == "observe"


def test_conflict_every_time_fails_after_three_retries(aws, tmp_path, monkeypatch):
    _run("add", str(_rows(tmp_path, (A1, {}))))
    real_read = ar.Registry.read_item

    def always_racing(self, account_id):
        item = real_read(self, account_id)
        aws["ddb"].Table(f"{STACK}-Accounts").update_item(
            Key={"account_id": account_id}, UpdateExpression="SET updated_at = :u",
            ExpressionAttributeValues={":u": os.urandom(4).hex()})
        return item

    monkeypatch.setattr(ar.Registry, "read_item", always_racing)
    rc, out = _run("add", str(_rows(tmp_path, (A1, {"name": "Mine"}))))
    assert rc == 1 and "failed 1" in out and "run again" in out


def test_removed_account_can_be_added_again(aws, tmp_path):
    _run("add", str(_rows(tmp_path, (A1, {}), (A2, {}))))
    _run("remove", A1)
    rc, out = _run("add", str(_rows(tmp_path, (A1, {}))))
    assert rc == 0 and f"  {A1}  added" in out
    assert _item(aws, A1)["status"] == "active"


def test_invalid_row_fails_without_writing(aws, tmp_path):
    path = tmp_path / "rows.json"
    path.write_text(json.dumps([{"account_id": A1, "role_arn": _arn(A2), "external_id": EXT}]))
    rc, out = _run("add", str(path))
    assert rc == 1 and "failed 1" in out
    assert _item(aws, A1) is None


def test_bulk_add_1000_rows(aws, tmp_path):
    ids = [str(100000000000 + i) for i in range(1000)]
    rc, out = _run("bulk-add", str(_rows(tmp_path, *[(a, {}) for a in ids])))
    assert rc == 0 and "added 1000, updated 0, unchanged 0, failed 0" in out
    table = aws["ddb"].Table(f"{STACK}-Accounts")
    items, kwargs = [], {}
    while True:
        page = table.scan(**kwargs)
        items += page["Items"]
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    assert len(items) == 1000 and all(i["status"] == "active" for i in items)
    assert "Collect Now queued for 1000 account(s)" in out
    assert EXT not in out


# --- remove ----------------------------------------------------------------------------

def test_remove_marks_removed_and_drops_ciphertexts(aws, tmp_path):
    _run("add", str(_rows(tmp_path, (A1, {}), (A2, {}))))
    rc, out = _run("remove", A1)
    assert rc == 0 and f"  {A1}  removed" in out
    item = _item(aws, A1)
    assert item["status"] == "removed"
    assert not {"external_id_ct", "external_id_prev_ct", "rotation_started_at"} & set(item)
    rc, out = _run("remove", A3)
    assert rc == 0 and "not registered 1" in out


def test_last_registered_account_cannot_be_removed(aws, tmp_path, capsys):
    _run("add", str(_rows(tmp_path, (A1, {}))))
    rc, _ = _run("remove", A1)
    assert rc == 1 and "last registered account" in capsys.readouterr().err
    assert _item(aws, A1)["status"] == "active"


def test_bulk_remove(aws, tmp_path, capsys):
    _run("add", str(_rows(tmp_path, (A1, {}), (A2, {}), (A3, {}))))
    ids = tmp_path / "ids.txt"
    ids.write_text(f"# leaving\n{A1}\n{A2}\n")
    rc, out = _run("bulk-remove", str(ids))
    assert rc == 0 and "removed 2, not registered 0, failed 0" in out
    assert [_item(aws, a)["status"] for a in (A1, A2, A3)] == ["removed", "removed", "active"]
    ids.write_text(f"account_id\n{A3}\n")
    rc, _ = _run("bulk-remove", str(ids))
    assert rc == 1 and "last registered account" in capsys.readouterr().err


def _seed_data(aws):
    rc = aws["ddb"].Table(f"{STACK}-QuotaWardenRegionConfig")
    sq = aws["ddb"].Table(f"{STACK}-ServiceQuotas")
    sm = aws["ddb"].Table(f"{STACK}-Summaries")
    for acct in (A1, A2):
        for region in ("us-east-1", "eu-west-1"):
            rc.put_item(Item={"account_id": acct, "region": region})
            for n in range(3):
                sq.put_item(Item={"pk": f"{acct}#{region}", "sk": f"ec2#L-{n}"})
            sm.put_item(Item={"scope": f"acct#{acct}", "kind": f"region#{region}"})
        sm.put_item(Item={"scope": f"acct#{acct}", "kind": "account"})
    return sq, sm


def test_purge_deletes_only_that_accounts_rows(aws, tmp_path):
    _run("add", str(_rows(tmp_path, (A1, {}), (A2, {}))))
    sq, sm = _seed_data(aws)
    rc, out = _run("remove", A1, "--purge", "--yes")
    assert rc == 0 and "removed, 9 stored item(s) deleted" in out
    remaining = {i["pk"] for i in sq.scan()["Items"]}
    assert remaining == {f"{A2}#us-east-1", f"{A2}#eu-west-1"}
    assert {i["scope"] for i in sm.scan()["Items"]} == {f"acct#{A2}"}


def test_purge_needs_confirmation(aws, tmp_path, capsys):
    _run("add", str(_rows(tmp_path, (A1, {}), (A2, {}))))
    sq, _ = _seed_data(aws)
    rc, _ = _run("remove", A1, "--purge", confirm=lambda prompt: "no")
    assert rc == 1 and "not confirmed" in capsys.readouterr().err
    assert _item(aws, A1)["status"] == "active" and len(sq.scan()["Items"]) == 12
    rc, out = _run("remove", A1, "--purge", confirm=lambda prompt: "yes")
    assert rc == 0 and len(sq.scan()["Items"]) == 6


# --- rotation ---------------------------------------------------------------------------

def test_rotate_and_finish(aws, tmp_path, monkeypatch, capsys):
    from app import direct_accounts
    from app.config import Config
    from app.models.db_client import DynamoDBClient
    _run("add", str(_rows(tmp_path, (A1, {}), (A2, {}))))
    monkeypatch.setenv("QW_NEW_EXTERNAL_ID", NEW_EXT)
    rc, out = _run("rotate", A1)
    assert rc == 0 and f"  {A1}  rotation started" in out
    item = _item(aws, A1)
    assert _plain(aws, A1, item["external_id_ct"]) == NEW_EXT
    assert _plain(aws, A1, item["external_id_prev_ct"]) == EXT
    assert item["rotation_started_at"]
    # The runtime reads both ExternalIds.
    monkeypatch.setattr(Config, "TABLE_PREFIX", f"{STACK}-")
    monkeypatch.setattr(Config, "TABLE_ACCOUNTS", "")
    monkeypatch.setattr(Config, "STACK_NAME", STACK)
    monkeypatch.setattr(Config, "EXTERNAL_ID_KEY_ALIAS", f"alias/{STACK}-externalid")
    entry = direct_accounts.get_entry(DynamoDBClient(region="us-east-1"), A1, aws["kms"])
    assert (entry.external_id, entry.external_id_prev) == (NEW_EXT, EXT)
    rc, out = _run("rotate", A1)
    assert "rotation already started" in out
    rc, out = _run("rotate-finish", "--all")
    assert rc == 0 and f"  {A1}  rotation finished" in out and f"  {A2}  no rotation in progress" in out
    item = _item(aws, A1)
    assert "external_id_prev_ct" not in item and "rotation_started_at" not in item
    assert _plain(aws, A1, item["external_id_ct"]) == NEW_EXT
    captured = capsys.readouterr()
    assert EXT not in out + captured.out + captured.err
    assert NEW_EXT not in out + captured.out + captured.err


def test_rotate_needs_a_valid_new_external_id(aws, tmp_path, monkeypatch, capsys):
    _run("add", str(_rows(tmp_path, (A1, {}))))
    monkeypatch.setenv("QW_NEW_EXTERNAL_ID", "short")
    rc, _ = _run("rotate", A1)
    assert rc == 1 and "QW_NEW_EXTERNAL_ID" in capsys.readouterr().err
    assert "external_id_prev_ct" not in _item(aws, A1)


def test_rotate_from_accounts_file(aws, tmp_path, monkeypatch):
    _run("add", str(_rows(tmp_path, (A1, {}), (A2, {}))))
    monkeypatch.setenv("QW_NEW_EXTERNAL_ID", NEW_EXT)
    ids = tmp_path / "ids.csv"
    ids.write_text(f"account_id,name\n{A2},x\n")
    rc, out = _run("rotate", str(ids))
    assert rc == 0 and "done 1, failed 0, total 1" in out
    assert "external_id_prev_ct" in _item(aws, A2) and "external_id_prev_ct" not in _item(aws, A1)


def test_registry_module_starts_no_subprocess():
    src = (SCRIPTS / "lib" / "accounts_registry.py").read_text()
    assert "subprocess" not in src and "os.system" not in src


# --- shell scripts: ExternalIds never on argv ---------------------------------------------

def _stub_bin(tmp_path: Path) -> tuple[Path, Path]:
    """aws and python3 stubs that record their argv. python3 runs the real
    interpreter except for accounts_registry.py, which is only recorded."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "argv.log"
    (bin_dir / "aws").write_text(f'#!/bin/bash\necho "aws $*" >> "{log}"\nexit 0\n')
    (bin_dir / "python3").write_text(
        f'#!/bin/bash\necho "python3 $*" >> "{log}"\n'
        f'case "$*" in *accounts_registry.py*) exit 0 ;; esac\n'
        f'exec "{sys.executable}" "$@"\n'
    )
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    return bin_dir, log


@pytest.mark.parametrize("script,args,env", [
    ("add-direct-account.sh", [A1, _arn(A1)], {"QW_EXTERNAL_ID": EXT}),
    ("add-direct-accounts-bulk.sh", ["ROWS"], {"QW_EXTERNAL_ID": EXT}),
    ("rotate-direct-external-id.sh", [A1], {"QW_NEW_EXTERNAL_ID": NEW_EXT}),
    ("remove-direct-account.sh", [A1, "--purge", "--yes"], {}),
    ("remove-direct-accounts-bulk.sh", ["IDS"], {}),
])
def test_scripts_keep_external_ids_off_argv(tmp_path, script, args, env):
    bin_dir, log = _stub_bin(tmp_path)
    params = tmp_path / "params.json"
    params.write_text(json.dumps({"StackName": STACK}))
    rows = tmp_path / "a.csv"
    rows.write_text(f"account_id\n{A1}\n{A2}\n")
    ids = tmp_path / "ids.txt"
    ids.write_text(f"{A1}\n")
    args = [str(rows) if a == "ROWS" else str(ids) if a == "IDS" else a for a in args]
    r = subprocess.run(["bash", str(SCRIPTS / script), str(params), *args], capture_output=True, text=True,
                       env={"PATH": f"{bin_dir}:{PATH}", "HOME": str(tmp_path), **env})
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text()
    assert "accounts_registry.py --stack qg-test" in calls
    assert "aws --region us-east-1 dynamodb describe-table --table-name qg-test-Accounts" in calls
    assert EXT not in calls and NEW_EXT not in calls
    assert EXT not in r.stdout + r.stderr and NEW_EXT not in r.stdout + r.stderr
    assert json.loads(params.read_text()) == {"StackName": STACK}
