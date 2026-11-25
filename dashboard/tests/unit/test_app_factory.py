"""Test that QuotaWarden blueprints are registered and endpoints are accessible."""

import pytest

from app import create_app


class TestConfig:
    TESTING = True
    API_KEY = "test-key"
    CORS_ORIGINS = "*"
    INFRA_AWS_PROFILE = "test"


@pytest.fixture
def app():
    application = create_app(TestConfig)
    yield application


def test_quotawarden_blueprint_registered(app):
    assert "quotawarden" in app.blueprints


def test_root_route_registered(app):
    rules = [rule.rule for rule in app.url_map.iter_rules()]
    assert "/" in rules


def test_quotawarden_endpoints_registered(app):
    rules = [rule.rule for rule in app.url_map.iter_rules()]
    expected = [
        "/",
        "/quotawarden",
        "/api/v1/quotawarden/summary",
        "/api/v1/quotawarden/export",
        "/api/v1/quotawarden-internal/summary",
        "/api/v1/quotawarden-internal/collect",
        "/api/v1/quotawarden-internal/quotas-overview",
        "/api/v1/quotawarden-internal/accounts",
        "/api/v1/quotawarden-internal/quotas",
        "/api/v1/quotawarden-internal/records",
        "/api/v1/quotawarden-internal/events",
        "/api/v1/quotawarden-internal/coverage",
        "/api/v1/quotawarden-internal/export",
        "/api/v1/quotawarden-internal/accounts/<account_id>/regions",
    ]
    for endpoint in expected:
        assert endpoint in rules, f"Missing endpoint: {endpoint}"


def test_error_handlers_registered(app):
    client = app.test_client()
    resp = client.get("/nonexistent-route")
    assert resp.status_code == 404
    data = resp.get_json()
    assert "error" in data
    assert data["error"]["code"] == 404
