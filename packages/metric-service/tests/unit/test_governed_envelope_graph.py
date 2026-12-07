# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed envelopes live in their own graph, outside every ontology graph.

The envelopes (every governed object's full document), their revisions, the catalog revision and the flush markers
are written to ``urn:coa:{ns}:governed``. Every ontology-engine read selects graphs under ``{base}/{ns}/`` (a
download names ``{base}/{ns}/{id}``), so none reaches them, for any caller. The projection Tier 1 reads (main's
metric subjects) stays in the governed-metrics ontology graph. Governed reads, writes and deletes are unchanged, and
dropping a namespace drops both graphs.
"""

from __future__ import annotations

import pytest
from coa_common.constants import governed_envelope_graph
from coa_metrics import governed_store
from coa_metrics import neptune_client as nc

from .test_governed_store import (
    _STAFF,
    FakeNeptune,
    _catalog,
    _main_metric,
    _populate,
    neptune,  # noqa: F401  (the local SPARQL engine fixture)
)

pytestmark = pytest.mark.unit

ENVELOPE_TYPES = {governed_store.GOVERNED_OBJECT, governed_store.GOVERNED_REVISION}
ENVELOPE_PREDICATES = {governed_store.ENVELOPE, governed_store.CATALOG_REVISION, governed_store.FLUSH_TOKEN}


def _graphs_holding_envelope_triples(store: FakeNeptune) -> set[str]:
    graphs = set()
    for _s, p, o, g in store.triples():
        if p in ENVELOPE_PREDICATES or (p.endswith("#type") and o in ENVELOPE_TYPES):
            graphs.add(g)
    return graphs


def test_envelopes_are_written_to_the_governed_graph_only(neptune: FakeNeptune) -> None:  # noqa: F811
    _populate(_catalog())
    assert _graphs_holding_envelope_triples(neptune) == {governed_envelope_graph("N1")}


def test_no_ontology_read_reaches_the_envelopes(neptune: FakeNeptune) -> None:  # noqa: F811
    _populate(_catalog())
    prefix = f"{nc._resolve_graph_base()}/N1/"
    assert not governed_envelope_graph("N1").startswith(prefix)
    download = neptune.triples(nc._named_graph("N1"))
    assert not {p for _, p, _, _ in download} & ENVELOPE_PREDICATES  # the governed-metrics ontology's download


def test_the_projection_main_reads_stays_in_the_ontology_graph(neptune: FakeNeptune) -> None:  # noqa: F811
    catalog = _catalog()
    nc.MetricNeptuneClient().create_metric("N1", _main_metric("orders_total"))
    document = governed_store.governed_request(_main_metric("orders_total"))
    assert governed_store.migrate_on_edit(catalog, "N1", "orders_total", document, "migration")
    assert neptune.triples(nc._named_graph("N1"), subject=nc._metric_uri("N1", "orders_total"))


def test_governed_reads_writes_and_deletes_are_unchanged(neptune: FakeNeptune) -> None:  # noqa: F811
    catalog = _catalog()
    _populate(catalog)
    catalog.create_dataset("N1", _STAFF)
    again = _catalog()
    assert sorted(d.name for d in again.datasets("N1")) == sorted(d.name for d in catalog.datasets("N1"))
    again.delete("N1", "dataset", "staff")
    assert "staff" not in [d.name for d in _catalog().datasets("N1")]


def test_dropping_a_namespace_drops_both_graphs(neptune: FakeNeptune) -> None:  # noqa: F811
    _populate(_catalog())
    nc.MetricNeptuneClient().create_metric("N1", _main_metric("orders_total"))
    nc.MetricNeptuneClient().drop_namespace_graph("N1")
    for graph in (governed_envelope_graph("N1"), nc._named_graph("N1")):
        assert neptune.triples(graph) == [], graph
