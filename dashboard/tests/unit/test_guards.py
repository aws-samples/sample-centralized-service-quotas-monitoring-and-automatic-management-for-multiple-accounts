"""guards: account scope precedence, fail-closed reads and input checks."""

from __future__ import annotations

import logging

import pytest
from flask import Flask

from app.api import guards
from app.read_model import ReadFailed, ReadModel
from tests import fixtures_scale as fx

A1, A2, A3 = fx.account_id(1), fx.account_id(2), fx.account_id(3)


def _app(model):
    app = Flask("t")
    app.config["READ_MODEL"] = model
    return app


def _scope(model):
    with _app(model).test_request_context():
        return guards.registered_account_ids()


@pytest.fixture
def res(monkeypatch):
    with fx.scale_env(monkeypatch) as resource:
        yield resource


def _put_account(res, aid, status="active"):
    res.Table(fx.PREFIX + "Accounts").put_item(Item={"account_id": aid, "status": status})


def _put_scope_row(res, ids):
    res.Table(fx.PREFIX + "AccountScope").put_item(Item={"account_id": "_direct_scope", "account_ids": ids})


def test_accounts_table_wins(res):
    _put_account(res, A1)
    _put_account(res, A2, "paused")
    _put_account(res, A3, "removed")
    _put_scope_row(res, [A3])
    assert _scope(fx.read_model(res)) == {A1, A2}


def test_scope_row_when_accounts_table_is_empty(res):
    _put_scope_row(res, [A2])
    assert _scope(fx.read_model(res)) == {A2}


def test_empty_scope_before_the_first_cycle(res):
    assert _scope(fx.read_model(res)) == frozenset()


def test_accounts_table_unreadable_falls_back(res, caplog):
    _put_scope_row(res, [A2])
    res.Table(fx.PREFIX + "Accounts").delete()
    with caplog.at_level(logging.WARNING):
        assert _scope(fx.read_model(res)) == {A2}
    assert "Accounts table unreadable" in caplog.text


def test_accounts_table_unreadable_with_no_fallback_raises(res):
    res.Table(fx.PREFIX + "Accounts").delete()
    with pytest.raises(ReadFailed):
        _scope(fx.read_model(res))


def test_every_source_failing_raises(res):
    model = ReadModel(res, "missing-", secret=fx.SECRET)
    with pytest.raises(ReadFailed):
        _scope(model)


def test_scope_is_cached_per_request(res):
    _put_account(res, A1)
    model = fx.read_model(res, cache_ttl=0)
    with _app(model).test_request_context():
        with fx.count_calls() as log:
            guards.registered_account_ids()
            guards.registered_account_ids()
    assert log.count("Query") == 2  # active + paused, once


def test_require_valid_account(res):
    _put_account(res, A1)
    with _app(fx.read_model(res)).test_request_context():
        assert guards.require_valid_account(A1) is None
        resp, code = guards.require_valid_account("12345")
        assert code == 400
        resp, code = guards.require_valid_account(A2)
        assert code == 404


@pytest.mark.parametrize("raw,ok", [("", True), ("1", True), ("200", True), ("0", False),
                                    ("201", False), ("abc", False), ("-5", False)])
def test_parse_limit(raw, ok):
    from werkzeug.exceptions import BadRequest
    app = Flask("t")
    with app.test_request_context(f"/?limit={raw}"):
        if ok:
            assert guards.parse_limit(50) == (int(raw) if raw else 50)
        else:
            with pytest.raises(BadRequest):
                guards.parse_limit(50)


def test_parse_account_param(res):
    from werkzeug.exceptions import BadRequest, NotFound
    _put_account(res, A1)
    app = _app(fx.read_model(res))
    with app.test_request_context(f"/?account_id={A1}"):
        assert guards.parse_account_param() == A1
    with app.test_request_context("/?account_id=1234"):
        with pytest.raises(BadRequest):
            guards.parse_account_param()
    with app.test_request_context(f"/?account_id={A2}"):
        with pytest.raises(NotFound):
            guards.parse_account_param()


def test_parse_since_and_enums():
    from werkzeug.exceptions import BadRequest
    app = Flask("t")
    with app.test_request_context("/?since=2026-01-01T00:00:00Z&level=critical,warning"):
        assert guards.parse_since() == "2026-01-01T00:00:00+00:00"
        assert guards.parse_enum_list("level", ("critical", "warning")) == ["critical", "warning"]
    with app.test_request_context("/?since=yesterday&level=bad"):
        with pytest.raises(BadRequest):
            guards.parse_since()
        with pytest.raises(BadRequest):
            guards.parse_enum_list("level", ("critical",))


def test_quotawarden_helpers_delegate(res):
    from app.api import quotawarden as qg
    _put_account(res, A1)
    with _app(fx.read_model(res)).test_request_context():
        assert qg._direct_account_ids() == {A1}
        assert qg._account_in_scope(A1) and not qg._account_in_scope(A2)
        assert qg.require_session is guards.require_session
