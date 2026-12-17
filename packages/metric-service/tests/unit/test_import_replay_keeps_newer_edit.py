# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A replayed import chunk must not overwrite a metric edited after the chunk's first apply.

The worker applies a planned UPDATE (import_worker._apply_offset_plan) before finalize_job_offset. If the worker dies
or loses its lease after the apply, SQS redelivers and the stored plan is applied again. An API UpdateMetric may
change the metric between the two applies. The plan records the digest of the metric it read, and a guarded UPDATE
writes only while the stored metric still has it, or already is the planned definition.
"""

from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import MagicMock

import pytest
from coa_metrics.api.import_job_store import MetricDisposition
from coa_metrics.api.import_plan_payload import (
    OffsetPlanPayload,
    PlannedMetric,
    canonical_plan_payload_bytes,
    parse_plan_payload,
)
from coa_metrics.api.import_worker import _apply_offset_plan, _build_offset_plan
from coa_metrics.neptune_client import MetricDefinition, MetricDialect, MetricNeptuneClient
from coa_metrics.osi_parser import parse_osi_yaml

from . import golden_compat as gc
from . import h2_recorder as h2
from .test_one_name_one_store import _UNRESTRICTED, _create_body, _osi_file_naming

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]


def test_replayed_update_chunk_keeps_an_api_edit_made_after_the_first_apply() -> None:
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        document = parse_osi_yaml(_osi_file_naming("total_revenue")).document
        assert document is not None
        plan = _build_offset_plan(gc.NAMESPACE, 0, document.metrics, document, MetricNeptuneClient(), _UNRESTRICTED)
        assert plan.entries[0].disposition == MetricDisposition.UPDATE, plan.entries[0]
        # worker 1 applies the plan, then dies before finalize_job_offset (in _process_chunk)
        _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")
        # a user edits the metric through the API
        edited = {**_create_body("total_revenue"), "description": "edited by a user after the import"}
        assert h2._send("PUT", h2.METRIC, edited, name="total_revenue")["status"] == 200
        # SQS redelivers; the lease has expired; worker 2 applies the same stored plan
        _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")
        stored = MetricNeptuneClient().get_metric(gc.NAMESPACE, "total_revenue")
    assert stored is not None
    assert stored.description == "edited by a user after the import", (
        f"the replay overwrote the newer user edit with the stale plan: description={stored.description!r}"
    )


def _plan_and_apply_once() -> tuple[OffsetPlanPayload, tuple[int, int, list[str], list[str]]]:
    document = parse_osi_yaml(_osi_file_naming("total_revenue")).document
    assert document is not None
    plan = _build_offset_plan(gc.NAMESPACE, 0, document.metrics, document, MetricNeptuneClient(), _UNRESTRICTED)
    assert plan.entries[0].disposition == MetricDisposition.UPDATE, plan.entries[0]
    return plan, _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")


def test_a_guarded_update_is_written_on_its_first_apply_and_a_plain_replay_changes_nothing() -> None:
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        plan, first = _plan_and_apply_once()
        assert plan.entries[0].expected_digest is not None
        assert first[:3] == (0, 1, [])
        replay = _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")
    assert replay[:3] == (0, 1, [])  # the same accounting as the first apply


def test_a_replay_that_finds_an_edit_leaves_it_and_names_the_metric() -> None:
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        plan, _ = _plan_and_apply_once()
        edited = {**_create_body("total_revenue"), "description": "edited by a user after the import"}
        assert h2._send("PUT", h2.METRIC, edited, name="total_revenue")["status"] == 200
        replay = _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")
    assert replay[1] == 0
    assert len(replay[2]) == 1 and "total_revenue" in replay[2][0]
    assert "changed or deleted by another writer" in replay[2][0]


def test_a_replay_does_not_bring_back_a_metric_deleted_after_the_first_apply() -> None:
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        MetricNeptuneClient().create_metric(
            gc.NAMESPACE,
            replace(
                _planned_definition(), name="raw_gone", data_source_id="ds-warehouse-prod", source_table="public.orders"
            ),
        )
        document = parse_osi_yaml(_osi_file_naming("raw_gone")).document
        assert document is not None
        plan = _build_offset_plan(gc.NAMESPACE, 0, document.metrics, document, MetricNeptuneClient(), _UNRESTRICTED)
        assert plan.entries[0].disposition == MetricDisposition.UPDATE
        assert plan.entries[0].expected_digest is not None
        assert _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")[:3] == (0, 1, [])
        assert MetricNeptuneClient().delete_metric(gc.NAMESPACE, "raw_gone")
        replay = _apply_offset_plan(gc.NAMESPACE, plan, MetricNeptuneClient(), job_id="job-1")
        stored = MetricNeptuneClient().get_metric(gc.NAMESPACE, "raw_gone")
    assert stored is None
    assert replay[1] == 0 and len(replay[2]) == 1


def test_a_plan_without_a_digest_is_applied_as_before_whatever_is_stored() -> None:
    """A plan written before v5 (no ``expectedDigest``) writes unchecked, byte for byte as it did."""
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        plan, _ = _plan_and_apply_once()
        old = parse_plan_payload(
            canonical_plan_payload_bytes(
                OffsetPlanPayload(offset=0, entries=tuple(replace(e, expected_digest=None) for e in plan.entries))
            )
        )
        edited = {**_create_body("total_revenue"), "description": "edited by a user after the import"}
        assert h2._send("PUT", h2.METRIC, edited, name="total_revenue")["status"] == 200
        replay = _apply_offset_plan(gc.NAMESPACE, old, MetricNeptuneClient(), job_id="job-1")
        stored = MetricNeptuneClient().get_metric(gc.NAMESPACE, "total_revenue")
    assert replay[:3] == (0, 1, [])
    assert stored is not None and stored.description != "edited by a user after the import"


def test_a_plan_without_digests_keeps_its_old_schema_version_and_a_digest_makes_it_v5() -> None:
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        document = parse_osi_yaml(_osi_file_naming("total_revenue")).document
        assert document is not None
        plan = _build_offset_plan(gc.NAMESPACE, 0, document.metrics, document, MetricNeptuneClient(), _UNRESTRICTED)
    guarded = json.loads(canonical_plan_payload_bytes(plan))
    assert guarded["schemaVersion"] == 5
    assert all("expectedDigest" in entry for entry in guarded["entries"])
    unguarded = OffsetPlanPayload(offset=0, entries=tuple(replace(e, expected_digest=None) for e in plan.entries))
    plain = json.loads(canonical_plan_payload_bytes(unguarded))
    assert plain["schemaVersion"] in (2, 3, 4)
    assert all("expectedDigest" not in entry for entry in plain["entries"])
    assert parse_plan_payload(canonical_plan_payload_bytes(unguarded)) == unguarded
    assert parse_plan_payload(canonical_plan_payload_bytes(plan)) == plan


def test_a_plan_entry_refuses_a_digest_that_is_not_an_update_or_not_a_digest() -> None:
    definition = _planned_definition()
    with pytest.raises(ValueError, match="only an UPDATE"):
        PlannedMetric(0, definition.name, MetricDisposition.CREATE, definition, expected_digest="0" * 64)
    with pytest.raises(ValueError, match="64 lowercase hex"):
        PlannedMetric(0, definition.name, MetricDisposition.UPDATE, definition, warning="w", expected_digest="xyz")


def test_a_v4_entry_with_a_digest_key_is_refused() -> None:
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        plan, _ = _plan_and_apply_once()
    raw = json.loads(canonical_plan_payload_bytes(plan))
    raw["schemaVersion"] = 4
    with pytest.raises(ValueError, match="must contain exactly"):
        parse_plan_payload(json.dumps(raw).encode())


def test_a_name_written_twice_in_one_chunk_is_not_guarded() -> None:
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        document = parse_osi_yaml(_osi_file_naming("total_revenue")).document
        assert document is not None
        doubled = [document.metrics[0], document.metrics[0]]
        plan = _build_offset_plan(gc.NAMESPACE, 0, doubled, document, MetricNeptuneClient(), _UNRESTRICTED)
    assert [e.expected_digest for e in plan.entries] == [None, None]


def _planned_definition() -> MetricDefinition:
    return MetricDefinition(
        name="m",
        description="d",
        expression_dialects=[MetricDialect(dialect="trino", expression="SELECT 1")],
        data_source_id="s",
        source_table="t",
    )


def test_a_stored_metric_has_the_digest_of_the_definition_written() -> None:
    """The store drops an empty optional text and a non-IRI concept, so the digest is taken over what it keeps."""
    from coa_metrics.api.import_plan_payload import definition_digest

    written = replace(
        _planned_definition(),
        data_source_id="ds-warehouse-prod",
        source_table="public.orders",
        unit="",
        return_type="",
        defined_by="",
        effective_from="2026-12-13",
        ontology_concepts=["urn:b", "Plain name", "urn:a"],
    )
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        MetricNeptuneClient().create_metric(gc.NAMESPACE, written)
        stored = MetricNeptuneClient().get_metric(gc.NAMESPACE, written.name)
    assert stored is not None
    assert stored.unit is None and stored.ontology_concepts != written.ontology_concepts  # the store changed it
    assert definition_digest(stored) == definition_digest(written)


def test_a_stored_v2_plan_reads_without_a_digest_and_writes_back_the_same_bytes() -> None:
    from pathlib import Path

    raw = (Path(__file__).parent / "fixtures" / "import_plan_v2_pre_label.json").read_bytes().strip()
    plan = parse_plan_payload(raw)
    assert all(entry.expected_digest is None for entry in plan.entries)
    assert canonical_plan_payload_bytes(plan) == raw


def test_a_stored_metric_that_cannot_be_digested_leaves_the_plan_entry_unguarded_and_refuses_a_guarded_write() -> None:
    from coa_metrics.api import import_worker

    unreadable = replace(_planned_definition(), label="\u0000")  # a stored label the plan rules refuse
    assert import_worker._digest_or_none(unreadable) is None  # plan time: no digest, so the UPDATE is unguarded
    assert import_worker._digest_or_none(None) is None
    with h2.built("sql-metrics-mixed"), h2._caller(None):
        plan, _ = _plan_and_apply_once()
        guarded = plan.entries[0]
        neptune = MagicMock()
        neptune.get_metric.return_value = unreadable
        writer = MagicMock()
        writer.governed.return_value = None
        # apply time: a stored metric that cannot be digested is not the plan's read, so it is not written over
        assert (
            import_worker._converge(gc.NAMESPACE, guarded.definition, neptune, None, writer, guarded.expected_digest)
            is False
        )
    neptune.update_metric.assert_not_called()


def test_a_v5_plan_entry_for_a_fragment_metric_round_trips() -> None:
    from .test_osi_fragment_roundtrip import _fragment_metric

    definition = _fragment_metric()
    entry = PlannedMetric(
        0, definition.name, MetricDisposition.UPDATE, definition, warning="w", expected_digest="a" * 64
    )
    plan = OffsetPlanPayload(offset=0, entries=(entry,))
    raw = canonical_plan_payload_bytes(plan)
    assert json.loads(raw)["schemaVersion"] == 5
    assert parse_plan_payload(raw) == plan
