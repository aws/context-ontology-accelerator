# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""MetricWriter.write_all writes several metrics as one write: every one of them, or none."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from coa_common.fragment_contract import FragmentSpec, MetricMeasure
from coa_metrics.api.metric_writer import MetricWriter
from coa_metrics.governed_store import NeptuneEnvelopeStore
from coa_metrics.neptune_client import MetricDefinition, MetricNeptuneClient

from . import golden_compat as gc
from . import h2_recorder as h2

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

RAW = replace(h2.HOUSEHOLD_TOTAL, name="household_count", defined_by=None)
FRAGMENT = MetricDefinition(
    name="household_spend",
    description="Spend per household",
    expression_dialects=[],
    data_source_id=gc.SQL_SOURCE["sourceId"],
    source_table="households",
    fragment=FragmentSpec(member_key="h.household_id", measures=[MetricMeasure("spend", "sum", column="h.amount")]),
)


def _stored() -> tuple[str, list[str]]:
    return repr(NeptuneEnvelopeStore([h2.NS]).snapshot()), sorted(h2._legacy_names())


def _documents() -> dict[str, Any]:
    """Each governed metric's document by name, its id left out."""
    store = NeptuneEnvelopeStore([h2.NS])
    stored = [store.get((h2.NS, "metric", key)) for key in store.keys(h2.NS, "metric")]
    return {s.document["name"]: {k: v for k, v in s.document.items() if k != "metricId"} for s in stored}


def test_a_refused_metric_writes_none_of_the_batch() -> None:
    with h2.built("sql-metrics-mixed"):
        before = _stored()
        refused = MetricWriter(h2.NS).write_all([RAW, FRAGMENT, replace(RAW, name="total_revenue")], "importer")
        after = _stored()
    assert [(index, err.code) for index, err in refused] == [(2, "duplicate_name")]
    assert after == before


def test_a_metric_store_name_refuses_the_batch_and_writes_none() -> None:
    """The store refuses a name a metric main wrote holds when it writes; nothing of the batch is stored then."""
    with h2.built("sql-demo-mixed"):
        before = _stored()
        refused = MetricWriter(h2.NS).write_all([FRAGMENT, replace(RAW, name="household_total")], "importer")
        after = _stored()
    assert [(index, err.code) for index, err in refused] == [(1, "duplicate_name")]
    assert after == before


def test_a_batch_stores_what_one_create_per_metric_stores() -> None:
    with h2.built("sql-metrics-mixed"):
        assert MetricWriter(h2.NS).write_all([RAW, FRAGMENT], "importer") == []
        batch = _documents(), MetricNeptuneClient().get_metric(h2.NS, RAW.name)
    with h2.built("sql-metrics-mixed"):
        for metric in (RAW, FRAGMENT):
            MetricWriter(h2.NS).create(metric, "importer")
        single = _documents(), MetricNeptuneClient().get_metric(h2.NS, RAW.name)
    assert batch == single
    assert batch[1] is not None and batch[1].expression_dialects == RAW.expression_dialects
    assert {RAW.name, FRAGMENT.name} <= set(batch[0])


def test_a_writer_on_an_import_s_catalog_writes_inside_its_write() -> None:
    """``within`` writes on the caller's catalog: a refusal of the caller's write after it stores none of it."""
    with h2.built("sql-metrics-mixed"):
        before = _stored()
        catalog = MetricWriter(h2.NS).catalog

        def change() -> None:
            assert MetricWriter.within(catalog, h2.NS).write_all([RAW, FRAGMENT], "importer") == []
            raise RuntimeError("the import's own write failed")

        with pytest.raises(RuntimeError):
            catalog.atomically(change)
        after = _stored()
    assert after == before
