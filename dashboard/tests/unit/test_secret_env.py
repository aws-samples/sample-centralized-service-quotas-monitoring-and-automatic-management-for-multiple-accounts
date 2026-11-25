"""deploy/secret_env.py: the web function reads its secrets at start."""
from __future__ import annotations

import importlib.util

import pytest

from tests.unit.test_web_tier_isolation import REPO


def _module():
    spec = importlib.util.spec_from_file_location("qw_secret_env", REPO / "deploy" / "secret_env.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeClient:
    def __init__(self, values=None, error=None):
        self.values, self.error, self.calls = values or {}, error, []

    def get_secret_value(self, SecretId):
        self.calls.append(SecretId)
        if self.error:
            raise self.error
        return {"SecretString": self.values[SecretId]}


def test_loads_only_missing_values_with_an_arn():
    mod = _module()
    (api, api_arn), (flask, flask_arn), (cognito, cognito_arn) = mod.SECRETS
    env = {api_arn: "arn:a", flask_arn: "arn:f", flask: "already-set", cognito_arn: ""}
    client = FakeClient({"arn:a": "key-value"})
    assert mod.load(env, client) == [api]
    assert env[api] == "key-value"
    assert env[flask] == "already-set"
    assert cognito not in env
    assert client.calls == ["arn:a"]
    assert [n for n, _ in mod.SECRETS] == ["API_KEY", "FLASK_SECRET_KEY", "COGNITO_APP_CLIENT_SECRET"]


def test_nothing_to_do_creates_no_client():
    assert _module().load({}, client=None) == []


def test_errors_propagate():
    mod = _module()
    with pytest.raises(RuntimeError):
        mod.load({mod.SECRETS[1][1]: "arn:f"}, FakeClient(error=RuntimeError("denied")))


def test_wsgi_loads_secrets_before_the_app_config():
    src = (REPO / "deploy" / "wsgi.py").read_text()
    assert src.index("secret_env.load()") < src.index("from app import create_app")
