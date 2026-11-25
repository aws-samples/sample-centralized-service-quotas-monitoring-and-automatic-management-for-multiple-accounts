"""Every CSV writer quote-prefixes cells that a spreadsheet would run as a formula."""
from __future__ import annotations

import csv
import io

import pytest
from flask import Flask

from app.api import read_api
from app.api.quotawarden import _CSV_HEADERS, _csv_cell, export_csv
from tests.unit.test_read_failures_and_delivery import ACCOUNT, client, get_assessment  # noqa: F401  (fixtures)

PREFIXES = ["=", "+", "-", "@", "\t", "\r"]
PAYLOADS = [p + 'HYPERLINK("http://x")' for p in PREFIXES]


def _rows(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text)))


@pytest.mark.parametrize("payload", PAYLOADS)
def test_csv_cell_quote_prefixes_formula_starts(payload):
    assert _csv_cell(payload) == "'" + payload


@pytest.mark.parametrize("value, expected", [("Buckets", "Buckets"), (None, ""), (42, "42"), ("a=b", "a=b")])
def test_csv_cell_keeps_benign_values(value, expected):
    assert _csv_cell(value) == expected


@pytest.mark.parametrize("payload", PAYLOADS)
def test_export_csv_is_formula_safe(payload):
    record = {h: "x" for h in _CSV_HEADERS}
    record.update(quota_name=payload, jira_ticket_key=None, customer_name="Benign")
    rows = _rows(export_csv([record]))
    assert rows[0] == _CSV_HEADERS
    row = dict(zip(_CSV_HEADERS, rows[1]))
    assert row["quota_name"] == "'" + payload
    assert row["jira_ticket_key"] == "" and row["customer_name"] == "Benign"


@pytest.mark.parametrize("payload", PAYLOADS)
def test_csv_stream_is_formula_safe(payload):
    app = Flask(__name__)

    @app.route("/x")
    def _x():
        return read_api.csv_stream(["a", "b", "c"], iter([[payload, "Benign", None]]), "/x")

    resp = app.test_client().get("/x")
    assert resp.status_code == 200 and resp.mimetype == "text/csv"
    rows = _rows(resp.get_data(as_text=True))
    assert rows == [["a", "b", "c"], ["'" + payload, "Benign", ""], ["#rows", "1"]]


@pytest.mark.parametrize("payload", PAYLOADS)
def test_assessment_export_is_formula_safe(payload, monkeypatch, get_assessment):  # noqa: F811
    from app.api import guards

    rows = [{"account_id": ACCOUNT, "region": None, "service_name": "Benign", "quota_code": "L-1",
             "quota_name": payload, "scenario": "unmanaged_unused"}]

    class _Model:
        def account_assessments(self, account_id):
            return list(rows)

    monkeypatch.setattr(guards, "rm", lambda: _Model())
    resp = get_assessment(f"/api/v1/quotawarden-internal/assessment/{ACCOUNT}/export")
    assert resp.status_code == 200
    out = _rows(resp.get_data(as_text=True))
    assert out[1] == [ACCOUNT, "", "Benign", "L-1", "'" + payload, "unmanaged_unused", "No", "No"]
