"""Entry point for the QuotaWarden Dashboard.

Checks DynamoDB connectivity before launching Flask and exits with code 1
when the check fails.
"""

import logging
import os
import sys

import boto3
from dotenv import load_dotenv

# Load .env BEFORE importing app modules so Config class attributes
# (evaluated at import time) pick up environment variables.
load_dotenv()

from app import create_app
from app.config import Config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def validate_dynamodb_connectivity() -> bool:
    """Validate DynamoDB connectivity via DescribeTable."""
    try:
        table_name = f"{Config.TABLE_PREFIX}QuotaWardenAccountConfig"
        ddb = boto3.Session(region_name=Config.AWS_REGION).client("dynamodb")
        ddb.describe_table(TableName=table_name)
        logger.info("DynamoDB connectivity validated.")
        return True
    except Exception as exc:
        logger.error("Startup validation failed: unable to reach DynamoDB table %s: %s",
                     table_name, exc)
        return False


def main():
    """Run startup validation and launch the Flask application."""
    logger.info("Starting QuotaWarden Dashboard...")

    if not validate_dynamodb_connectivity():
        logger.error("DynamoDB validation failed. Exiting.")
        sys.exit(1)

    logger.info("Startup validations complete. Starting server...")
    app = create_app()

    # Start background data-collection scheduler
    from app.services.scheduler import start_quotawarden_scheduler

    if not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        start_quotawarden_scheduler(app)

    app.run(host=Config.HOST, port=Config.PORT, debug=Config.DEBUG)


if __name__ == "__main__":
    main()
