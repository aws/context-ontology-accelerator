# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the cross-source detection orchestrator."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import boto3
import pytest
from coa_common.dao import DynamoDBDAO
from coa_common.domain_models import Column, EnrichmentSource, ForeignKey, ReviewStatus, Table
from coa_sources.database.enrichment import cross_source_orchestrator as orch
from moto import mock_aws


def _table(name: str, ds: str, columns: list[str]) -> Table:
    return Table(
        name=name, database="db", data_source_id=ds, columns=[Column(name=c, data_type="INTEGER") for c in columns]
    )


def _fk(**kw) -> ForeignKey:
    base = {
        "column": "customer_id",
        "target_table": "customers",
        "target_column": "id",
        "source": EnrichmentSource.AI_INFERRED,
        "confidence": 0.9,
        "review_status": ReviewStatus.PENDING_REVIEW,
        "target_datasource_id": "DS#2",
    }
    return ForeignKey(**{**base, **kw})


class TestRunCrossSourceInference:
    def test_fewer_than_two_sources_is_noop(self):
        read = MagicMock()
        write = MagicMock()
        result = orch.run_cross_source_inference(
            datasource_ids=["DS#1"], read_tables=read, write_tables=write, client=MagicMock(), emitter=MagicMock()
        )
        assert result == {"sources": 1, "relationships_written": 0, "tables_updated": 0}
        read.assert_not_called()
        write.assert_not_called()

    def test_reads_all_sources_and_writes_only_changed(self, monkeypatch):
        import copy

        xref = _table("account_xref", "DS#1", ["customer_id", "account_id"])
        customers = _table("customers", "DS#2", ["id", "name"])
        tables_by_ds = {"DS#1": [xref], "DS#2": [customers]}

        # Stub the (LLM) inference to return one cross-source candidate; apply runs
        # for real, so we exercise the union-read -> apply -> changed-only-write wiring.
        monkeypatch.setattr(
            orch,
            "infer_cross_source_relationships",
            lambda tables, client, emitter, **kw: [
                {
                    "source_table": "ds1.account_xref",
                    "column": "customer_id",
                    "target_table": "ds2.customers",
                    "target_column": "id",
                    "confidence": 0.9,
                    "rationale": "xref.customer_id -> customers.id",
                }
            ],
        )
        written: list[list[Table]] = []
        result = orch.run_cross_source_inference(
            datasource_ids=["DS#1", "DS#2"],
            read_tables=lambda ds: copy.deepcopy(tables_by_ds[ds]),
            write_tables=lambda changed: written.append(changed),
            client=MagicMock(),
            emitter=MagicMock(),
        )
        assert result["relationships_written"] == 1
        assert result["tables_updated"] == 1
        # Only the child table (which gained the FK) is written back — not customers.
        assert len(written) == 1 and len(written[0]) == 1 and written[0][0].table_id == xref.table_id
        assert written[0][0].foreign_keys[0].target_datasource_id == "DS#2"

    def test_concurrent_restore_between_read_and_write_is_not_overwritten(self, monkeypatch):
        import copy

        xref = _table("account_xref", "DS#1", ["customer_id", "account_id"])
        xref.business_metadata.description = "enriched"
        customers = _table("customers", "DS#2", ["id", "name"])
        store = {"DS#1": [xref], "DS#2": [customers]}
        candidate = {
            "source_table": "ds1.account_xref",
            "column": "customer_id",
            "target_table": "ds2.customers",
            "target_column": "id",
            "confidence": 0.9,
            "rationale": "x",
        }

        def infer_then_restore(tables, client, emitter, **kw):
            store["DS#1"] = [_table("account_xref", "DS#1", ["customer_id", "account_id"])]  # reject restores backup
            return [candidate]

        monkeypatch.setattr(orch, "infer_cross_source_relationships", infer_then_restore)

        def write(changed):
            store["DS#1"] = changed + [t for t in store["DS#1"] if t.table_id not in {c.table_id for c in changed}]

        result = orch.run_cross_source_inference(
            datasource_ids=["DS#1", "DS#2"],
            read_tables=lambda ds: copy.deepcopy(store[ds]),
            write_tables=write,
            client=MagicMock(),
            emitter=MagicMock(),
        )
        assert result["relationships_written"] == 0 and result["tables_updated"] == 0
        # The restored table (changed since the pass read it) must survive untouched.
        assert store["DS#1"][0].business_metadata.description == ""
        assert store["DS#1"][0].foreign_keys == []

    def test_unchanged_table_gets_only_new_fks_on_fresh_copy(self, monkeypatch):
        import copy

        xref = _table("account_xref", "DS#1", ["customer_id", "account_id"])
        customers = _table("customers", "DS#2", ["id", "name"])
        store = {"DS#1": [xref], "DS#2": [customers]}
        monkeypatch.setattr(
            orch,
            "infer_cross_source_relationships",
            lambda tables, client, emitter, **kw: [
                {
                    "source_table": "ds1.account_xref",
                    "column": "customer_id",
                    "target_table": "ds2.customers",
                    "target_column": "id",
                    "confidence": 0.9,
                    "rationale": "x",
                }
            ],
        )
        written: list[list[Table]] = []
        result = orch.run_cross_source_inference(
            datasource_ids=["DS#1", "DS#2"],
            read_tables=lambda ds: copy.deepcopy(store[ds]),
            write_tables=written.append,
            client=MagicMock(),
            emitter=MagicMock(),
        )
        assert written[0][0] is not xref  # the re-read copy, not the in-memory object
        assert len(written[0][0].foreign_keys) == 1
        assert result["relationships_written"] == 1 and result["tables_updated"] == 1

    @pytest.mark.parametrize(
        ("concurrent_fk", "expected_fks", "expected_written"),
        [
            pytest.param(
                _fk(source=EnrichmentSource.STEWARD_SPECIFIED, target_table="other", target_datasource_id="DS#9"),
                [("STEWARD_SPECIFIED", "other")],
                0,
                id="steward-fk-on-same-column",
            ),
            pytest.param(
                _fk(review_status=ReviewStatus.REJECTED, confidence=0.3),
                [("AI_INFERRED", "customers")],
                0,
                id="equivalent-rejected-fk",
            ),
            pytest.param(
                _fk(),
                [("AI_INFERRED", "customers")],
                0,
                id="identical-fk-written-concurrently",
            ),
            pytest.param(None, [("AI_INFERRED", "customers")], 1, id="fk-deleted-concurrently"),
            pytest.param(
                _fk(column="account_id", confidence=0.1),
                [("AI_INFERRED", "customers"), ("AI_INFERRED", "customers")],
                1,
                id="other-fk-edited-concurrently",
            ),
        ],
    )
    def test_fk_level_changes_between_read_and_write(self, monkeypatch, concurrent_fk, expected_fks, expected_written):
        import copy

        xref = _table("account_xref", "DS#1", ["customer_id", "account_id"])
        base = _fk(column="account_id", confidence=0.9)
        xref.foreign_keys = [base]
        store = {"DS#1": [xref], "DS#2": [_table("customers", "DS#2", ["id", "name"])]}
        cand = {
            "source_table": "ds1.account_xref",
            "column": "customer_id",
            "target_table": "ds2.customers",
            "target_column": "id",
            "confidence": 0.9,
            "rationale": "x",
        }

        def infer_then_mutate(tables, client, emitter, **kw):
            fresh = copy.deepcopy(xref)
            if concurrent_fk is None:  # steward deleted the unrelated FK
                fresh.foreign_keys = []
            elif concurrent_fk.column == "account_id":  # steward edited the unrelated FK
                fresh.foreign_keys = [concurrent_fk]
            else:
                fresh.foreign_keys.append(concurrent_fk)
            store["DS#1"] = [fresh]
            return [cand]

        monkeypatch.setattr(orch, "infer_cross_source_relationships", infer_then_mutate)
        written: list[list[Table]] = []
        result = orch.run_cross_source_inference(
            datasource_ids=["DS#1", "DS#2"],
            read_tables=lambda ds: copy.deepcopy(store[ds]),
            write_tables=written.append,
            client=MagicMock(),
            emitter=MagicMock(),
        )
        assert result["relationships_written"] == expected_written
        assert result["tables_updated"] == expected_written
        if not expected_written:
            assert written == []
            return
        fks = written[0][0].foreign_keys
        pending = [f for f in fks if f.column == "customer_id" and f.review_status == ReviewStatus.PENDING_REVIEW]
        assert len(pending) == 1
        if concurrent_fk is None:
            assert [f.column for f in fks] == ["customer_id"]
        else:
            assert concurrent_fk in fks

    @pytest.mark.parametrize(
        "concurrent_fk",
        [
            (_fk(source=EnrichmentSource.STEWARD_SPECIFIED, target_table="other", target_datasource_id="DS#9")),
            (_fk(review_status=ReviewStatus.REJECTED, confidence=0.3)),
            (_fk()),
        ],
        ids=["steward", "rejected-equivalent", "identical"],
    )
    def test_concurrent_fk_survives_without_duplicate(self, monkeypatch, concurrent_fk):
        import copy

        xref = _table("account_xref", "DS#1", ["customer_id"])
        store = {"DS#1": [xref], "DS#2": [_table("customers", "DS#2", ["id"])]}
        cand = {"source_table": "ds1.account_xref", "column": "customer_id", "target_table": "ds2.customers"}

        def infer_then_mutate(tables, client, emitter, **kw):
            store["DS#1"] = [copy.deepcopy(xref)]
            store["DS#1"][0].foreign_keys = [concurrent_fk]
            return [{**cand, "target_column": "id", "confidence": 0.9}]

        monkeypatch.setattr(orch, "infer_cross_source_relationships", infer_then_mutate)
        written: list[list[Table]] = []
        result = orch.run_cross_source_inference(
            datasource_ids=["DS#1", "DS#2"],
            read_tables=lambda ds: copy.deepcopy(store[ds]),
            write_tables=written.append,
            client=MagicMock(),
            emitter=MagicMock(),
        )
        assert written == [] and result["relationships_written"] == 0
        assert store["DS#1"][0].foreign_keys == [concurrent_fk]

    def test_reread_failure_is_emitted_cached_and_counted(self, monkeypatch):
        import copy

        xref = _table("xref", "DS#1", ["a", "b"])
        xref2 = _table("xref2", "DS#1", ["a", "b"])
        customers = _table("customers", "DS#2", ["id"])
        store = {"DS#1": [xref, xref2], "DS#2": [customers]}
        reads = {"DS#1": 0}

        def read(ds):
            if ds == "DS#1":
                reads["DS#1"] += 1
                if reads["DS#1"] > 1:
                    raise RuntimeError("datazone 500")
            return copy.deepcopy(store[ds])

        cands = [
            {"source_table": f"ds1.{n}", "column": "a", "target_table": "ds2.customers", "target_column": "id"}
            for n in ("xref", "xref2")
        ]
        monkeypatch.setattr(orch, "infer_cross_source_relationships", lambda t, c, e, **kw: cands)
        emitter = MagicMock()
        write = MagicMock()
        result = orch.run_cross_source_inference(
            datasource_ids=["DS#1", "DS#2"], read_tables=read, write_tables=write, client=MagicMock(), emitter=emitter
        )
        assert reads["DS#1"] == 2  # initial read + ONE failed re-read, not one per table
        assert result["reread_skipped"] == 2 and result["tables_updated"] == 0
        assert [c.args[0] for c in emitter.emit_metric.call_args_list] == ["CrossSourceReadFailed"]
        write.assert_not_called()

    def test_no_candidates_no_write(self, monkeypatch):
        monkeypatch.setattr(orch, "infer_cross_source_relationships", lambda tables, client, emitter, **kw: [])
        write = MagicMock()
        result = orch.run_cross_source_inference(
            datasource_ids=["DS#1", "DS#2"],
            read_tables=lambda ds: [_table("t", ds, ["id"])],
            write_tables=write,
            client=MagicMock(),
            emitter=MagicMock(),
        )
        assert result["relationships_written"] == 0
        write.assert_not_called()

    def test_focus_datasource_is_threaded_to_inference(self, monkeypatch):
        # The pass bounds work to the just-enriched source, so the focus id has
        # to reach the inferrer.
        seen = {}

        def fake_infer(tables, client, emitter, **kw):
            seen.update(kw)
            return []

        monkeypatch.setattr(orch, "infer_cross_source_relationships", fake_infer)
        orch.run_cross_source_inference(
            datasource_ids=["DS#1", "DS#2"],
            read_tables=lambda ds: [_table("t", ds, ["id"])],
            write_tables=MagicMock(),
            client=MagicMock(),
            emitter=MagicMock(),
            focus_datasource_id="DS#2",
        )
        assert seen.get("focus_datasource_id") == "DS#2"


