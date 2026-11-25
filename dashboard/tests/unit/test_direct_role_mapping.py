"""Tests for direct cross-account onboarding.

Covers:
- direct_role_mapping.validate_entry: a valid entry and the fail-closed cases
- Orchestrator _get_assumed_session: AssumeRole with the registry ExternalId;
  unregistered, paused and removed accounts are refused before STS; rotation
  fallback; KMS failure fails closed
- Dispatcher: only registered accounts, credential_source carried into SQS
- Discovery: accounts tagged credential_source, external_id never persisted
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from app.direct_role_mapping import DirectRoleMappingError, validate_entry
from tests.unit.registry_fakes import patch_registry

ACCT = "123456789012"
GOOD = {
    ACCT: {
        "role_arn": f"arn:aws:iam::{ACCT}:role/QuotaWarden-Direct-Collector",
        "external_id": "ext-secret-123",
    }
}
ARN = GOOD[ACCT]["role_arn"]


# ---------------------------------------------------------------------------
# Entry validation
# ---------------------------------------------------------------------------

class TestValidateEntry:
    def test_valid_entry(self):
        e = validate_entry(ACCT, ARN, "ext-secret-123")
        assert e.account_id == ACCT
        assert e.role_arn == ARN
        assert e.external_id == "ext-secret-123"
        assert e.role_name == "QuotaWarden-Direct-Collector"

    def test_path_style_role_name(self):
        arn = f"arn:aws:iam::{ACCT}:role/team/QuotaWarden-Direct-Collector"
        assert validate_entry(ACCT, arn, "x").role_name == "QuotaWarden-Direct-Collector"

    def test_missing_external_id_fails(self):
        with pytest.raises(DirectRoleMappingError):
            validate_entry(ACCT, ARN, None)

    def test_empty_external_id_fails(self):
        with pytest.raises(DirectRoleMappingError):
            validate_entry(ACCT, ARN, "  ")

    def test_missing_role_arn_fails(self):
        with pytest.raises(DirectRoleMappingError):
            validate_entry(ACCT, "", "x")

    def test_bad_role_name_prefix_fails(self):
        with pytest.raises(DirectRoleMappingError):
            validate_entry(ACCT, f"arn:aws:iam::{ACCT}:role/SomeOtherRole", "x")

    def test_role_arn_account_mismatch_fails(self):
        with pytest.raises(DirectRoleMappingError):
            validate_entry(ACCT, "arn:aws:iam::999999999999:role/QuotaWarden-Direct-X", "x")

    def test_bad_account_id_fails(self):
        with pytest.raises(DirectRoleMappingError):
            validate_entry("12345", ARN, "x")

    def test_custom_prefix_enforced(self):
        # A role that starts with the default prefix should FAIL a stricter one.
        with pytest.raises(DirectRoleMappingError):
            validate_entry(ACCT, ARN, "x", "QuotaWarden-Direct-Prod-")

    def test_one_of_several_prefixes_is_enough(self):
        assert validate_entry(ACCT, ARN, "x", "Other-,QuotaWarden-Direct-").role_name


# ---------------------------------------------------------------------------
# Orchestrator seam (the account registry is backed by GOOD)
# ---------------------------------------------------------------------------

@pytest.fixture
def registry(monkeypatch):
    def use(mapping=GOOD, statuses=None):
        return patch_registry(monkeypatch, mapping, statuses)
    use()
    return use


def _orch(cfg):
    from app.services.quotawarden_orchestrator import QuotaWardenOrchestrator
    M = MagicMock
    return QuotaWardenOrchestrator(
        db_client=M(), config=cfg,
        health_event_collector=M(), happy_path_processor=M(),
        unhappy_path_processor=M(), support_level_detector=M(),
    )


class _Cfg:
    AWS_REGION = "us-east-1"
    DIRECT_ROLE_NAME_PREFIX = "QuotaWarden-Direct-"
    DIRECT_ROLE_SESSION_NAME = "quotawarden-direct"


def _creds():
    return {"Credentials": {"AccessKeyId": "A", "SecretAccessKey": "S", "SessionToken": "T"}}


def _denied():
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "AssumeRole")


class TestOrchestratorSeam:
    def test_direct_branch_uses_assume_role_with_external_id(self, registry):
        o = _orch(_Cfg)
        with patch("app.services.quotawarden_orchestrator.boto3") as mb:
            sts = MagicMock()
            mb.client.return_value = sts
            sts.assume_role.return_value = _creds()
            mb.Session.return_value = "DIRECT"
            out = o._get_assumed_session(ACCT)
            assert out == "DIRECT"
            kw = sts.assume_role.call_args.kwargs
            assert kw["RoleArn"] == GOOD[ACCT]["role_arn"]
            assert kw["ExternalId"] == "ext-secret-123"
            assert kw["RoleSessionName"] == "quotawarden-direct"

    @pytest.mark.parametrize("status", ["missing", "paused", "removed"])
    def test_not_active_account_is_refused_before_sts(self, registry, status):
        if status != "missing":
            registry(statuses={ACCT: status})
        account = "999999999999" if status == "missing" else ACCT
        o = _orch(_Cfg)
        with patch("app.services.quotawarden_orchestrator.boto3") as mb:
            with pytest.raises(ValueError, match="registry"):
                o._get_assumed_session(account)
            sts_calls = [c for c in mb.client.call_args_list if c.args and c.args[0] == "sts"]
            assert sts_calls == []

    def test_empty_registry_refuses_every_account(self, registry):
        registry({})
        o = _orch(_Cfg)
        with pytest.raises(ValueError, match="not registered"):
            o._get_assumed_session(ACCT)

    def test_rotation_falls_back_to_previous_external_id_after_access_denied(self, registry, caplog):
        registry({ACCT: {**GOOD[ACCT], "external_id": "ext-new-456",
                         "external_id_prev": "ext-secret-123"}})
        o = _orch(_Cfg)
        with patch("app.services.quotawarden_orchestrator.boto3") as mb:
            sts = MagicMock()
            mb.client.return_value = sts
            sts.assume_role.side_effect = [_denied(), _creds()]
            o._assume_direct_session(ACCT)
        used = [c.kwargs["ExternalId"] for c in sts.assume_role.call_args_list]
        assert used == ["ext-new-456", "ext-secret-123"]
        assert f"QW_EXTERNAL_ID_FALLBACK account={ACCT}" in caplog.text
        assert "ext-secret-123" not in caplog.text and "ext-new-456" not in caplog.text

    def test_no_fallback_without_previous_or_for_other_errors(self, registry):
        from botocore.exceptions import ClientError
        o = _orch(_Cfg)
        with patch("app.services.quotawarden_orchestrator.boto3") as mb:
            sts = MagicMock()
            mb.client.return_value = sts
            sts.assume_role.side_effect = _denied()
            with pytest.raises(ClientError):
                o._assume_direct_session(ACCT)
            assert sts.assume_role.call_count == 1
        registry({ACCT: {**GOOD[ACCT], "external_id_prev": "ext-old"}})
        throttled = ClientError({"Error": {"Code": "Throttling", "Message": "x"}}, "AssumeRole")
        with patch("app.services.quotawarden_orchestrator.boto3") as mb:
            sts = MagicMock()
            mb.client.return_value = sts
            sts.assume_role.side_effect = throttled
            with pytest.raises(ClientError):
                o._assume_direct_session(ACCT)
            assert sts.assume_role.call_count == 1

    def test_kms_decrypt_failure_refuses_the_account(self, monkeypatch):
        """Real registry read: a ciphertext that can't be decrypted closes the account."""
        from app.services import quotawarden_orchestrator as qo
        o = _orch(_Cfg)
        o._db_client.get_item.return_value = {
            "account_id": ACCT, "status": "active",
            "role_arn": GOOD[ACCT]["role_arn"], "external_id_ct": "AAAA"}
        kms = MagicMock()
        kms.decrypt.side_effect = RuntimeError("AccessDeniedException")
        monkeypatch.setattr(qo, "_kms_client", lambda region: kms)
        with patch.object(qo.boto3, "client") as client:
            with pytest.raises(ValueError, match="Could not decrypt"):
                o._assume_direct_session(ACCT)
            client.assert_not_called()


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

