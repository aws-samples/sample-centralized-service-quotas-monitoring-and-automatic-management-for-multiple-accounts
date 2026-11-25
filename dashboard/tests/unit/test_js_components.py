"""Runs the node:test suite for the dashboard's JS components (skipped without node)."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

DASHBOARD = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_component_tests_pass():
    # TAP reporter explicitly: since Node 23 the default reporter is "spec" even
    # when stdout is not a terminal, which prints "ℹ fail 0" instead of "# fail 0".
    result = subprocess.run(["node", "--test", "--test-reporter=tap", "tests/js/"], cwd=DASHBOARD,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]
    assert re.search(r"^(?:#|ℹ) fail 0$", result.stdout, re.MULTILINE), result.stdout[-4000:]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("script", ["app/static/qw_components.js", "app/static/quotawarden.js",
                                    "tests/js/fake_accounts.js", "tests/js/combobox_1000_demo.js"])
def test_scripts_parse(script):
    result = subprocess.run(["node", "--check", script], cwd=DASHBOARD, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
