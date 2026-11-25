"""Public release guard: no private service names or internal identifiers.

The patterns are built from fragments so this file never matches them.
Skipped when the tree is not a git checkout (for example a release export).
"""
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]

_PRIVATE = "|".join([
    "co" + "da",
    "as" + "as",
    "pl" + "x",
    "gae" + "ul",
    r"aws\." + "dev",
    # The partner name only: the AWS feature "Automatic Management" is allowed.
    "auto" + "mat-it",
    "sa" + "gihak",
    "(partner|field) " + "finding",
    # POSIX word boundaries: "\b" is a GNU extension that the macOS regex
    # library used by git grep ignores, so it matched nothing locally.
    r"(^|[^[:alnum:]_])QW-" + r"[0-9]{2}([^[:alnum:]_]|$)",
    r"(^|[^[:alnum:]_])v3\." + r"[0-9]",
    r"gitlab\.aws\." + "dev",
    r"w\.ama" + r"zon\.com",
    "8635" + "18414120",
    "5269" + "55696649",
    "8966" + "79677421",
])

_AMAZON_TOKEN = r"[A-Za-z0-9@._-]*ama" + r"zon\.com"
_ALLOWED_AMAZON = [
    re.compile(r"^(\.|[a-z0-9-]+\.)?console\.aws\.ama" + r"zon\.com$"),
    re.compile(r"^docs\.aws\.ama" + r"zon\.com$"),
    re.compile(r"^aws\.ama" + r"zon\.com$"),
    re.compile(r"^opensource-codeofconduct@ama" + r"zon\.com$"),
]
_LICENSE_LINE = "Copyright Ama" + "zon.com, Inc. or its affiliates. All Rights Reserved."


def _git(*args):
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True)


@pytest.fixture(scope="module", autouse=True)
def _require_git():
    if _git("rev-parse", "--show-toplevel").returncode != 0:
        pytest.skip("not a git checkout")


def test_no_private_names_or_internal_ids():
    out = _git("grep", "-I", "-i", "-n", "-E", _PRIVATE)
    assert out.returncode in (0, 1), out.stderr
    assert out.stdout == ""


def test_feature_is_called_automatic_management():
    """The Service Quotas feature is "Automatic Management", never shortened."""
    out = _git("grep", "-I", "-i", "-n", "-E", "auto" + " management")
    assert out.returncode in (0, 1), out.stderr
    assert out.stdout == ""


def test_amazon_domains_are_public_links_only():
    out = _git("grep", "-I", "-i", "-n", "-o", "-E", _AMAZON_TOKEN)
    assert out.returncode in (0, 1), out.stderr
    bad = []
    for hit in out.stdout.splitlines():
        path, _, rest = hit.partition(":")
        _, _, token = rest.partition(":")
        token_l = token.lower()
        if any(p.match(token_l) for p in _ALLOWED_AMAZON):
            continue
        if path == "LICENSE" and _LICENSE_LINE in (REPO / "LICENSE").read_text():
            continue
        bad.append(hit)
    assert bad == []


def test_no_wheels_tracked():
    out = _git("ls-files", "*.whl")
    assert out.returncode == 0, out.stderr
    assert out.stdout == ""
