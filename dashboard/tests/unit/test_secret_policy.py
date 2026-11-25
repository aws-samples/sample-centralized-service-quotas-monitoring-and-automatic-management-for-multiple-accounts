"""Placeholder, short or missing keys never reach a running deployment."""

import io
from pathlib import Path

import pytest
from flask import Flask

from app import secret_policy
from app.secret_policy import require_strong_secrets, secret_problem

REPO_ROOT = Path(__file__).resolve().parents[3]
STRONG = "a" * 16 + "b" * 16 + "c" * 16  # 48 chars, not a placeholder

OLD_PLACEHOLDERS = [
    "YOUR_API_KEY_HERE",
    "GENERATE_A_RANDOM_SECRET_KEY",
    "fallback-dev-key",
    "CHANGE-ME",
]


@pytest.mark.parametrize("value", OLD_PLACEHOLDERS)
def test_known_placeholders_are_rejected(value):
    assert "placeholder" in secret_problem("ApiKey", value)


def test_short_key_is_rejected():
    assert "shorter than 32" in secret_problem("ApiKey", "x" * 16)


def test_empty_key_is_rejected():
    assert "empty" in secret_problem("FlaskSecretKey", "")


def test_strong_key_is_accepted():
    assert secret_problem("ApiKey", STRONG) is None


def test_startup_fails_with_empty_flask_secret():
    with pytest.raises(RuntimeError, match="FLASK_SECRET_KEY is empty"):
        require_strong_secrets({"API_KEY": STRONG, "FLASK_SECRET_KEY": ""})  # nosec B105 - test fixture, not a credential


def test_startup_fails_with_placeholder_api_key():
    with pytest.raises(RuntimeError, match="API_KEY is a known placeholder"):
        require_strong_secrets({"API_KEY": "YOUR_API_KEY_HERE", "FLASK_SECRET_KEY": STRONG})


def test_startup_passes_with_strong_secrets():
    require_strong_secrets({"API_KEY": STRONG, "FLASK_SECRET_KEY": STRONG})


@pytest.mark.parametrize("value,expected_rc", [("YOUR_API_KEY_HERE", 1), ("x" * 16, 1), (STRONG, 0)])
def test_cli_used_by_shell_scripts(value, expected_rc, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(value))
    assert secret_policy._main(["secret_policy.py", "ApiKey"]) == expected_rc


def test_cookie_signing_has_no_fallback_key():
    from app.api.cognito_auth import _encode_cookie

    app = Flask(__name__)
    app.config.update(FLASK_SECRET_KEY="", SECRET_KEY=None)  # nosec B106 - test fixture, not a credential
    with app.app_context():
        with pytest.raises(RuntimeError, match="FLASK_SECRET_KEY is not set"):
            _encode_cookie({"a": 1})


def test_no_fallback_dev_key_in_code():
    source = (REPO_ROOT / "dashboard" / "app" / "api" / "cognito_auth.py").read_text()
    assert "fallback-dev-key" not in source


def test_shell_scripts_and_entry_point_enforce_the_policy():
    preflight = (REPO_ROOT / "deploy" / "scripts" / "preflight.sh").read_text()
    deploy = (REPO_ROOT / "deploy" / "scripts" / "deploy.sh").read_text()
    wsgi = (REPO_ROOT / "deploy" / "wsgi.py").read_text()
    assert "secret_policy.py" in preflight
    assert "secret_policy.py" in deploy
    assert "require_strong_secrets(app.config)" in wsgi
    assert (REPO_ROOT / "deploy" / "scripts" / "rotate-secrets.sh").exists()


def test_service_template_requires_secret_arns():
    template = (REPO_ROOT / "deploy" / "cloudformation" / "templates" / "04-service.yaml").read_text()
    block = template.split("ApiKeySecretArn:", 1)[1].split("\n\n", 1)[0]
    assert "Default" not in block
    assert "AllowedPattern" in block
    assert "  ApiKey:\n" not in template
    assert "  FlaskSecretKey:\n" not in template
