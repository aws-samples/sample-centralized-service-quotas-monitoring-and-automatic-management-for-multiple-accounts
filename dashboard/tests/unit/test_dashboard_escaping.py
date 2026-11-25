"""Customer names and error text render as text, never as markup."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[2] / "app"
TEMPLATE = (APP / "templates" / "quotawarden_dashboard.html").read_text()
SCRIPT = (APP / "static" / "quotawarden.js").read_text()
COMPONENTS_JS = APP / "static" / "qw_components.js"
COMPONENTS = COMPONENTS_JS.read_text()

PAYLOAD = 'a" onmouseover="alert(1)'


def _js_function(name: str, source: str = SCRIPT) -> str:
    match = re.search(r"function " + name + r"\(.*?\n    \}\n", source, re.S)
    assert match, f"{name} not found in the dashboard script"
    return match.group(0)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_esc_is_safe_inside_a_quoted_attribute():
    script = _js_function("esc", COMPONENTS) + (
        "const out = esc(" + json.dumps(PAYLOAD) + ");"
        "process.stdout.write(JSON.stringify({out, attr: '<span data-x=\"' + out + '\">'}));"
    )
    result = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert '"' not in result["out"] and "'" not in result["out"]
    assert result["out"] == "a&quot; onmouseover=&quot;alert(1)"
    # The attribute value ends only where the template closes it.
    assert result["attr"].count('"') == 2


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_esc_handles_numbers_and_empty():
    script = _js_function("esc", COMPONENTS) + (
        "process.stdout.write(JSON.stringify([esc(0), esc(null), esc(undefined), esc(\"<b>&'\")]));"
    )
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == ["0", "", "", "&lt;b&gt;&amp;&#39;"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_html_tag_keeps_a_payload_inside_one_quoted_attribute():
    script = (
        "const QW = require(" + json.dumps(str(COMPONENTS_JS)) + ");"
        "const v = " + json.dumps(PAYLOAD) + ";"
        "process.stdout.write(JSON.stringify(String(QW.html`<span data-x=\"${v}\">${v}</span>`)));"
    )
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert out == '<span data-x="a&quot; onmouseover=&quot;alert(1)">a&quot; onmouseover=&quot;alert(1)</span>'
    # The attribute value ends only where the template closes it.
    assert out.count('"') == 2


def test_dashboard_script_has_no_escaper_of_its_own():
    # One escaper for the whole UI: esc() in qw_components.js, used by html``.
    assert "function esc(" not in SCRIPT


def test_esc_does_not_use_the_inner_html_trick():
    assert "innerHTML" not in _js_function("esc", COMPONENTS)


def test_toast_sets_the_message_as_text():
    body = _js_function("toast")
    assert "innerHTML" not in body
    assert "textContent = msg" in body


INLINE_HANDLER = re.compile(r"\son[a-z]+\s*=", re.I)


def test_no_inline_scripts_or_event_handlers():
    """Strict CSP (script-src 'self') needs zero inline script."""
    assert re.findall(r"<script(?![^>]*\bsrc=)", TEMPLATE) == []
    assert not INLINE_HANDLER.search(TEMPLATE)
    # HTML built in JS must not add inline handlers either
    assert not re.search(r"""[`'"][^`'"]*<[a-z][^>]*\son[a-z]+=""", SCRIPT)
    assert "javascript:" not in TEMPLATE + SCRIPT


def test_csp_has_no_unsafe_inline_for_scripts():
    from app.security_headers import CONTENT_SECURITY_POLICY
    script_src = [d for d in CONTENT_SECURITY_POLICY.split(";") if d.strip().startswith("script-src")][0]
    assert "unsafe-inline" not in script_src and "unsafe-eval" not in script_src
    # API Gateway adds no headers: the app's policy is the only one.
    assert "script-src 'self';" in CONTENT_SECURITY_POLICY


def test_responses_carry_security_headers():
    from app import create_app
    from tests.unit.test_internal_api_auth import TestConfig
    resp = create_app(TestConfig).test_client().get("/api/v1/health")
    assert "script-src 'self';" in resp.headers["Content-Security-Policy"]
    assert resp.headers["X-Frame-Options"] == "DENY"
