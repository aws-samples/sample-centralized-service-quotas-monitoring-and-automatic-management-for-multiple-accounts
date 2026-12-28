"""destroy.sh --purge: explicit confirmation, only this installation's retained resources."""
from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path

from tests.unit.test_web_tier_isolation import REPO

DESTROY = REPO / "deploy" / "scripts" / "destroy.sh"
SYS_PATH = "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"

# A stub `aws`: logs argv, answers from canned state in $QW_STUB (JSON).
STUB = r'''#!/usr/bin/env python3
import json, os, sys
state_file = os.environ["QW_STUB"]
state = json.load(open(state_file))
args = sys.argv[1:]
with open(os.environ["QW_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\n")
def opt(name):
    return args[args.index(name) + 1] if name in args else None
svc, op = args[0], args[1]
if svc == "cloudformation" and op == "describe-stacks":
    name = opt("--stack-name")
    if name in state["stacks"] and name not in state["deleted"]:
        print("CREATE_COMPLETE"); sys.exit(0)
    sys.exit(255)
if svc == "cloudformation" and op == "delete-stack":
    state["deleted"].append(opt("--stack-name"))
    json.dump(state, open(state_file, "w")); sys.exit(0)
if svc == "cloudformation" and op == "describe-stack-resources":
    found = state["resources"].get(opt("--stack-name"), {})
    query = opt("--query")
    for rtype, ids in found.items():
        if f"=='{rtype}'" in query:
            print("\t".join(ids))
    sys.exit(0)
if svc == "dynamodb" and op == "list-tables":
    print("\t".join(state["tables"])); sys.exit(0)
if svc == "dynamodb" and op == "delete-table":
    # state["delete_table"][name] is a list of outcomes, one per call: "ok", "gone" or an error text.
    outcomes = state.get("delete_table", {}).get(opt("--table-name"))
    if outcomes:
        n = state.setdefault("delete_calls", {}).get(opt("--table-name"), 0)
        state["delete_calls"][opt("--table-name")] = n + 1
        json.dump(state, open(state_file, "w"))
        outcome = outcomes[min(n, len(outcomes) - 1)]
        if outcome == "gone":
            sys.stderr.write("An error occurred (ResourceNotFoundException) when calling the DeleteTable "
                             "operation: Requested resource not found: Table: " + opt("--table-name") + " not found\n")
            sys.exit(254)
        if outcome != "ok":
            sys.stderr.write(outcome + "\n")
            sys.exit(254)
    sys.exit(0)
if svc == "dynamodb" and op == "describe-table":
    print("True"); sys.exit(0)
if svc == "sts":
    print("123456789012"); sys.exit(0)
if svc == "ecr" and op == "describe-repositories":
    sys.exit(255)
if svc == "s3api" and op == "head-bucket":
    sys.exit(0 if opt("--bucket") in state.get("buckets", []) else 255)
if svc == "s3api" and op == "list-object-versions":
    n = state.setdefault("listed", 0)
    state["listed"] = n + 1
    json.dump(state, open(state_file, "w"))
    if n == 0:
        print(json.dumps({"Versions": [{"Key": "a", "VersionId": "1"}],
                          "DeleteMarkers": [{"Key": "b", "VersionId": "2"}]}))
    else:
        print("{}")
    sys.exit(0)
if svc == "sqs" and op == "get-queue-url":
    q = opt("--queue-name")
    if q in state.get("queues", []):
        print("https://sqs.us-east-1.amazonaws.com/123456789012/" + q); sys.exit(0)
    sys.exit(255)
if svc == "kms" and op == "schedule-key-deletion":
    print("2030-01-01T00:00:00Z"); sys.exit(0)
sys.exit(0)
'''


