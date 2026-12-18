# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Envelopes an earlier release wrote into the ontology graph are moved to the envelope graph, once.

That release kept the envelopes, revision records, catalog revision and flush markers in the namespace's ontology
graph. The store now reads and guards them in ``urn:coa:{ns}:governed`` only, so a namespace that holds them in the
old place is moved on its first load: in one update, never half, never over a catalog the new graph already has, and
leaving main's metric subjects where they are.
"""

from __future__ import annotations

from unittest.mock import patch

import pyoxigraph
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

ENVELOPE_PREDICATES = {governed_store.ENVELOPE, governed_store.CATALOG_REVISION, governed_store.FLUSH_TOKEN}


def _as_the_earlier_release_stored_it(fake: FakeNeptune, namespace: str = "N1") -> None:
    """Put every envelope triple in the ontology graph and none in the envelope graph."""
    source, target = governed_envelope_graph(namespace), pyoxigraph.NamedNode(nc._named_graph(namespace))
    for quad in list(fake.store.quads_for_pattern(None, None, None, pyoxigraph.NamedNode(source))):
        fake.store.remove(quad)
        fake.store.add(pyoxigraph.Quad(quad.subject, quad.predicate, quad.object, target))


def _envelope_predicates(fake: FakeNeptune, graph: str) -> set[str]:
    return {p for _, p, _, _ in fake.triples(graph)} & ENVELOPE_PREDICATES


def _datasets(catalog_factory=_catalog) -> list[str]:
    return sorted(d.name for d in catalog_factory().datasets("N1"))


def test_envelopes_in_the_ontology_graph_are_read_from_the_envelope_graph(neptune: FakeNeptune) -> None:  # noqa: F811
    _populate(_catalog())
    before = _datasets()
    _as_the_earlier_release_stored_it(neptune)
    assert _envelope_predicates(neptune, governed_envelope_graph("N1")) == set()

    assert _datasets() == before  # the first load moved them, and reads what it moved

    assert _envelope_predicates(neptune, nc._named_graph("N1")) == set()
    assert governed_store.ENVELOPE in _envelope_predicates(neptune, governed_envelope_graph("N1"))


def test_a_write_after_the_move_lands_in_the_envelope_graph_and_keeps_the_moved_objects(
    neptune: FakeNeptune,  # noqa: F811
) -> None:
    _populate(_catalog())
    before = _datasets()
    _as_the_earlier_release_stored_it(neptune)

    catalog = _catalog()
    catalog.create_dataset("N1", _STAFF)

    assert _datasets() == sorted([*before, "staff"])
    assert _envelope_predicates(neptune, nc._named_graph("N1")) == set()


def test_a_moved_catalog_keeps_its_revision(neptune: FakeNeptune) -> None:  # noqa: F811
    _populate(_catalog())
    revision = _catalog().store._catalog_revisions["N1"]
    _as_the_earlier_release_stored_it(neptune)

    assert _catalog().store._catalog_revisions["N1"] == revision


def test_mains_metric_subjects_stay_in_the_ontology_graph(neptune: FakeNeptune) -> None:  # noqa: F811
    catalog = _catalog()
    nc.MetricNeptuneClient().create_metric("N1", _main_metric("orders_total"))
    document = governed_store.governed_request(_main_metric("orders_total"))
    assert governed_store.migrate_on_edit(catalog, "N1", "orders_total", document, "migration")
    _as_the_earlier_release_stored_it(neptune)

    _catalog()

    assert neptune.triples(nc._named_graph("N1"), subject=nc._metric_uri("N1", "orders_total"))
    assert [m.name for m in _catalog().metrics("N1")] == ["orders_total"]


def test_a_namespace_already_in_the_envelope_graph_is_not_moved_again(neptune: FakeNeptune) -> None:  # noqa: F811
    _populate(_catalog())
    before = len(neptune.updates)

    _catalog()

    assert len(neptune.updates) == before  # a read sends no update


def test_a_namespace_with_no_envelopes_sends_no_update(neptune: FakeNeptune) -> None:  # noqa: F811
    _catalog()

    assert neptune.updates == []


def test_the_move_never_lands_over_a_catalog_the_envelope_graph_already_has(neptune: FakeNeptune) -> None:  # noqa: F811
    """A second writer's move after the first finds nothing to do: the update's own condition is the guard."""
    _populate(_catalog())
    old_graph = pyoxigraph.NamedNode(nc._named_graph("N1"))
    stale = [
        pyoxigraph.Quad(q.subject, q.predicate, q.object, old_graph)
        for q in neptune.store.quads_for_pattern(None, None, None, pyoxigraph.NamedNode(governed_envelope_graph("N1")))
    ]
    for quad in stale:
        neptune.store.add(quad)  # a leftover copy beside the live one

    in_the_old_graph = sorted(neptune.triples(nc._named_graph("N1")))
    live = sorted(neptune.triples(governed_envelope_graph("N1")))

    governed_store.move_envelopes_to_envelope_graph("N1")

    assert sorted(neptune.triples(nc._named_graph("N1"))) == in_the_old_graph  # nothing was taken from it
    assert sorted(neptune.triples(governed_envelope_graph("N1"))) == live  # and nothing was put over the live one


def test_a_move_that_fails_is_raised_and_the_store_does_not_read_as_empty(neptune: FakeNeptune) -> None:  # noqa: F811
    _populate(_catalog())
    _as_the_earlier_release_stored_it(neptune)

    failing = patch("coa_metrics.neptune_client._sparql_update", side_effect=RuntimeError("Neptune unavailable"))
    with failing, pytest.raises(RuntimeError, match="Neptune unavailable"):
        _catalog()

    assert governed_store.ENVELOPE in _envelope_predicates(neptune, nc._named_graph("N1"))  # nothing was lost
