"""Notification subscribe/unsubscribe are restricted."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from tests.unit.test_internal_api_auth import TestConfig, sign_in

HEALTH = "arn:aws:sns:us-east-1:111122223333:qg-health"
ALERTS = "arn:aws:sns:us-east-1:111122223333:qg-alerts"


@pytest.fixture
def client(monkeypatch):
    from app import create_app
    from app.config import Config

    monkeypatch.setattr(Config, "SNS_HEALTH_TOPIC_ARN", HEALTH, raising=False)
    monkeypatch.setattr(Config, "SNS_ALERTS_TOPIC_ARN", ALERTS, raising=False)
    monkeypatch.setattr(Config, "NOTIFICATION_PROTOCOLS", "email", raising=False)
    c = create_app(TestConfig).test_client()
    return sign_in(c)


def _subscribe(client, **body):
    sns = MagicMock()
    sns.subscribe.return_value = {"SubscriptionArn": "arn:aws:sns:us-east-1:111122223333:qg-alerts:abc"}
    with patch("app.api.quotawarden._get_sns_client", return_value=sns):
        resp = client.post("/api/v1/quotawarden-internal/notifications/subscribe", json=body)
    return resp, sns


def test_email_is_allowed_by_default(client):
    resp, sns = _subscribe(client, topic="alerts", protocol="email", endpoint="ops@example.com")
    assert resp.status_code == 201
    sns.subscribe.assert_called_once()


@pytest.mark.parametrize("protocol,endpoint", [
    ("https", "https://hooks.example.com/x"),
    ("sms", "+15551234567"),
    ("sqs", "arn:aws:sqs:us-east-1:111122223333:q"),
])
def test_other_protocols_are_off_by_default(client, protocol, endpoint):
    resp, sns = _subscribe(client, topic="alerts", protocol=protocol, endpoint=endpoint)
    assert resp.status_code == 400
    sns.subscribe.assert_not_called()


@pytest.mark.parametrize("endpoint", [
    "arn:aws:sqs:us-east-1:999999999999:q",   # other account
    "arn:aws:sqs:eu-west-1:111122223333:q",   # other region
    "arn:aws:lambda:us-east-1:111122223333:function:f",  # wrong service for sqs
])
def test_sqs_must_be_same_account_and_region(client, monkeypatch, endpoint):
    from app.config import Config

    monkeypatch.setattr(Config, "NOTIFICATION_PROTOCOLS", "email,sqs", raising=False)
    resp, sns = _subscribe(client, topic="alerts", protocol="sqs", endpoint=endpoint)
    assert resp.status_code == 400
    sns.subscribe.assert_not_called()


def test_same_account_sqs_allowed_when_enabled(client, monkeypatch):
    from app.config import Config

    monkeypatch.setattr(Config, "NOTIFICATION_PROTOCOLS", "email,sqs", raising=False)
    resp, _ = _subscribe(client, topic="alerts", protocol="sqs", endpoint="arn:aws:sqs:us-east-1:111122223333:q")
    assert resp.status_code == 201


def test_invalid_email_rejected(client):
    resp, _ = _subscribe(client, topic="alerts", protocol="email", endpoint="not-an-email")
    assert resp.status_code == 400


def _unsubscribe(client, topic_arn):
    sns = MagicMock()
    sns.get_subscription_attributes.return_value = {"Attributes": {"TopicArn": topic_arn}}
    with patch("app.api.quotawarden._get_sns_client", return_value=sns):
        resp = client.post("/api/v1/quotawarden-internal/notifications/unsubscribe",
                           json={"subscription_arn": "arn:aws:sns:us-east-1:111122223333:other-topic:abc"})
    return resp, sns


def test_unsubscribe_refuses_other_topics(client):
    resp, sns = _unsubscribe(client, "arn:aws:sns:us-east-1:111122223333:other-topic")
    assert resp.status_code == 403
    sns.unsubscribe.assert_not_called()


def test_unsubscribe_allows_quotawarden_topics(client):
    resp, sns = _unsubscribe(client, ALERTS)
    assert resp.status_code == 200
    sns.unsubscribe.assert_called_once()
