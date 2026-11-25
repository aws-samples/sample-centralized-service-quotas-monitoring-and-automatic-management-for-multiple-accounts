"""Test-wide guard: no test reaches real DynamoDB through the read model.

Request handlers build ``ReadModel.from_env()`` when the app has no
``READ_MODEL`` configured. In a test that would talk to whatever AWS
credentials the machine has, so it fails loudly instead. Tests inject a
moto-backed model (see tests/fixtures_scale.py); a test that needs the real
constructor is marked ``allow_from_env`` and runs under moto.
"""

import pytest


class ReadModelFromEnvInTest(BaseException):
    """BaseException so Flask's error handlers cannot turn it into a 500."""


def pytest_configure(config):
    config.addinivalue_line("markers", "allow_from_env: the test may call ReadModel.from_env (under moto)")


@pytest.fixture(autouse=True)
def _no_read_model_from_env(request, monkeypatch):
    if request.node.get_closest_marker("allow_from_env"):
        return
    from app.read_model import ReadModel

    def _refuse(cls, *args, **kwargs):
        raise ReadModelFromEnvInTest(
            "ReadModel.from_env() called in a test: inject READ_MODEL (tests/fixtures_scale.py)")

    monkeypatch.setattr(ReadModel, "from_env", classmethod(_refuse))
