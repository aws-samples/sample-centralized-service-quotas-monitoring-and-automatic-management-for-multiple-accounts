"""Bulk onboarding validator: lib/merge-direct-accounts.py check/normalize and
add-direct-accounts-bulk.sh before any AWS call (no AWS)."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

REPO = Path(__file__).resolve().parents[3]
HELPER = REPO / "deploy/scripts/lib/merge-direct-accounts.py"
BULK = REPO / "deploy/scripts/add-direct-accounts-bulk.sh"
SINGLE = REPO / "deploy/scripts/add-direct-account.sh"
PATH = "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"
_spec = importlib.util.spec_from_file_location("qw_merge_direct_accounts", HELPER)
merge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(merge)

A1, A2, A3 = "111111111111", "222222222222", "333333333333"
EXT = "ext-secret-ABCDEF123"


def _arn(acct: str, name: str = "QuotaWarden-Direct-Collector") -> str:
    return f"arn:aws:iam::{acct}:role/{name}"


def _params(tmp_path: Path, **extra) -> Path:
    p = tmp_path / "params.json"
    body = {"StackName": "qg", **extra}
    p.write_text(json.dumps(body, indent=2) + "\n")
    return p


def _run(mode: str, params: Path, rows: Path, out: Path | None = None, **env) -> SimpleNamespace:
    args = [str(HELPER), mode, str(params), str(rows)]
    if mode == "normalize":
        args.append(str(out or params.parent / "out.json"))
    return _helper(args, **env)


def _helper(argv: list[str], **env) -> SimpleNamespace:
    """Call the helper's main(argv) in-process with only PATH and the given variables set."""
    stdout, stderr = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, {"PATH": PATH, **env}, clear=True), \
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        rc = merge.main(argv)
    return SimpleNamespace(args=argv, returncode=rc, stdout=stdout.getvalue(), stderr=stderr.getvalue())


def _normalized(params: Path, rows: Path, **env) -> dict:
    """Run normalize and return the written rows by account ID."""
    out = params.parent / "out.json"
    r = _run("normalize", params, rows, out, **env)
    assert r.returncode == 0, r.stderr
    assert out.stat().st_mode & 0o777 == 0o600
    return {row["account_id"]: row for row in json.loads(out.read_text())}


def test_csv_input(tmp_path):
    params = _params(tmp_path)
    before = params.read_bytes()
    rows = tmp_path / "a.csv"
    rows.write_text(
        "# accounts for the demo\n"
        "name,account_id,external_id,am_mode,role_arn\n"
        "\n"
        f"Example Corp prod,{A1},{EXT},NotifyOnly,{_arn(A1)}\n"
        f"\"Example, dev\",{A2},{EXT},,\n"
    )
    r = _run("check", params, rows)
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines()[0] == "valid 2 account(s)"
    m = _normalized(params, rows)
    assert m[A1] == {"account_id": A1, "role_arn": _arn(A1), "external_id": EXT,
                     "name": "Example Corp prod", "am_mode": "notify_only"}
    assert m[A2] == {"account_id": A2, "role_arn": _arn(A2), "external_id": EXT,
                     "name": "Example, dev", "am_mode": ""}
    assert params.read_bytes() == before  # the parameters file is never written


def test_json_list_and_map_inputs(tmp_path):
    params = _params(tmp_path)
    rows = tmp_path / "a.json"
    rows.write_text(json.dumps([{"account_id": A1, "role_arn": _arn(A1), "external_id": EXT}]))
    assert set(_normalized(params, rows)) == {A1}
    rows.write_text(json.dumps({A2: {"role_arn": _arn(A2), "external_id": EXT, "am_mode": "observe"}}))
    m = _normalized(params, rows)
    assert set(m) == {A2} and m[A2]["am_mode"] == "observe"


def test_derived_role_arn_and_external_id_from_env(tmp_path):
    params = _params(tmp_path)
    rows = tmp_path / "a.csv"
    rows.write_text(f"account_id\n{A1}\n{A2}\n")
    m = _normalized(params, rows, QW_ROLE_NAME="QuotaWarden-Direct-Org", QW_EXTERNAL_ID=EXT)
    assert m[A1]["role_arn"] == _arn(A1, "QuotaWarden-Direct-Org")
    assert m[A2]["external_id"] == EXT


def test_partition_comes_from_the_first_explicit_arn(tmp_path):
    params = _params(tmp_path)
    rows = tmp_path / "a.csv"
    rows.write_text(f"account_id,role_arn,external_id\n{A1},,{EXT}\n"
                    f"{A2},arn:aws-us-gov:iam::{A2}:role/QuotaWarden-Direct-Collector,{EXT}\n")
    assert _normalized(params, rows)[A1]["role_arn"].startswith("arn:aws-us-gov:iam::")


def test_prefix_comes_from_the_parameters_file(tmp_path):
    params = _params(tmp_path, DirectRoleNamePrefix="Example-Quota-")
    rows = tmp_path / "a.csv"
    rows.write_text(f"account_id,role_arn,external_id\n{A1},{_arn(A1)},{EXT}\n")
    r = _run("check", params, rows)
    assert r.returncode == 1 and "Example-Quota-" in r.stderr


def test_missing_external_id_exits_3_without_env(tmp_path):
    params = _params(tmp_path)
    rows = tmp_path / "a.csv"
    rows.write_text(f"account_id\n{A1}\n")
    out = tmp_path / "out.json"
    r = _run("normalize", params, rows, out)
    assert r.returncode == 3
    assert "QW_EXTERNAL_ID" in r.stderr
    assert not out.exists()


