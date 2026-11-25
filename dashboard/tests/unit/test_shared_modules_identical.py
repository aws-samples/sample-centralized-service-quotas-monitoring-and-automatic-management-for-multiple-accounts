"""Modules shared by the dashboard and the Lambda collector stay identical.

The Lambda zip carries its own copy (it cannot import the dashboard
package), so the two copies must never drift.
"""
from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SHARED = ["direct_role_mapping.py", "quota_insights.py", "services/fake_aws.py"]


@pytest.mark.parametrize("name", SHARED)
def test_dashboard_and_lambda_copies_are_identical(name):
    dashboard = REPO / "dashboard" / "app" / name
    name = Path(name).name
    lam = REPO / "deploy" / "lambda" / "quota_collector" / name
    assert dashboard.read_bytes() == lam.read_bytes(), name