def dispatcher_db(region_rows, account_rows=()):
    """MagicMock db: RegionConfig/AccountConfig projected scans and per-account queries.

    *region_rows*: {account_id: [region rows]} or an exception (read failure).
    Claims always succeed.
    """
    db = MagicMock()
    def scan_projected(table, projection, filter_expression=None):
        if table == "QuotaWardenRegionConfig":
            if isinstance(region_rows, Exception):
                raise region_rows
            return [dict(r, account_id=a) for a, rows in region_rows.items() for r in rows]
        return list(account_rows)
    def query(table, key_condition, **kw):
        account_id = key_condition.get_expression()["values"][1]
        if isinstance(region_rows, Exception):
            raise region_rows
        return [dict(r, account_id=account_id) for r in region_rows.get(account_id, [])]
    db.scan_projected.side_effect = scan_projected
    db.query.side_effect = query
    db.update_item_conditional.return_value = True
    return db


def sent_bodies(d):
    return [
        json.loads(e["MessageBody"])
        for call in d._sqs_client.send_message_batch.call_args_list
        for e in call.kwargs["Entries"]
    ]


class TestDispatcherCredentialSource:
    def test_only_registered_accounts_and_source_tagging(self, registry):
        from app.services.quota_dispatcher import QuotaDispatcher
        OTHER = "999999999999"
        class Cfg:
            AWS_REGION = "us-east-1"
            REGION_ALLOWLIST = frozenset({"us-east-1"})
            DIRECT_ROLE_NAME_PREFIX = "QuotaWarden-Direct-"
        enabled = [{"region": "us-east-1", "am_status": "enabled"}]
        db = dispatcher_db({ACCT: enabled, OTHER: enabled})
        d = QuotaDispatcher(sqs_queue_url="https://sqs/q", db_client=db, config=Cfg)
        d._sqs_client = MagicMock()
        d._sqs_client.send_message_batch.return_value = {
            "Successful": [{"Id": "a"}], "Failed": []}
        res = d.dispatch_all_accounts(source="test")
        assert res.jobs_dispatched == 1
        by_acct = {b["account_id"]: b for b in sent_bodies(d)}
        assert set(by_acct) == {ACCT}
        assert by_acct[ACCT]["credential_source"] == "direct"

    def test_paused_account_is_not_dispatched(self, registry):
        from app.services.quota_dispatcher import QuotaDispatcher
        registry(statuses={ACCT: "paused"})
        class Cfg:
            AWS_REGION = "us-east-1"
            REGION_ALLOWLIST = frozenset({"us-east-1"})
        db = dispatcher_db({ACCT: [{"region": "us-east-1", "am_status": "enabled"}]})
        d = QuotaDispatcher(sqs_queue_url="https://sqs/q", db_client=db, config=Cfg)
        d._sqs_client = MagicMock()
        assert d.dispatch_all_accounts(source="test").jobs_dispatched == 0
        d._sqs_client.send_message_batch.assert_not_called()