class TestEnrichedDatasourceIds:
    def test_filters_by_status_and_maps_sk_to_ds(self):
        page = SimpleNamespace(
            items=[
                {"SK": "SRC#a", "status": "APPROVED"},
                {"SK": "SRC#b", "status": "SCANNING"},  # not yet enriched -> excluded
                {"SK": "SRC#c", "status": "PENDING_REVIEW"},
            ],
            last_evaluated_key=None,
        )
        dao = MagicMock()
        dao.query.return_value = page
        ids = orch.enriched_datasource_ids("ns1", region="us-west-2", sources_table="t", dao=dao)
        assert ids == ["DS#a", "DS#c"]


class TestNamespaceLock:
    @staticmethod
    def _cond_failed():
        from botocore.exceptions import ClientError

        return ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "held"}}, "UpdateItem")

    def test_acquire_true_when_conditional_write_succeeds(self):
        dao = MagicMock()
        dao.update.return_value = None  # write went through
        assert orch._acquire_namespace_lock(dao, "ns1") is True
        kw = dao.update.call_args.kwargs
        assert "attribute_not_exists(lockedAt)" in kw["condition"] and ":stale" in kw["condition_values"]

    def test_acquire_false_on_conditional_check_failure(self):
        # Another pass holds a FRESH lock -> the condition fails -> not acquired.
        dao = MagicMock()
        dao.update.side_effect = self._cond_failed()
        assert orch._acquire_namespace_lock(dao, "ns1") is False

    def test_acquire_propagates_infrastructure_errors(self):
        # A missing table / unreachable DynamoDB is NOT contention: it must raise,
        # never be mistaken for "lock held" and silently skipped.
        from botocore.exceptions import ClientError

        dao = MagicMock()
        dao.update.side_effect = ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "no table"}}, "UpdateItem"
        )
        with pytest.raises(ClientError):
            orch._acquire_namespace_lock(dao, "ns1")

    def test_stale_lock_is_reclaimable(self, monkeypatch):
        # A holder that crashed >TTL ago: the condition `lockedAt < :stale` must be
        # satisfied by its old timestamp. Verify the acquire passes a :stale
        # threshold that a stale lock is below (and a fresh one is not).
        fixed_now = 1_000_000
        monkeypatch.setattr(orch.time, "time", lambda: fixed_now)
        dao = MagicMock()
        dao.update.return_value = None
        assert orch._acquire_namespace_lock(dao, "ns1") is True
        stale_threshold = dao.update.call_args.kwargs["condition_values"][":stale"]
        assert stale_threshold == fixed_now - orch._LOCK_TTL_S

    def test_release_failure_is_logged_not_raised(self):
        dao = MagicMock()
        dao.update.side_effect = RuntimeError("ddb down")
        orch._release_namespace_lock(dao, "ns1")  # must not raise

    def test_release_after_namespace_deletion_does_not_recreate_the_lock(self, monkeypatch):
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        key = {"PK": "NS#ns1", "SK": orch._LOCK_SK}
        with mock_aws():
            boto3.resource("dynamodb", region_name="us-east-1").create_table(
                TableName="sources",
                KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
                AttributeDefinitions=[
                    {"AttributeName": "PK", "AttributeType": "S"},
                    {"AttributeName": "SK", "AttributeType": "S"},
                ],
                BillingMode="PAY_PER_REQUEST",
            )
            dao = DynamoDBDAO("sources", region="us-east-1")
            assert orch._acquire_namespace_lock(dao, "ns1") is True

            orch._release_namespace_lock(dao, "ns1")
            assert dao.get(key)["lockedAt"] == 0, "a live lock is released in place"

            dao.delete(key)
            orch._release_namespace_lock(dao, "ns1")
            assert dao.get(key) is None, "a late release must not recreate the deleted row"

    def test_run_for_namespace_skips_when_lock_held(self, monkeypatch):
        # A pass that cannot win the lock must skip WITHOUT enumerating or reading
        # (no query, no Bedrock client build) — the holder covers the current state.
        dao = MagicMock()
        dao.update.side_effect = self._cond_failed()  # acquire fails: lock held
        monkeypatch.setattr(orch, "enriched_datasource_ids", lambda *a, **k: pytest.fail("should not enumerate"))
        result = orch.run_for_namespace(
            "ns1", "proj1", "dom1", region="us-west-2", sources_table="t", emitter=MagicMock(), dao=dao
        )
        assert result["skipped"] == "locked"
        assert result["relationships_written"] == 0
        dao.query.assert_not_called()


