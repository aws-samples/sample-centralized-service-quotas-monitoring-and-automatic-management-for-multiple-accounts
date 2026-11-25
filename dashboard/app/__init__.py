"""Flask application factory for QuotaWarden."""

import os

from flask import Flask
from flask_cors import CORS

from flask.json.provider import DefaultJSONProvider

from app.config import Config


class SetAwareJSONProvider(DefaultJSONProvider):
    """Serialize sets and frozensets as sorted JSON lists."""

    @staticmethod
    def default(o):
        if isinstance(o, (set, frozenset)):
            try:
                return sorted(o)
            except TypeError:
                return sorted(o, key=str)
        return DefaultJSONProvider.default(o)


READ_FAILED_RETRY_AFTER_SECONDS = 5


def cors_origins() -> list[str]:
    """Origins from env CORS_ORIGINS (comma list); empty when unset or when any entry is "*"."""
    raw = os.environ.get("CORS_ORIGINS", "") or ""
    origins = [o.strip() for o in raw.split(",") if o.strip()]
    if not origins or any("*" in o for o in origins):
        return []
    return origins


def _register_read_failed_handler(flask_app):
    """A failed DynamoDB read is a 503 with Retry-After, never an empty list."""
    import logging

    from flask import jsonify, request

    from app.read_model import ReadFailed

    log = logging.getLogger("app.read_model")

    @flask_app.errorhandler(ReadFailed)
    def _read_failed(exc):
        log.warning("QW_READ_FAILED route=%s source=%s reason=%s", request.path, exc.source, exc.reason)
        resp = jsonify({"error": {
            "code": 503,
            "message": "Data could not be read. Try again shortly.",
            "retry_after": READ_FAILED_RETRY_AFTER_SECONDS,
        }})
        resp.status_code = 503
        resp.headers["Retry-After"] = str(READ_FAILED_RETRY_AFTER_SECONDS)
        return resp


def create_app(config_object=None):
    """Create and configure the Flask application.

    Args:
        config_object: Optional configuration object. Defaults to Config.

    Returns:
        Configured Flask application instance.
    """
    flask_app = Flask(__name__)
    # DynamoDB string/number sets (e.g. notified_versions) come back
    # as Python sets, which the default JSON provider can't serialize.
    flask_app.json = SetAwareJSONProvider(flask_app)

    if config_object is None:
        flask_app.config.from_object(Config)
    else:
        flask_app.config.from_object(config_object)

    # Serve under QW_BASE_PATH (the API Gateway stage) when it is set.
    from app.base_path import install_base_path
    install_base_path(flask_app)

    # CORS is off unless env CORS_ORIGINS names explicit origins (never "*").
    # The dashboard is served from the same origin as its API.
    origins = cors_origins()
    if origins:
        CORS(flask_app, origins=origins)

    # Register blueprints
    from app.api.quotawarden import quotawarden_bp
    from app.api.read_api import read_api_bp
    from app.api.actions_api import actions_bp

    flask_app.register_blueprint(quotawarden_bp)
    flask_app.register_blueprint(read_api_bp)
    flask_app.register_blueprint(actions_bp)

    # Security headers on every response. API Gateway adds none, so the app
    # sets all of them (CSP, HSTS, frame, nosniff, referrer).
    from app.security_headers import add_security_headers
    flask_app.after_request(add_security_headers)

    # Register error handlers
    from app.api.errors import register_error_handlers
    register_error_handlers(flask_app)
    _register_read_failed_handler(flask_app)

    # Initialize Cognito authentication (if configured)
    from app.api.cognito_auth import cognito_auth_bp, cognito_before_request, cognito_after_request
    cognito_domain = flask_app.config.get("COGNITO_DOMAIN") or os.environ.get("COGNITO_DOMAIN", "")
    cognito_client_id = flask_app.config.get("COGNITO_APP_CLIENT_ID") or os.environ.get("COGNITO_APP_CLIENT_ID", "")
    if cognito_domain and cognito_client_id:
        flask_app.register_blueprint(cognito_auth_bp)
        flask_app.before_request(cognito_before_request)
        flask_app.after_request(cognito_after_request)
        import logging as _logging
        _logging.getLogger(__name__).info("Cognito auth enabled (domain=%s)", cognito_domain)
    else:
        import logging as _logging
        _logging.getLogger(__name__).info("Cognito not configured — auth disabled")

    # DynamoDB tables are managed by CloudFormation (00-storage.yaml).
    # No runtime table creation needed.

    return flask_app