# ---------------------------------------------------------------------------
# Discovery tagging
# ---------------------------------------------------------------------------

class TestDiscoveryTagging:
    def test_direct_account_tagged_and_external_id_not_persisted(self, registry):
        o = _orch(_Cfg)
        o._db_client.get_item.return_value = None
        updates: dict[str, dict] = {}
        o._update_account_config = lambda aid, **f: updates.setdefault(aid, {}).update(f)
        ids = o.discover_accounts()
        assert ACCT in ids
        rec = updates[ACCT]
        assert rec["credential_source"] == "direct"
        assert rec["direct_role_arn"] == GOOD[ACCT]["role_arn"]
        assert rec["direct_since"]
        assert "external_id" not in rec

    def test_invalid_registry_item_is_not_discovered(self, registry):
        registry({ACCT: {"role_arn": "arn:aws:iam::999999999999:role/QuotaWarden-Direct-X",
                         "external_id": "x"}})
        o = _orch(_Cfg)
        o._db_client.get_item.return_value = None
        o._update_account_config = MagicMock()
        assert o.discover_accounts() == []
        assert o._direct_entries == {}

    def test_paused_account_is_not_discovered(self, registry):
        registry(statuses={ACCT: "paused"})
        o = _orch(_Cfg)
        o._update_account_config = MagicMock()
        assert o.discover_accounts() == []

    def test_registry_read_failure_fails_the_discovery(self, monkeypatch):
        from app import direct_accounts

        def boom(db, status="active"):
            raise RuntimeError("dynamodb unavailable")
        monkeypatch.setattr(direct_accounts, "list_public", boom)
        o = _orch(_Cfg)
        summary = o.run_collection_cycle()
        assert summary["discovery_succeeded"] is False