class TestReadWriteResilience:
    def test_one_unreadable_source_is_skipped_and_others_proceed(self, monkeypatch):
        # A single failing datasource read must not abort detection
        # for the remaining sources.
        good = {"DS#1": [_table("a", "DS#1", ["id"])], "DS#2": [_table("b", "DS#2", ["id"])]}

        def read(ds):
            if ds == "DS#3":
                raise RuntimeError("datazone 500")
            return good[ds]

        monkeypatch.setattr(orch, "infer_cross_source_relationships", lambda t, c, e, **kw: [])
        emitter = MagicMock()
        result = orch.run_cross_source_inference(
            datasource_ids=["DS#1", "DS#2", "DS#3"],
            read_tables=read,
            write_tables=MagicMock(),
            client=MagicMock(),
            emitter=emitter,
        )
        assert result["sources"] == 2  # the two readable ones
        emitted = {c.args[0] for c in emitter.emit_metric.call_args_list}
        assert "CrossSourceReadFailed" in emitted

    def test_write_failure_is_reported_not_raised(self, monkeypatch):
        import copy

        # A failed write must not raise (relationships are re-derived by the next
        # idempotent pass) but must be observable via a metric + result flag.
        xref = _table("xref", "DS#1", ["customer_id"])
        cust = _table("customers", "DS#2", ["id"])
        monkeypatch.setattr(
            orch,
            "infer_cross_source_relationships",
            lambda t, c, e, **kw: [
                {
                    "source_table": "ds1.xref",
                    "column": "customer_id",
                    "target_table": "ds2.customers",
                    "target_column": "id",
                }
            ],
        )
        emitter = MagicMock()

        def write(_changed):
            raise RuntimeError("datazone write failed")

        result = orch.run_cross_source_inference(
            datasource_ids=["DS#1", "DS#2"],
            read_tables=lambda ds: copy.deepcopy({"DS#1": [xref], "DS#2": [cust]}[ds]),
            write_tables=write,
            client=MagicMock(),
            emitter=emitter,
        )
        assert result.get("write_failed") is True
        assert result["relationships_written"] == 0
        emitted = {c.args[0] for c in emitter.emit_metric.call_args_list}
        assert "CrossSourceWriteFailed" in emitted
