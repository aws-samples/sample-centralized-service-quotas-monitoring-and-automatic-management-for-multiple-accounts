"""deploy.sh: template-parameter filter, no secrets on argv, monitoring stack, admin group."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from tests.unit.test_web_tier_isolation import REPO, _template

DEPLOY = REPO / "deploy" / "scripts" / "deploy.sh"
SRC = DEPLOY.read_text()
SYS_PATH = "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"
PLATFORM_TEMPLATES = {"01-networking.yaml", "02-ecr.yaml", "04-service.yaml", "06-notifications.yaml",
                "08-artifacts.yaml", "10-monitoring.yaml"}

_HEAD = re.compile(r'^\s*deploy_stack \\\n\s*"\$\{TEMPLATES_DIR\}/([^"]+)" \\$', re.M)


def _blocks():
    """(template, [keys]) for every deploy_stack call: its continuation lines."""
    out = []
    for m in _HEAD.finditer(SRC):
        lines = SRC[m.end():].split("\n")[1:]
        keys = []
        for line in lines[1:]:  # lines[0] is the stack name
            key = re.match(r'^\s*"([A-Za-z0-9]+)=', line)
            if key:
                keys.append(key.group(1))
            if not line.rstrip().endswith("\\"):
                break
        out.append((m.group(1), keys))
    return out


def _slice(start: str, end: str) -> str:
    return SRC[SRC.index(start):SRC.index(end)]


# (a) every key passed to a template is declared in it
def test_every_key_passed_to_platform_templates_is_declared():
    blocks = [b for b in _blocks() if b[0] in PLATFORM_TEMPLATES]
    assert {b[0] for b in blocks} == PLATFORM_TEMPLATES
    for name, keys in blocks:
        declared = set(_template(name)["Parameters"])
        assert keys and set(keys) <= declared, (name, sorted(set(keys) - declared))


# (b) the filter keeps declared keys and drops the rest with a note
def test_filter_drops_undeclared_keys(tmp_path):
    tpl = tmp_path / "t.yaml"
    tpl.write_text("AWSTemplateFormatVersion: '2010-09-09'\n"
                   "Parameters:\n  StackName:\n    Type: String\n    Default: x\n"
                   "  KmsKeyArn:  # comment\n    Type: String\n\n"
                   "Conditions:\n  NotAParam: !Equals [a, a]\n"
                   "Resources:\n  Res:\n    Type: AWS::SNS::Topic\n")
    fn = _slice("template_parameters() {", "deploy_stack() {")
    script = fn + '\nfilter_params "$1" "StackName=a b" "Unknown=1" "KmsKeyArn=arn=x" "NotAParam=2" "Res=3"\n' \
        'printf "<%s>\\n" "${FILTERED_PARAMS[@]}"\n'
    script_file = tmp_path / "filter.sh"
    script_file.write_text("set -euo pipefail\n" + script)
    r = subprocess.run(["/bin/bash", str(script_file), str(tpl)],
                       capture_output=True, text=True, env={"PATH": SYS_PATH})
    assert r.returncode == 0, r.stderr
    kept = [ln for ln in r.stdout.splitlines() if ln.startswith("<")]
    assert kept == ["<StackName=a b>", "<KmsKeyArn=arn=x>"]
    assert "Note: t.yaml has no parameter Unknown; not passed." in r.stdout
    assert "no parameter NotAParam" in r.stdout and "no parameter Res" in r.stdout


def test_filter_runs_before_the_unchanged_check():
    fn = _slice("deploy_stack() {", "# True only when the stack is in a stable state")
    assert fn.index('filter_params "${template}" "$@"') < fn.index("stack_unchanged")
    assert '--parameter-overrides ${params[@]+"${params[@]}"}' in fn


# (c) put_secret_file never puts the value on a command line
def _stub(path: Path, body: str):
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def test_put_secret_file_keeps_value_off_argv(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "argv.jsonl"
    _stub(bindir / "aws", f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
content = None
for a in args:
    if a.startswith("file://"):
        content = open(a[len("file://"):]).read()
with open({str(log)!r}, "a") as fh:
    fh.write(json.dumps({{"argv": args, "content": content}}) + "\\n")
""")
    qw_tmp = tmp_path / "qgtmp"
    qw_tmp.mkdir(mode=0o700)
    value = "s3cr3t VALUE $with 'quotes' and\nnewline"
    fn = _slice("put_secret_file() {", "# $1 = label, $2 = secret ARN")
    script = "set -euo pipefail\nPROFILE_ARGS=()\n" + fn + '\nput_secret_file "arn:aws:secretsmanager:x" "${QW_TEST_VALUE}"\n'
    script_file = tmp_path / "put_secret.sh"
    script_file.write_text(script)
    r = subprocess.run(["/bin/bash", str(script_file)], capture_output=True, text=True,
                       env={"PATH": f"{bindir}:{SYS_PATH}", "QW_TMP": str(qw_tmp), "REGION": "us-east-1",
                                 "QW_TEST_VALUE": value})
    assert r.returncode == 0, r.stderr
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(calls) == 1
    argv = calls[0]["argv"]
    assert argv[:2] == ["secretsmanager", "put-secret-value"]
    assert all("s3cr3t" not in a for a in argv)
    assert calls[0]["content"] == value
    assert list(qw_tmp.iterdir()) == []


