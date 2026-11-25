"""Concurrent CSV exports are capped per user and in total (429 + Retry-After), and slots come back."""
from __future__ import annotations

import csv
import io
import logging

import pytest

from tests import fixtures_scale as fx

BASE = "/api/v1/quotawarden-internal"


@pytest.fixture
def env(monkeypatch):
    def make(**kwargs):
        model = fx.read_model(resource, **kwargs)
        app = fx.make_app(model)
        return model, app, fx.signed_in_client(app)
    with fx.scale_env(monkeypatch) as resource:
        fx.seed(resource, accounts=3)
        yield make


def _held(model) -> list[str]:
    """Slot rows whose lease has not expired."""
    import time
    table = model._table("QuotaWardenAccountConfig")
    items = table.scan()["Items"]
    return sorted(i["account_id"] for i in items
                  if str(i["account_id"]).startswith("_export_") and int(i.get("lease_expires_at", 0)) > time.time())


def _rows(resp):
    return list(csv.reader(io.StringIO(resp.get_data(as_text=True))))


def test_second_export_by_the_same_user_gets_429_until_the_first_ends(env, caplog):
    model, _, client = env()
    first = client.get(f"{BASE}/export?type=quotas", buffered=False)
    assert first.status_code == 200
    assert len(_held(model)) == 2  # one user slot, one global slot
    with caplog.at_level(logging.WARNING):
        second = client.get(f"{BASE}/export?type=accounts")
    assert second.status_code == 429
    assert second.headers["Retry-After"] == "30"
    assert second.headers["Cache-Control"] == "no-store"
    assert second.get_json()["error"]["reason"] == "export_user"
    assert "QW_EXPORT_REJECTED" in caplog.text and "reason=user" in caplog.text
    first.close()  # the server closes the response: slots are given back
    assert _held(model) == []
    assert client.get(f"{BASE}/export?type=accounts").status_code == 200


def test_global_cap_gives_429_to_other_users(env, monkeypatch):
    from app.api import read_api
    model, _, client = env(export_max_total=2, export_per_user=1)
    users = iter(["alice", "bob", "carol"])
    monkeypatch.setattr(read_api, "_export_user", lambda: next(users))
    a = client.get(f"{BASE}/export?type=quotas", buffered=False)
    b = client.get(f"{BASE}/export?type=quotas", buffered=False)
    c = client.get(f"{BASE}/export?type=quotas")
    assert (a.status_code, b.status_code, c.status_code) == (200, 200, 429)
    assert c.get_json()["error"]["reason"] == "export_busy"
    assert c.headers["Retry-After"] == "30"
    # carol's user slot was given back when the global slot was refused.
    assert len(_held(model)) == 4
    b.close()  # streamed responses close in reverse order (Flask context stack)
    a.close()
    assert _held(model) == []


def test_lease_released_when_the_export_completes(env):
    model, _, client = env()
    resp = client.get(f"{BASE}/export?type=quotas")
    assert _rows(resp)[-1][0] == "#rows"
    assert _held(model) == []


def test_lease_released_when_the_export_is_truncated(env, monkeypatch):
    from app.read_model import Deadline
    model, _, client = env()
    monkeypatch.setattr(model, "export_deadline", lambda: Deadline(0))
    rows = _rows(client.get(f"{BASE}/export?type=quotas"))
    assert rows[-1][0] == "#truncated"
    assert _held(model) == []


@pytest.mark.parametrize("fail_at", [0, 3])
def test_lease_released_on_an_exception(env, fail_at):
    from app.api.read_api import csv_stream
    from app.read_model import ReadFailed
    model, app, _ = env()

    def rows():
        for n in range(fail_at):
            yield [n]
        raise ReadFailed("ServiceQuotas", "ProvisionedThroughputExceededException")

    limiter = model.export_limiter()
    with app.test_request_context("/x"):
        if fail_at == 0:
            # Failure before the stream starts: 503 from the error handler, slots freed.
            with pytest.raises(ReadFailed):
                csv_stream(["n"], rows(), "/x", None, limiter)
        else:
            resp = csv_stream(["n"], rows(), "/x", None, limiter)
            text = "".join(resp.response)
            assert text.strip().splitlines()[-1] == "#truncated,3,read_failed"
    assert _held(model) == []


def test_aborted_stream_releases_and_logs(env, caplog):
    from app.api.read_api import csv_stream
    model, app, _ = env()
    limiter = model.export_limiter()
    with app.test_request_context("/x"), caplog.at_level(logging.INFO):
        resp = csv_stream(["n"], ([n] for n in range(5000)), "/x", None, limiter)
        it = iter(resp.response)
        next(it)
        resp.close()
    assert "QW_EXPORT_ABORTED" in caplog.text and "QW_EXPORT_COMPLETE" not in caplog.text
    assert _held(model) == []


def test_api_key_export_is_limited_too(env):
    model, app, _ = env()
    key = {"X-API-Key": "test-api-key"}
    first = app.test_client().get("/api/v1/quotawarden/export", headers=key, buffered=False)
    assert first.status_code == 200
    second = app.test_client().get("/api/v1/quotawarden/export", headers=key)
    assert second.status_code == 429
    first.close()
    assert _held(model) == []


def test_expired_lease_is_taken_over(env):
    from app.services.export_limiter import ExportLimiter
    model, _, _ = env()
    now = [1000.0]
    table = model._table("QuotaWardenAccountConfig")
    lim = ExportLimiter(table, max_total=1, per_user=1, lease_seconds=900, clock=lambda: now[0])
    held, _ = lim.acquire("u")
    assert held is not None
    assert lim.acquire("v") == (None, "busy")
    now[0] += 901  # the holder died without releasing
    took, _ = lim.acquire("v")
    assert took is not None
    held.release()  # a late release by the old owner does not free the new lease
    assert lim.acquire("w") == (None, "busy")


def test_dynamodb_error_fails_closed(env, monkeypatch):
    from botocore.exceptions import ClientError
    model, _, client = env()

    class Broken:
        def update_item(self, **kwargs):
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "UpdateItem")

    from app.services.export_limiter import ExportLimiter
    monkeypatch.setattr(model, "export_limiter", lambda: ExportLimiter(Broken()))
    resp = client.get(f"{BASE}/export?type=quotas")
    assert resp.status_code == 503 and resp.headers.get("Retry-After")


def test_user_key_is_hashed_and_limits_are_bounded():
    from app.services.export_limiter import MAX_SLOTS, ExportLimiter
    key = ExportLimiter.user_key("eng@example.com")
    assert "example" not in key and len(key) == 32
    lim = ExportLimiter(object(), max_total=5000, per_user=50)
    assert lim.max_total == MAX_SLOTS and lim.per_user == 50
    assert ExportLimiter(object(), max_total=3, per_user=9).per_user == 3


class _FakeResource:
    def Table(self, name):  # noqa: N802 - boto3 name
        return name


@pytest.mark.allow_from_env
def test_limits_come_from_the_environment(monkeypatch):
    import boto3
    from app.read_model import ReadModel
    monkeypatch.setenv("QW_MAX_CONCURRENT_EXPORTS", "7")
    monkeypatch.setenv("QW_MAX_EXPORTS_PER_USER", "2")
    monkeypatch.setenv("QW_EXPORT_DEADLINE_SECONDS", "840")
    monkeypatch.setattr(boto3.session.Session, "resource", lambda self, *a, **k: _FakeResource())
    model = ReadModel.from_env()
    assert (model.export_max_total, model.export_per_user) == (7, 2)
    assert model.export_limiter().lease_seconds == 900
