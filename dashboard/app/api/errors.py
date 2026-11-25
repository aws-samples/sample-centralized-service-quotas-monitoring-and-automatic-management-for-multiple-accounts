"""Error handling middleware for QuotaWarden.

Registers Flask error handlers that return consistent JSON error responses
for all HTTP error codes.
"""

import logging

from flask import jsonify
from werkzeug.exceptions import HTTPException

logger = logging.getLogger(__name__)


def register_error_handlers(app):
    """Register error handlers on the Flask app for consistent JSON error responses.

    Handles 400, 401, 403, 404, 500, and generic HTTPException/Exception cases.
    All responses follow the structure:
        {"error": {"code": <status>, "message": "<description>", "details": {}}}
    """

    @app.errorhandler(400)
    def bad_request(error):
        message = _extract_message(error, "Bad request")
        return jsonify({
            "error": {
                "code": 400,
                "message": message,
                "details": {}
            }
        }), 400

    @app.errorhandler(401)
    def unauthorized(error):
        message = _extract_message(error, "Invalid or missing API key")
        return jsonify({
            "error": {
                "code": 401,
                "message": message,
                "details": {}
            }
        }), 401

    @app.errorhandler(403)
    def forbidden(error):
        message = _extract_message(error, "Access denied for the requested account")
        return jsonify({
            "error": {
                "code": 403,
                "message": message,
                "details": {}
            }
        }), 403

    @app.errorhandler(404)
    def not_found(error):
        message = _extract_message(error, "Resource not found")
        return jsonify({
            "error": {
                "code": 404,
                "message": message,
                "details": {}
            }
        }), 404

    @app.errorhandler(500)
    def internal_server_error(error):
        logger.exception("Internal server error: %s", error)
        return jsonify({
            "error": {
                "code": 500,
                "message": "Internal server error",
                "details": {}
            }
        }), 500

    @app.errorhandler(HTTPException)
    def handle_http_exception(error):
        return jsonify({
            "error": {
                "code": error.code,
                "message": error.description or "An error occurred",
                "details": {}
            }
        }), error.code

    @app.errorhandler(Exception)
    def handle_generic_exception(error):
        logger.exception("Unhandled exception: %s", error)
        return jsonify({
            "error": {
                "code": 500,
                "message": "Internal server error",
                "details": {}
            }
        }), 500


def _extract_message(error, default):
    """Extract a descriptive message from an error object."""
    if hasattr(error, "description") and error.description:
        desc = error.description
        # Werkzeug HTTPExceptions have a default description — use ours if it's the generic one
        if isinstance(error, HTTPException) and desc == type(error)().description:
            return default
        return desc
    return default