def test_put_secret_file_fails_loudly(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _stub(bindir / "aws", "#!/bin/sh\nexit 3\n")
    qw_tmp = tmp_path / "qgtmp"
    qw_tmp.mkdir()
    fn = _slice("put_secret_file() {", "# $1 = label, $2 = secret ARN")
    script_file = tmp_path / "put_secret.sh"
    script_file.write_text("set -euo pipefail\nPROFILE_ARGS=()\n" + fn + '\nput_secret_file id v\n')
    r = subprocess.run(["/bin/bash", str(script_file)],
                       capture_output=True, text=True,
                       env={"PATH": f"{bindir}:{SYS_PATH}", "QW_TMP": str(qw_tmp), "REGION": "us-east-1"})
    assert r.returncode != 0 and "could not write the secret id" in r.stderr
    assert list(qw_tmp.iterdir()) == []


# (d) no secret on argv, no legacy account handling
@pytest.mark.parametrize("needle", [
    "ApiKeyValue=${", "FlaskSecretKeyValue=${", "SlackWebhookUrlValue=$(", "JiraApiTokenValue=$(",
    "--temporary-password", "DirectAccountIds", "DirectAssumeRoleResources", ".DirectRoleAccountMap",
    "PROFILE_FLAG", "--secret-string \"${",
])
def test_forbidden_strings(needle):
    assert needle not in SRC


def test_secrets_stack_bootstrap_only_when_new():
    block = _slice('SECRETS_PARAMS=(', 'API_KEY_SECRET_ARN=')
    assert block.index('describe-stacks --stack-name "${STACK_PREFIX}-secrets"') < block.index("ApiKeyValue=")
    assert '"ApiKeyValue=pending-deploy-000000"' in block
    assert '"FlaskSecretKeyValue=pending-deploy-000000"' in block
    # >= the 07-secrets MinLength (16), < the 32-character secret policy
    assert 16 <= len("pending-deploy-000000") < 32
    resolve = _slice("resolve_secret() {", "# Writes a secret value")
    assert '!= "${BOOTSTRAP_SECRET}"' in resolve
    after = SRC[SRC.index("API_KEY_SECRET_ARN="):SRC.index("# 3d. Artifacts")]
    assert 'reconcile_secret "API key' in after and 'reconcile_secret "Flask secret key"' in after


def test_admin_password_goes_through_a_private_input_file():
    block = _slice('echo "  Creating default admin user..."', "# 8. Adoption tracking")
    assert '--cli-input-json "file://${ADMIN_INPUT}"' in block
    assert 'ADMIN_INPUT="$(umask 077 && mktemp "${QW_TMP}/' in block
    assert "umask 077 && printf 'Username: admin" in block


def test_private_temp_dir_and_single_trap():
    assert 'QW_TMP="$(umask 077 && mktemp -d "${TMPDIR:-/tmp}/qw-deploy.XXXXXX")"' in SRC
    assert len(re.findall(r"^\s*trap ", SRC, re.M)) == 1
    assert 'BUILD_DIR="${QW_TMP}/lambda-build"' in SRC


# (e) monitoring after the second service pass; artifacts before the first
def test_stack_order():
    order = [m.start() for m in re.finditer(r'"\$\{TEMPLATES_DIR\}/04-service.yaml"', SRC)]
    assert len(order) == 2
    monitoring = SRC.index('"${TEMPLATES_DIR}/10-monitoring.yaml"')
    assert monitoring > order[1]
    assert SRC.index('"${TEMPLATES_DIR}/08-artifacts.yaml"') < order[0]
    keys = next(k for name, k in _blocks() if name == "10-monitoring.yaml")
    assert set(keys) == {"StackName", "AlertsTopicArn"}
    assert "LoadBalancerFullName" not in SRC


# (f) the admin user is added to QuotaWardenAdmins after it is created
def test_admin_added_to_admins_group():
    create = SRC.index("cognito-idp admin-create-user")
    add = SRC.index("cognito-idp admin-add-user-to-group")
    assert create < add
    assert "--group-name QuotaWardenAdmins" in SRC[add:add + 300]


def test_bash_32_compatible():
    for bad in ("mapfile", "readarray", "declare -A", ",,}"):
        assert bad not in SRC
    assert os.access(DEPLOY, os.R_OK)
