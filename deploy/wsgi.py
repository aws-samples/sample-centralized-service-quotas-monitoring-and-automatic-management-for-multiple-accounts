"""WSGI entry point for gunicorn.

Creates the Flask app and starts the background schedulers.
"""

import logging
import os

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

# Lambda: read the secrets named by *_SECRET_ARN before the config loads.
import secret_env
secret_env.load()
from app import create_app
from app.config import Config

app = create_app()

# Never serve with a missing, short or placeholder API key or signing key.
from app.secret_policy import require_strong_secrets
require_strong_secrets(app.config)

# Single-task mode only: start the scheduler inside the web worker when
# ENABLE_SCHEDULER is true. With the separate scheduler service (the
# default), the web task sets ENABLE_SCHEDULER=false and this is a no-op.
from app.services.scheduler import start_quotawarden_scheduler
start_quotawarden_scheduler(app)
