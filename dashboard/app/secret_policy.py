"""Minimum rules for the API key and the Flask signing key.

Single source of truth for three callers:

- the web entry point (``deploy/wsgi.py``), which refuses to start with a weak
  key;
- ``deploy/scripts/preflight.sh``, which checks the values in the parameters
  file;
- ``deploy/scripts/deploy.sh``, which checks the value it is about to deploy,
  including one it reuses from Secrets Manager.

The shell scripts run this file directly and pass the value on stdin, so it
never appears in a process listing::

    printf '%s' "$value" | python3 dashboard/app/secret_policy.py ApiKey
"""

from __future__ import annotations

import sys

MIN_SECRET_LENGTH = 32

# Values that have shipped in example files or code. Compared case-insensitively.
KNOWN_PLACEHOLDERS = frozenset(
    {
        "your_api_key_here",
        "generate_a_random_secret_key",
        "fallback-dev-key",
        "change-me",
        "changeme",
        "replace-me",
        "secret",
        "test-key",
        "test-api-key",
    }
)

ROTATE_HINT = (
    "Rotate it with deploy/scripts/rotate-secrets.sh, or leave ApiKey and "
    "FlaskSecretKey empty in the parameters file so deploy.sh generates them."
)


def secret_problem(name: str, value: str | None) -> str | None:
    """Return why ``value`` is unacceptable for secret ``name``, or None if it's fine."""
    value = (value or "").strip()
    if not value:
        return f"{name} is empty"
    if value.lower() in KNOWN_PLACEHOLDERS or value.upper().startswith("YOUR_"):
        return f"{name} is a known placeholder value"
    if len(value) < MIN_SECRET_LENGTH:
        return f"{name} is shorter than {MIN_SECRET_LENGTH} characters"
    return None


def require_strong_secrets(config) -> None:
    """Raise RuntimeError unless API_KEY and FLASK_SECRET_KEY meet the policy.

    ``config`` is a Flask config mapping (or any mapping).
    """
    problems = [
        p
        for p in (
            secret_problem("API_KEY", config.get("API_KEY")),
            secret_problem("FLASK_SECRET_KEY", config.get("FLASK_SECRET_KEY")),
        )
        if p
    ]
    if problems:
        raise RuntimeError(
            "Refusing to start: " + "; ".join(problems) + ". " + ROTATE_HINT
        )


def _main(argv: list[str]) -> int:
    name = argv[1] if len(argv) > 1 else "secret"
    problem = secret_problem(name, sys.stdin.read())
    if problem:
        print(problem)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
