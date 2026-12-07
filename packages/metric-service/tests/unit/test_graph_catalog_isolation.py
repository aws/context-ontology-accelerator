# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One stored graph segment the engine cannot admit does not refuse the namespace's other graph calls.

EvaluateMetrics materializes the segments each call names. A call naming an unadmittable segment gets the engine's
typed refusal.
Two ways a stored segment becomes unadmittable: a record stored before the write-time check (a numeric constant
such as ``FILTER (?income >= 50000)``), and a predicate the registered source no longer allows.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metric_graph.admission import catalog_from_yaml
from coa_metric_graph.models import AdmissionError
from coa_metrics.api import graph_source

pytestmark = pytest.mark.unit

S = "https://example.test/shop/schema/"
NS = "N1"
GRAPH = "https://example.test/graphs/shop"
ALLOWED = [S + "region", S + "income"]
AddSegment = Callable[[Catalog], Catalog]


def _segment(name: str, sparql: str) -> dict[str, object]:
    return {"name": name, "scope": {"dataset": "customers"}, "absence": "no_row_or_edge", "body": {"sparql": sparql}}


def _catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source(NS, Source("G1", "sparql", "1.1"))
    catalog.create_dataset(
        NS,
        {
            "name": "customers",
            "source": {"dataSourceId": "G1", "graphClass": S + "Customer"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    catalog.create_segment(NS, _segment("west", f'?member <{S}region> ?r .\nFILTER (?r = "west")'))
    return catalog


def _bundled(folder: Path) -> Path:
    listed = ", ".join(f"<{p}>" for p in ALLOWED)
    members = (
        f"SELECT DISTINCT ?member WHERE {{ GRAPH <{GRAPH}> {{ ?member ?predicate ?object . "
        f"FILTER (?predicate IN ({listed})) }} }}"
    )
    extension = {**graph_source.PROFILE, "source": {"id": "G1", "graph": GRAPH, "allowedPredicates": ALLOWED}}
    envelope = {
        "version": "0.2.0.dev0",
        "name": NS,
        "datasets": [{"name": "members", "source": members}],
        "custom_extensions": [{"vendor_name": "COA", "data": json.dumps({**extension, "metrics": []})}],
    }
    path = folder / "segments.yaml"
    path.write_text(yaml.safe_dump(envelope, sort_keys=False, width=120))
    return path


def _with_legacy_constant(catalog: Catalog) -> Catalog:
    with patch("coa_common.governed_model.catalog.require_compilable"):  # a record stored before the check
        catalog.create_segment(NS, _segment("rich", f"?member <{S}income> ?i .\nFILTER (?i >= 50000)"))
    return catalog


def _with_disallowed_predicate(catalog: Catalog) -> Catalog:
    catalog.create_segment(NS, _segment("vip", f'?member <{S}tier> ?t .\nFILTER (?t = "gold")'))
    return catalog


def _names(text: str) -> list[str]:
    return [m.name for m in catalog_from_yaml(text).metrics]


@pytest.mark.parametrize("add", [_with_legacy_constant, _with_disallowed_predicate])
def test_an_unadmittable_stored_segment_leaves_the_other_segments_answerable(tmp_path: Path, add: AddSegment) -> None:
    catalog = add(_catalog())
    text = graph_source.stored_catalog_text(catalog, NS, _bundled(tmp_path), named={"west"})
    assert _names(text) == ["west"]


@pytest.mark.parametrize("add", [_with_legacy_constant, _with_disallowed_predicate])
def test_unscoped_stored_files_omit_segments_the_engine_refuses(tmp_path: Path, add: AddSegment) -> None:
    files = (_bundled(tmp_path), tmp_path / "sources.json", tmp_path / "measures.json")
    with graph_source.stored_files(add(_catalog()), NS, files) as (stored, _, _):
        assert _names(stored.read_text()) == ["west"]


@pytest.mark.parametrize(("add", "name"), [(_with_legacy_constant, "rich"), (_with_disallowed_predicate, "vip")])
def test_a_call_naming_the_unadmittable_segment_still_gets_the_engine_refusal(
    tmp_path: Path, add: AddSegment, name: str
) -> None:
    catalog = add(_catalog())
    text = graph_source.stored_catalog_text(catalog, NS, _bundled(tmp_path), named={name})
    with pytest.raises(AdmissionError):
        catalog_from_yaml(text)


def test_only_named_segments_are_materialized(tmp_path: Path) -> None:
    catalog = _catalog()
    catalog.create_segment(NS, _segment("east", f'?member <{S}region> ?r .\nFILTER (?r = "east")'))
    text = graph_source.stored_catalog_text(catalog, NS, _bundled(tmp_path), named={"east"})
    assert sorted(_names(text)) == ["east"]


def test_the_call_s_segment_names_are_read_from_its_segments_and_groups() -> None:
    request = {
        "segments": [{"segment": "west"}],
        "segmentGroups": [{"logic": "OR", "segments": [{"segment": "rich", "params": {}}, {"segment": "west"}]}],
        "metrics": ["member_count"],
    }
    assert graph_source.named_segments(request) == {"west", "rich"}


@pytest.mark.parametrize(("segment", "expected"), [("west", ["west"]), ("rich", ["rich"])])
def test_stored_files_builds_the_catalog_from_the_call_s_own_segments(
    tmp_path: Path, segment: str, expected: list[str]
) -> None:
    catalog = _with_legacy_constant(_catalog())
    files = (_bundled(tmp_path), tmp_path / "sources.json", tmp_path / "measures.json")
    with graph_source.stored_files(catalog, NS, files, {"segments": [{"segment": segment}]}) as (stored, _, _):
        payload = json.loads(yaml.safe_load(stored.read_text())["custom_extensions"][0]["data"])
    assert sorted(m["name"] for m in payload["metrics"]) == sorted(expected)  # the catalog lists them unordered


def test_an_unexpected_failure_deriving_the_member_anchors_is_not_swallowed(tmp_path: Path) -> None:
    with (
        patch("coa_metric_graph.metadata.anchors", side_effect=RuntimeError("anchors broke")),
        pytest.raises(RuntimeError, match="anchors broke"),
    ):
        graph_source.stored_catalog_text(_catalog(), NS, _bundled(tmp_path), named={"west"})


def test_a_segment_the_engine_refuses_keeps_the_bundled_member_query(tmp_path: Path) -> None:
    bundled = _bundled(tmp_path)
    text = graph_source.stored_catalog_text(_with_legacy_constant(_catalog()), NS, bundled, named={"rich"})
    assert yaml.safe_load(text)["datasets"][0]["source"] == yaml.safe_load(bundled.read_text())["datasets"][0]["source"]
