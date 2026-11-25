"""Cross-instance cache invalidation (app/services/cache_generation.py).

Each Lambda instance has its own ReadModel cache. A rename on one instance
must show on another instance's next request, not after the cache TTL.
"""
from __future__ import annotations

import pytest

from tests import fixtures_scale as fx

ACCOUNT = "123456789012"


@pytest.fixture
def two_instances(monkeypatch):
    with fx.scale_env(monkeypatch) as resource:
        fx.register(resource, ACCOUNT)
        model_a, model_b = fx.read_model(resource), fx.read_model(resource)
        app_a, app_b = fx.make_app(model_a), fx.make_app(model_b)
        yield resource, (app_a, model_a), (app_b, model_b)


def _name(app, model):
    with app.test_request_context("/"):
        (entry,) = model.account_index([ACCOUNT])
        return entry["name"]


def test_rename_on_one_instance_shows_on_the_other_at_once(two_instances):
    _res, (app_a, _model_a), (app_b, model_b) = two_instances
    assert _name(app_b, model_b) == ACCOUNT  # cached on instance B
    client = fx.signed_in_client(app_a)
    resp = client.post(f"/api/v1/quotawarden-internal/accounts/{ACCOUNT}/rename", json={"custom_name": "Prod payer"})
    assert resp.status_code == 200
    assert _name(app_b, model_b) == "Prod payer"


def test_without_a_write_the_cache_is_kept(two_instances):
    _res, _a, (app_b, model_b) = two_instances
    calls = []
    original = model_b.batch_get

    def counting(*a, **k):
        calls.append(a[0])
        return original(*a, **k)

    model_b.batch_get = counting
    _name(app_b, model_b)
    _name(app_b, model_b)
    assert calls.count("Summaries") == 1


def test_one_generation_read_per_request(two_instances):
    _res, _a, (app_b, model_b) = two_instances
    reads = []
    original = model_b.get_row

    def counting(logical, key, fields=None):
        reads.append(key)
        return original(logical, key, fields)

    model_b.get_row = counting
    with app_b.test_request_context("/"):
        model_b.account_index([ACCOUNT])
        model_b.registered_ids()
        model_b.account_index([ACCOUNT])
    assert reads.count({"account_id": "_web_cache_generation"}) == 1


def test_no_check_when_the_cache_is_off(monkeypatch):
    with fx.scale_env(monkeypatch) as resource:
        model = fx.read_model(resource, cache_ttl=0)
        app = fx.make_app(model)
        reads = []
        model.get_row = lambda *a, **k: reads.append(a) or None
        with app.test_request_context("/"):
            model.registered_ids()
        assert reads == []


def test_a_failed_check_never_fails_the_request(two_instances):
    _res, _a, (app_b, model_b) = two_instances

    def broken(*_a, **_k):
        raise RuntimeError("throttled")

    model_b.get_row = broken
    assert _name(app_b, model_b) == ACCOUNT


def test_generation_row_is_hidden_from_account_listings(two_instances):
    resource, (app_a, _model_a), _b = two_instances
    client = fx.signed_in_client(app_a)
    client.post(f"/api/v1/quotawarden-internal/accounts/{ACCOUNT}/rename", json={"custom_name": "X"})
    item = resource.Table(fx.PREFIX + "QuotaWardenAccountConfig").get_item(
        Key={"account_id": "_web_cache_generation"})["Item"]
    assert int(item["generation"]) == 1
    from app.api.quotawarden import _filter_internal_items
    assert _filter_internal_items([item]) == []