# ---------------------------------------------------------------------------
# Dispatcher: stale/orphaned account no longer wedges the batch
# ---------------------------------------------------------------------------

class TestDispatcherStaleAccountSkip:
    """A registered account the orchestrator never processed (0 RegionConfig
    rows) must be skipped, not fail-close the whole batch.
    """
    @pytest.fixture(autouse=True)
    def _mp(self, monkeypatch):
        self._monkeypatch = monkeypatch

    ENABLED = [{"region": "us-east-1", "am_status": "enabled"}]

    def _dispatcher(self, db, extra_accounts=()):
        from app.services.quota_dispatcher import QuotaDispatcher
        direct_map = dict(GOOD)
        for a in extra_accounts:
            direct_map[a] = {
                "role_arn": f"arn:aws:iam::{a}:role/QuotaWarden-Direct-Collector",
                "external_id": "ext-secret-456",
            }
        patch_registry(self._monkeypatch, direct_map)
        class Cfg:
            AWS_REGION = "us-east-1"
            REGION_ALLOWLIST = frozenset({"us-east-1"})
            DIRECT_ROLE_NAME_PREFIX = "QuotaWarden-Direct-"
        d = QuotaDispatcher(sqs_queue_url="https://sqs/q", db_client=db, config=Cfg)
        d._sqs_client = MagicMock()
        d._sqs_client.send_message_batch.return_value = {
            "Successful": [{"Id": "a"}], "Failed": []}
        return d

    def test_empty_region_allowlist_dispatches_nothing(self):
        """Empty region allowlist is fail-closed."""
        db = dispatcher_db({ACCT: self.ENABLED})
        d = self._dispatcher(db)
        d._config.REGION_ALLOWLIST = frozenset()
        res = d.dispatch_all_accounts(source="test")
        assert res.jobs_dispatched == 0
        d._sqs_client.send_message_batch.assert_not_called()

    def test_unregistered_rows_are_never_dispatched(self):
        """Region rows of an account outside the registry
        (e.g. a removed account) are ignored."""
        db = dispatcher_db({ACCT: self.ENABLED, "666677778888": self.ENABLED})
        d = self._dispatcher(db)
        res = d.dispatch_all_accounts(source="test")
        assert res.jobs_dispatched == 1
        assert {b["account_id"] for b in sent_bodies(d)} == {ACCT}

    def test_zero_region_rows_account_is_skipped_not_fatal(self):
        orphan = "666677778888"
        db = dispatcher_db({ACCT: self.ENABLED})
        d = self._dispatcher(db, extra_accounts=(orphan,))
        res = d.dispatch_all_accounts(source="test")
        assert res.jobs_dispatched == 1
        assert {b["account_id"] for b in sent_bodies(d)} == {ACCT}

    def test_rows_present_but_none_collectible_still_fails_closed(self):
        """An account with region rows but no collectible region, and nothing
        else to dispatch, is still a hard error."""
        db = dispatcher_db({ACCT: [{"region": "us-east-1", "am_status": "error"}] * 3})
        d = self._dispatcher(db)
        with pytest.raises(RuntimeError, match="incomplete region configuration"):
            d.dispatch_all_accounts(source="test")

    def test_region_read_error_still_fails_closed(self):
        """A RegionConfig read failure remains a hard error (transient infra)."""
        db = dispatcher_db(RuntimeError("dynamo unavailable"))
        d = self._dispatcher(db)
        with pytest.raises(RuntimeError, match="incomplete region configuration"):
            d.dispatch_all_accounts(source="test")
