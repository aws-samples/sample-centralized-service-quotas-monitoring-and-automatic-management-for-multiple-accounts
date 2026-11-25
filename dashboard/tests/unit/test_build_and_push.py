"""build-and-push.sh with IMMUTABLE ECR tags: no :latest, partition-aware URI, no tag reuse."""
from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path

import pytest

from tests.unit.test_web_tier_isolation import REPO

SCRIPT = REPO / "deploy" / "scripts" / "build-and-push.sh"
SYS_PATH = "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"
URI = "123456789012.dkr.ecr.cn-north-1.amazonaws.com.cn/quotawarden"

AWS = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["QW_LOG"], "a") as fh:
    fh.write(json.dumps(["aws"] + args) + "\n")
if args[:2] == ["ecr", "describe-repositories"]:
    if "--query" in args:
        print(os.environ["QW_URI"])
    sys.exit(0)
if args[:2] == ["ecr", "describe-images"]:
    tag = args[args.index("--image-ids") + 1]
    sys.exit(0 if tag == "imageTag=" + os.environ.get("QW_EXISTING_TAG", "-") else 254)
if args[:2] == ["ecr", "get-login-password"]:
    print("pw")
sys.exit(0)
'''

DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["QW_LOG"], "a") as fh:
    fh.write(json.dumps(["docker"] + sys.argv[1:]) + "\n")
if sys.argv[1:2] == ["login"]:
    sys.stdin.read()
sys.exit(0)
'''


def _run(tmp_path: Path, tag: str, existing: str = "-"):
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in (("aws", AWS), ("docker", DOCKER)):
        f = bindir / name
        f.write_text(body)
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "log.jsonl"
    log.write_text("")
    r = subprocess.run(["bash", str(SCRIPT), tag, "test"], capture_output=True, text=True, timeout=60,
                       env={"PATH": f"{bindir}:{SYS_PATH}", "QW_LOG": str(log), "QW_URI": URI,
                            "QW_EXISTING_TAG": existing, "REPO_NAME": "quotawarden",
                            "AWS_REGION": "cn-north-1", "HOME": str(tmp_path)})
    return r, [json.loads(line) for line in log.read_text().splitlines()]


def test_new_tag_builds_and_pushes_only_that_tag(tmp_path):
    r, calls = _run(tmp_path, "v9")
    assert r.returncode == 0, r.stdout + r.stderr
    docker = [c[1:] for c in calls if c[0] == "docker"]
    build = next(c for c in docker if c[0] == "build")
    tags = [build[i + 1] for i, a in enumerate(build) if a == "-t"]
    assert tags == ["quotawarden:v9", f"{URI}:v9"]
    assert [c for c in docker if c[0] == "push"] == [["push", f"{URI}:v9"]]
    assert not any("latest" in a for c in docker for a in c)
    login = next(c for c in docker if c[0] == "login")
    assert login[-1] == "123456789012.dkr.ecr.cn-north-1.amazonaws.com.cn"
    assert f"{URI}:v9" in r.stdout


def test_existing_explicit_tag_fails_before_any_build(tmp_path):
    r, calls = _run(tmp_path, "v1", existing="v1")
    assert r.returncode == 1
    assert "already exists" in r.stderr and "immutable" in r.stderr
    assert not [c for c in calls if c[0] == "docker"]


def test_uri_comes_from_describe_repositories():
    src = SCRIPT.read_text()
    assert "repositories[0].repositoryUri" in src
    assert "amazonaws.com" not in src
    assert ":latest" not in src
    # The default-tag slice used by test_direct_registry_refresh still works.
    assert src.index("IMAGE_SOURCES=(") < src.index('PARAMS_FILE=""')


# First install in params-file mode: the repository is missing until the ECR
# stack exists, and the database stack's DataKmsKeyArn output is the data key.
AWS_FIRST_INSTALL = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["QW_LOG"], "a") as fh:
    fh.write(json.dumps(["aws"] + args) + "\n")
created = os.environ["QW_STATE"]
if args[:2] == ["ecr", "describe-repositories"]:
    if not os.path.exists(created):
        sys.exit(254)
    if "--query" in args:
        print(os.environ["QW_URI"])
    sys.exit(0)
if args[:2] == ["cloudformation", "deploy"]:
    if args[args.index("--stack-name") + 1].endswith("-ecr"):
        open(created, "w").close()
    sys.exit(0)
if args[:2] == ["cloudformation", "describe-stacks"]:
    print(os.environ["QW_DATA_KEY"])
    sys.exit(0)
if args[:2] == ["ecr", "describe-images"]:
    sys.exit(254)
if args[:2] == ["ecr", "get-login-password"]:
    print("pw")
sys.exit(0)
'''
DATA_KEY = "arn:aws-cn:kms:cn-north-1:123456789012:key/0000aaaa-0000-0000-0000-00000000da7a"


def _flag(call, name):
    return call[call.index(name) + 1]


def _overrides(call):
    start = call.index("--parameter-overrides") + 1
    end = next(i for i in range(start, len(call)) if call[i].startswith("--"))
    return call[start:end]


@pytest.mark.parametrize("operator_key", ["", "arn:aws-cn:kms:cn-north-1:123456789012:key/0000bbbb-0000-0000-0000-000000000001"])
def test_first_install_deploys_the_database_stack_before_ecr(tmp_path, operator_key):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("aws", AWS_FIRST_INSTALL), ("docker", DOCKER)):
        f = bindir / name
        f.write_text(body)
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    params = tmp_path / "parameters.json"
    params.write_text(json.dumps({"StackName": "qgt", "RepositoryName": "qgt-repo", "KmsKeyArn": operator_key}))
    log = tmp_path / "log.jsonl"
    log.write_text("")
    r = subprocess.run(["bash", str(SCRIPT), str(params), "test"], capture_output=True, text=True, timeout=60,
                       env={"PATH": f"{bindir}:{SYS_PATH}", "QW_LOG": str(log), "QW_URI": URI,
                            "QW_STATE": str(tmp_path / "ecr-created"), "QW_DATA_KEY": DATA_KEY,
                            "QW_STACK_TAGS": "Owner=test", "AWS_REGION": "cn-north-1", "HOME": str(tmp_path)})
    assert r.returncode == 0, r.stdout + r.stderr
    calls = [json.loads(line)[1:] for line in log.read_text().splitlines()]
    cfn = [c for c in calls if c[0] == "cloudformation"]
    assert [(c[1], _flag(c, "--stack-name")) for c in cfn] == [
        ("deploy", "qgt-database"), ("describe-stacks", "qgt-database"), ("deploy", "qgt-ecr")]
    database, outputs, ecr = cfn
    assert _flag(database, "--template-file").endswith("/templates/00-database.yaml")
    assert _overrides(database) == ["StackName=qgt", f"KmsKeyArn={operator_key}"]
    assert "OutputKey=='DataKmsKeyArn'" in _flag(outputs, "--query")
    assert _flag(ecr, "--template-file").endswith("/templates/02-ecr.yaml")
    assert _overrides(ecr) == ["StackName=qgt", "RepositoryName=qgt-repo", f"KmsKeyArn={DATA_KEY}"]
    for call in (database, ecr):
        assert _flag(call, "--tags") == "Owner=test"
        assert "--no-fail-on-empty-changeset" in call
    # The image is pushed to the new repository and recorded in the params file.
    assert json.loads(params.read_text())["ImageUri"].startswith(f"{URI}:")
