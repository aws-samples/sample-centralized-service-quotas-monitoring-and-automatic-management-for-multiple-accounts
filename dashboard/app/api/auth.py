"""API key authentication middleware for QuotaWarden."""

import hmac
from functools import wraps

from flask import current_app, jsonify, request


def require_api_key(f):
    """Decorator that validates the X-API-Key header against the configured API_KEY.

    Returns HTTP 401 with a JSON error if the key is missing or invalid.
    """

    @wraps(f)
    def decorated(*args, **kwargs):
        api_key = request.headers.get("X-API-Key")
        configured_key = current_app.config.get("API_KEY", "")

        # Constant-time comparison.
        if not api_key or not configured_key or not hmac.compare_digest(api_key, configured_key):
            return jsonify({
                "error": {
                    "code": 401,
                    "message": "Invalid or missing API key"
                }
            }), 401

        return f(*args, **kwargs)

    return decorated