@pytest.mark.parametrize("content,needle", [
    (f"account_id,external_id\n{A1},{EXT}\n{A1},{EXT}\n", "duplicate account_id"),
    (f"account_id,role_arn,external_id\n{A1},{_arn(A2)},{EXT}\n", f"IAM role in account {A1}"),
    (f"account_id,role_arn,external_id\n{A1},{_arn(A1, 'Other-Role')},{EXT}\n", "must start with"),
    (f"account_id,external_id\n{A1},short\n", "ExternalId must be 8 to 1224"),
    (f"account_id,external_id\n{A1},has space in it\n", "ExternalId must be 8 to 1224"),
    (f"account_id,external_id,am_mode\n{A1},{EXT},everything\n", "notify_and_adjust"),
    (f"account_id,external_id,region\n{A1},{EXT},us-east-1\n", "unknown column"),
    (f"account_id,external_id,name\n{A1},{EXT},<script>\n", "name must be"),
    (f"account_id,external_id\n12345,{EXT}\n", "12 digits"),
    (json.dumps([{"account_id": A1, "external_id": EXT, "tags": "x"}]), "unknown key"),
])
def test_invalid_rows_are_rejected_and_nothing_is_written(tmp_path, content, needle):
    params = _params(tmp_path)
    rows = tmp_path / ("a.json" if content.startswith("[") else "a.csv")
    rows.write_text(content)
    out = tmp_path / "out.json"
    r = _run("normalize", params, rows, out)
    assert r.returncode == 1
    assert needle in r.stderr
    assert not out.exists()


def test_every_error_is_listed(tmp_path):
    params = _params(tmp_path)
    rows = tmp_path / "a.csv"
    rows.write_text(f"account_id,external_id,am_mode\n{A1},short,\n{A2},{EXT},bogus\n")
    r = _run("check", params, rows)
    assert r.returncode == 1
    assert A1 in r.stderr and A2 in r.stderr


def test_no_size_limit_for_large_files(tmp_path):
    """The registry has no 4096-byte parameter or 64 KB secret limit."""
    params = _params(tmp_path)
    rows = tmp_path / "a.csv"
    rows.write_text("account_id,external_id\n" + "".join(f"{100000000000 + i},{EXT}\n" for i in range(1000)))
    assert len(_normalized(params, rows)) == 1000


def test_usage_errors_exit_2(tmp_path):
    params = _params(tmp_path)
    r = _helper([str(HELPER), "apply", str(params), str(params)])
    assert r.returncode == 2
    r = _helper([str(HELPER), "normalize", str(params), str(params)])
    assert r.returncode == 2


def test_external_id_never_printed(tmp_path):
    params = _params(tmp_path)
    rows = tmp_path / "a.csv"
    rows.write_text(f"account_id,external_id,name\n{A1},{EXT},Example\n{A2},,\n")
    for mode in ("check", "normalize"):
        r = _run(mode, params, rows, QW_EXTERNAL_ID="env-secret-XYZ987")
        assert r.returncode == 0, r.stderr
        assert EXT not in r.stdout + r.stderr
        assert "env-secret-XYZ987" not in r.stdout + r.stderr


def test_bulk_dry_run_makes_no_change(tmp_path):
    params = _params(tmp_path)
    rows = tmp_path / "a.csv"
    rows.write_text(f"account_id,external_id,name\n{A1},{EXT},Example\n")
    before = params.read_bytes()
    r = subprocess.run(["bash", str(BULK), str(params), str(rows)], capture_output=True, text=True,
                       env={"PATH": PATH, "QW_DRY_RUN": "1", "HOME": str(tmp_path)})
    assert r.returncode == 0, r.stderr
    assert "valid 1 account(s)" in r.stdout and "Dry run" in r.stdout
    assert EXT not in r.stdout + r.stderr
    assert params.read_bytes() == before


def test_bulk_invalid_rows_fail_before_any_aws_call(tmp_path):
    params = _params(tmp_path)
    rows = tmp_path / "a.csv"
    rows.write_text(f"account_id,external_id\n{A1},short\n")
    r = subprocess.run(["bash", str(BULK), str(params), str(rows)], capture_output=True, text=True,
                       env={"PATH": PATH, "HOME": str(tmp_path)})
    assert r.returncode != 0 and "ExternalId" in r.stderr


def test_scripts_are_executable_and_keep_external_ids_off_argv():
    for script in (BULK, SINGLE):
        assert script.stat().st_mode & 0o111
        src = script.read_text()
        assert "merge-direct-accounts.py" in src and "normalize" in src
        assert "read -r -s" in src
        assert "--arg" not in src  # jq --arg would put values on argv
    assert HELPER.stat().st_mode & 0o111
    lib = (REPO / "deploy/scripts/lib/direct-accounts.sh").read_text()
    assert "accounts_registry.py" in lib and "secretsmanager" not in lib


def test_single_add_rejects_bad_am_mode_without_writing(tmp_path):
    params = _params(tmp_path)
    before = params.read_bytes()
    r = subprocess.run(["bash", str(SINGLE), str(params), A1, _arn(A1)], capture_output=True, text=True,
                       env={"PATH": PATH, "QW_EXTERNAL_ID": EXT, "QW_AM_MODE": "everything",
                            "HOME": str(tmp_path)})
    assert r.returncode != 0 and "am_mode" in r.stderr
    assert params.read_bytes() == before
