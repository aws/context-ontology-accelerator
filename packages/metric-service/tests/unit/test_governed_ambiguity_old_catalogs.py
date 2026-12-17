# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A catalog that is already ambiguous is carried over, not blocked: exports, round trips and main's metrics.

Authored writes are refused for ambiguity (``test_governed_import_ambiguity``); a write that only carries what a
catalog already held (a COA-native export imported again, main's metrics adopted) keeps it and logs a warning, so an
old catalog is never stranded by the check. A replace import is judged against the object it replaces.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import import_namespace
from coa_common.governed_model.refusals import AMBIGUOUS_TERM, ModelError
from coa_common.governed_model.segments import encode_segment
from coa_metrics import coa_native, governed_store
from structlog.testing import capture_logs

from .test_governed_store import _catalog, _main_metric
from .test_governed_store import neptune as neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_ossie_graph_fields import NS, _graph_only, _sources

pytestmark = pytest.mark.unit


def _ambiguous_graph_catalog() -> Catalog:
    """The graph demo, plus two segments of its entity that share a synonym (as an earlier build could store them)."""
    catalog = _graph_only()
    base = encode_segment(next(s for s in catalog.segments(NS) if s.name == "watched_genre"))
    older = _sources(Catalog(store=catalog.store, refuse_ambiguous_terms=False))
    for name in ("loved_genre", "liked_genre"):
        older.create_segment(NS, {**base, "name": name, "matching": {"synonyms": ["genre fans"]}})
    return catalog


def test_a_coa_native_round_trip_of_an_ambiguous_catalog_is_imported_with_a_warning() -> None:
    source = _ambiguous_graph_catalog()
    text = coa_native.dump(coa_native.export_coa_native(source, NS, name="tv"))
    target = _sources(Catalog())
    with capture_logs() as logs:
        report = coa_native.import_coa_native(text, target, NS, principal="R")
    assert report["loss"] == []
    assert {s.name for s in target.segments(NS)} >= {"loved_genre", "liked_genre"}
    assert [e["code"] for e in logs if e["event"] == "governed_term_ambiguity_kept"] == [AMBIGUOUS_TERM]


def test_the_same_documents_imported_as_authored_are_refused() -> None:
    source = _ambiguous_graph_catalog()
    exported = coa_native.export_coa_native(source, NS, name="tv")
    target = _sources(Catalog())
    with pytest.raises(ModelError) as refused:
        import_namespace(target, NS, {"documents": exported["documents"], "loss": []}, principal="R")
    assert refused.value.code == AMBIGUOUS_TERM


def test_a_replace_import_of_an_ambiguous_catalog_over_itself_is_not_blocked() -> None:
    source = _ambiguous_graph_catalog()
    exported = coa_native.export_coa_native(source, NS, name="tv")
    import_namespace(source, NS, {"documents": exported["documents"], "loss": []}, principal="R", replace=True)
    assert {s.name for s in source.segments(NS)} >= {"loved_genre", "liked_genre"}


def test_main_metrics_whose_names_read_alike_are_all_adopted(neptune: Any) -> None:  # noqa: F811
    from coa_metrics.neptune_client import MetricNeptuneClient

    client = MetricNeptuneClient()
    client.create_metric("N1", _main_metric("order_count"))
    client.create_metric("N1", _main_metric("orderCount"))
    rows = governed_store.adopt_main_metrics(_catalog(), "N1", "migration")
    assert sorted((r.name, r.status) for r in rows) == [("orderCount", "adopted"), ("order_count", "adopted")]
