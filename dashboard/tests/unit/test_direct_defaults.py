"""Direct onboarding must work when the params file leaves the optional direct
settings out.

deploy.sh passed an empty DirectRoleSessionName, which overrode the template
default and made STS reject the AssumeRole call (RoleSessionName length 0).
"""

from __future__ import annotations

import importlib
import sys

from tests.unit.test_web_tier_isolation import REPO


def test_deploy_falls_back_to_defaults_for_direct_settings():
    text = (REPO / "deploy" / "scripts" / "deploy.sh").read_text()
    assert "get_param DirectRoleSessionName" not in text
    assert "get_param DirectRoleNamePrefix" not in text
    assert text.count("get_param_or DirectRoleSessionName quotawarden-direct") == 3
    assert text.count("get_param_or DirectRoleNamePrefix QuotaWarden-Direct-") == 4


def test_config_treats_empty_env_as_default(monkeypatch):
    monkeypatch.setenv("DIRECT_ROLE_SESSION_NAME", "")
    monkeypatch.setenv("DIRECT_ROLE_NAME_PREFIX", " ")
    import app.config as config
    try:
        importlib.reload(config)
        assert config.Config.DIRECT_ROLE_SESSION_NAME == "quotawarden-direct"
        assert config.Config.DIRECT_ROLE_NAME_PREFIX == "QuotaWarden-Direct-"
    finally:
        monkeypatch.delenv("DIRECT_ROLE_SESSION_NAME")
        monkeypatch.delenv("DIRECT_ROLE_NAME_PREFIX")
        importlib.reload(config)


def test_lambda_treats_empty_env_as_default(monkeypatch):
    monkeypatch.setenv("DIRECT_ROLE_SESSION_NAME", "")
    monkeypatch.setenv("DIRECT_ROLE_NAME_PREFIX", "")
    sys.path.insert(0, str(REPO / "deploy" / "lambda" / "quota_collector"))
    import handler  # noqa: E402
    try:
        importlib.reload(handler)
        assert handler.DIRECT_ROLE_SESSION_NAME == "quotawarden-direct"
        assert handler.DIRECT_ROLE_NAME_PREFIX == "QuotaWarden-Direct-"
    finally:
        monkeypatch.delenv("DIRECT_ROLE_SESSION_NAME")
        monkeypatch.delenv("DIRECT_ROLE_NAME_PREFIX")
        importlib.reload(handler)


def test_orchestrator_uses_default_session_name_when_blank(monkeypatch):
    from unittest.mock import MagicMock, patch

    import json

    from tests.unit.registry_fakes import patch_registry
    from tests.unit.test_orchestrator import _make_config, _make_orchestrator

    DIRECT_ACCOUNT = "111122223333"
    direct_map = json.dumps({DIRECT_ACCOUNT: {
        "role_arn": f"arn:aws:iam::{DIRECT_ACCOUNT}:role/QuotaWarden-Direct-Collector",
        "external_id": "ext-0123456789abcdef"}})
    patch_registry(monkeypatch, direct_map)
    orch, _ = _make_orchestrator(config=_make_config(
        DIRECT_ROLE_NAME_PREFIX="QuotaWarden-Direct-", DIRECT_ROLE_SESSION_NAME=""))
    sts = MagicMock()
    sts.assume_role.return_value = {"Credentials": {"AccessKeyId": "A", "SecretAccessKey": "S", "SessionToken": "T"}}
    with patch("app.services.quotawarden_orchestrator.boto3.client", return_value=sts), \
            patch("app.services.quotawarden_orchestrator.boto3.Session"):
        orch._assume_direct_session(DIRECT_ACCOUNT)
    assert sts.assume_role.call_args.kwargs["RoleSessionName"] == "quotawarden-direct"
