"""Load the web tier's secrets from Secrets Manager into the environment.

Lambda has no equivalent of ECS secret injection, and secret values must not
be stored in function environment variables. The web function gets the
secret ARNs instead (``*_SECRET_ARN``); this module reads each value with
GetSecretValue at start, before ``app.config`` is imported.

Only names that are unset or empty are filled, so a local ``.env`` or an ECS
injected value wins. Errors propagate: the process fails to start rather
than serve without its signing key. Values are never logged.
"""

from __future__ import annotations

import os

# (variable for the value, variable holding the secret ARN)
SECRETS = (
    ("API_KEY", "API_KEY_SECRET_ARN"),
    ("FLASK_SECRET_KEY", "FLASK_SECRET_KEY_SECRET_ARN"),
    ("COGNITO_APP_CLIENT_SECRET", "COGNITO_APP_CLIENT_SECRET_ARN"),
)


def load(environ=None, client=None) -> list[str]:
    """Fill missing secret variables from their ARNs; return the names loaded."""
    environ = os.environ if environ is None else environ
    wanted = {name: environ.get(arn_var, "").strip() for name, arn_var in SECRETS
              if not environ.get(name) and environ.get(arn_var, "").strip()}
    if not wanted:
        return []
    if client is None:
        import boto3

        client = boto3.client("secretsmanager")
    loaded = []
    for name, arn in wanted.items():
        environ[name] = client.get_secret_value(SecretId=arn)["SecretString"]
        loaded.append(name)
    return loaded
