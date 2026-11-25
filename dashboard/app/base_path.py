"""Serve the app under a URL prefix (the API Gateway stage, for example /prod).

API Gateway's default endpoint puts the stage name in front of every path:
``https://<api-id>.execute-api.<region>.amazonaws.com/prod/...``. The Lambda
Web Adapter passes the path to the app without the stage, so Flask needs
``SCRIPT_NAME`` to build links, redirects and cookie paths that include it.

The middleware sets ``SCRIPT_NAME`` to ``QW_BASE_PATH`` and strips the prefix
from ``PATH_INFO`` when it is still there, so it works with or without the
stage in the incoming path. ``request.path`` (and every auth check that uses
it) never contains the prefix; ``request.script_root`` is the prefix.
"""

from __future__ import annotations

import re

_VALID = re.compile(r"^(/[A-Za-z0-9_-]+)*$")


class BasePathMiddleware:
    def __init__(self, wsgi_app, base: str):
        self.wsgi_app = wsgi_app
        self.base = base

    def __call__(self, environ, start_response):
        base = self.base
        path = environ.get("PATH_INFO", "") or ""
        if path == base or path.startswith(base + "/"):
            path = path[len(base):] or "/"
        environ["PATH_INFO"] = path
        environ["SCRIPT_NAME"] = base
        return self.wsgi_app(environ, start_response)


def install_base_path(flask_app) -> None:
    """Wrap ``flask_app.wsgi_app`` when ``QW_BASE_PATH`` is set; reject an invalid value."""
    base = str(flask_app.config.get("QW_BASE_PATH") or "").rstrip("/")
    if not _VALID.match(base):
        raise RuntimeError("QW_BASE_PATH must be empty or like /prod (letters, digits, '-' and '_')")
    if not base:
        return
    # Session and CSRF cookies are scoped to the prefix (Path=/prod).
    flask_app.config["SESSION_COOKIE_PATH"] = base
    flask_app.wsgi_app = BasePathMiddleware(flask_app.wsgi_app, base)