def _run(tmp_path: Path, answers: str, state: dict, purge: bool, purge_last: bool = False):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    aws = bindir / "aws"
    aws.write_text(STUB)
    aws.chmod(aws.stat().st_mode | stat.S_IXUSR)
    (bindir / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (bindir / "sleep").chmod(0o755)
    params = tmp_path / "p.json"
    params.write_text(json.dumps({"StackName": "qg"}))
    stub_state = tmp_path / "state.json"
    stub_state.write_text(json.dumps({"deleted": [], **state}))
    log = tmp_path / "log.jsonl"
    log.write_text("")
    args = [str(DESTROY)] + (["--purge"] if purge and not purge_last else []) + [str(params), "test"]
    if purge and purge_last:
        args.append("--purge")
    r = subprocess.run(["bash", *args], input=answers, capture_output=True, text=True, timeout=60,
                       env={"PATH": f"{bindir}:{SYS_PATH}", "QW_STUB": str(stub_state), "QW_LOG": str(log),
                                 "TMPDIR": str(tmp_path)})
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    return r, calls


def _deleted(calls, op, key):
    return [c[c.index(key) + 1] for c in calls if len(c) > 1 and c[1] == op]


STACKS_STATE = {
    "stacks": ["qg-service", "qg-database", "qg-artifacts", "qg-lambda-collector", "qg-secrets"],
    "resources": {
        "qg-database": {"AWS::DynamoDB::Table": ["qg-Accounts", "qg-ServiceQuotas"]},
        "qg-artifacts": {"AWS::S3::Bucket": ["qg-artifacts-123456789012", "qg-access-logs-123456789012"]},
        "qg-lambda-collector": {
            "AWS::SQS::Queue": ["https://sqs.us-east-1.amazonaws.com/123456789012/qg-QuotaCollection",
                                "https://sqs.us-east-1.amazonaws.com/123456789012/qg-QuotaCollectionDLQ"],
            "AWS::Logs::LogGroup": ["/aws/lambda/qg-QuotaCollector"]},
        "qg-secrets": {"AWS::KMS::Key": ["1234abcd-12ab-34cd-56ef-1234567890ab"]},
    },
    "tables": ["qg-Accounts", "qg-ServiceQuotas", "qg-pub-ServiceQuotas", "qgx-Accounts"],
}


def _nothing_purged(calls):
    for op in ("delete-table", "delete-bucket", "delete-queue", "delete-objects", "schedule-key-deletion",
               "delete-log-group", "update-table"):
        assert not [c for c in calls if len(c) > 1 and c[1] == op], op


def test_without_purge_nothing_retained_is_deleted(tmp_path):
    r, calls = _run(tmp_path, "destroy\n", STACKS_STATE, purge=False)
    assert r.returncode == 0, r.stdout + r.stderr
    _nothing_purged(calls)
    assert "Re-run with" in r.stdout and "--purge" in r.stdout
    assert "qg-database" in _deleted(calls, "delete-stack", "--stack-name")


def test_wrong_purge_answer_deletes_nothing_retained(tmp_path):
    for answer in ("purge\n", "purge qg-pub\n", "PURGE QW\n", ""):
        r, calls = _run(tmp_path, "destroy\n" + answer, STACKS_STATE, purge=True)
        assert r.returncode == 0, r.stdout + r.stderr
        _nothing_purged(calls)
        assert "Purge skipped" in r.stdout
        # The stacks are still deleted.
        assert "qg-service" in _deleted(calls, "delete-stack", "--stack-name")


def test_no_destroy_answer_deletes_nothing(tmp_path):
    r, calls = _run(tmp_path, "no\npurge qg\n", STACKS_STATE, purge=True)
    assert r.returncode == 1
    assert not _deleted(calls, "delete-stack", "--stack-name")
    _nothing_purged(calls)


def test_purge_deletes_exactly_the_stack_listed_resources(tmp_path):
    r, calls = _run(tmp_path, "destroy\npurge qg\n", STACKS_STATE, purge=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _deleted(calls, "delete-table", "--table-name") == ["qg-Accounts", "qg-ServiceQuotas"]
    assert _deleted(calls, "update-table", "--table-name") == ["qg-Accounts", "qg-ServiceQuotas"]
    assert _deleted(calls, "delete-bucket", "--bucket") == ["qg-artifacts-123456789012",
                                                            "qg-access-logs-123456789012"]
    assert [q.rsplit("/", 1)[1] for q in _deleted(calls, "delete-queue", "--queue-url")] == [
        "qg-QuotaCollection", "qg-QuotaCollectionDLQ"]
    assert _deleted(calls, "delete-log-group", "--log-group-name") == ["/aws/lambda/qg-QuotaCollector"]
    kms = [c for c in calls if len(c) > 1 and c[1] == "schedule-key-deletion"]
    assert len(kms) == 1 and kms[0][kms[0].index("--pending-window-in-days") + 1] == "30"
    # Object versions go through a file:// batch, never argv.
    batches = [c for c in calls if len(c) > 1 and c[1] == "delete-objects"]
    assert batches and all(c[c.index("--delete") + 1].startswith("file://") for c in batches)
    # Resources are collected before the first stack is deleted, purged after the last.
    first_delete = next(i for i, c in enumerate(calls) if c[1] == "delete-stack")
    last_delete = max(i for i, c in enumerate(calls) if c[1] == "delete-stack")
    first_list = next(i for i, c in enumerate(calls) if c[1] == "describe-stack-resources")
    first_purge = next(i for i, c in enumerate(calls) if c[1] == "delete-table")
    assert first_list < first_delete and first_purge > last_delete
    assert "qg-pub-ServiceQuotas" not in json.dumps(calls)
    assert "Purged:" in r.stdout


def test_fallback_names_never_match_another_prefix(tmp_path):
    state = {"stacks": [], "resources": {},
             "tables": ["qg-Accounts", "qg-pub-ServiceQuotas", "qg-pub-Accounts", "qgx-Accounts", "qg-lower"],
             "buckets": ["qg-artifacts-123456789012"], "queues": ["qg-QuotaCollectionDLQ"]}
    r, calls = _run(tmp_path, "destroy\npurge qg\n", state, purge=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _deleted(calls, "delete-table", "--table-name") == ["qg-Accounts"]
    assert _deleted(calls, "delete-bucket", "--bucket") == ["qg-artifacts-123456789012"]
    assert [q.rsplit("/", 1)[1] for q in _deleted(calls, "delete-queue", "--queue-url")] == ["qg-QuotaCollectionDLQ"]


def test_purge_flag_position_is_free(tmp_path):
    r, calls = _run(tmp_path, "destroy\npurge qg\n", STACKS_STATE, purge=True, purge_last=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _deleted(calls, "delete-table", "--table-name") == ["qg-Accounts", "qg-ServiceQuotas"]
    # PARAMS_FILE and PROFILE keep their positions.
    assert all(c[c.index("--profile") + 1] == "test" for c in calls if "--profile" in c)
    src = DESTROY.read_text()
    assert "read -r -p" in src and "read -p" not in src


def _purge_with_table_outcomes(tmp_path, outcomes):
    state = {**STACKS_STATE, "delete_table": {"qg-Accounts": outcomes}}
    r, calls = _run(tmp_path, "destroy\npurge qg\n", state, purge=True)
    attempts = [c for c in calls if len(c) > 1 and c[1] == "delete-table" and "qg-Accounts" in c]
    return r, attempts


def test_table_already_gone_counts_as_deleted(tmp_path):
    r, attempts = _purge_with_table_outcomes(tmp_path, ["gone"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(attempts) == 1
    assert "Deleted table: qg-Accounts (already gone)" in r.stdout
    assert "WARNING" not in r.stdout and "INCOMPLETE" not in r.stdout
    assert "Purged:" in r.stdout


def test_table_delete_retries_once_and_succeeds(tmp_path):
    for second in ("ok", "gone"):
        r, attempts = _purge_with_table_outcomes(tmp_path, ["ThrottlingException: slow down", second])
        assert r.returncode == 0, r.stdout + r.stderr
        assert len(attempts) == 2
        assert "Deleted table: qg-Accounts" in r.stdout
        assert "WARNING" not in r.stdout and "INCOMPLETE" not in r.stdout
        assert "Purged:" in r.stdout


def test_table_delete_real_failure_shows_aws_error_and_is_incomplete(tmp_path):
    msg = "An error occurred (AccessDeniedException) when calling the DeleteTable operation: not allowed"
    r, attempts = _purge_with_table_outcomes(tmp_path, [msg])
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(attempts) == 2
    assert f"WARNING: could not delete table qg-Accounts: {msg}" in r.stdout
    assert "Purge INCOMPLETE" in r.stdout and "Purged:" not in r.stdout
    # The other table is still deleted.
    assert "Deleted table: qg-ServiceQuotas" in r.stdout
