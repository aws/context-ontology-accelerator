# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every stored fragment and governed segment in the fixtures reads as the one metric model and back, exactly.

The corpus is found by shape, so a fixture added later joins it: every FragmentSpec storage dict (``member_key``),
every metric-store record (``expression_dialects`` with ``fragment``), and every governed segment document with a
SPARQL or SQL tree body, under metric-service's and context-manager's test fixtures. A segment is paired with its
entity's document when the same file lists it. Each is compared in the store's own canonical form, so the model
loses nothing a store keeps. Request bodies (camelCase) and the metric-graph prototype's profile files are not stored
records and are not in the corpus.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model import metric_model as mm
from coa_common.governed_model.entities import decode_entity, encode_entity
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.segments import decode_segment, encode_segment
from coa_metrics.neptune_client import MetricDefinition

pytestmark = pytest.mark.unit

_UNIT = Path(__file__).parent
_SERVE_FIXTURES = _UNIT.parents[3] / "packages" / "context-manager" / "tests" / "fixtures"
ROOTS = (_UNIT / "fixtures", _SERVE_FIXTURES)

if not _SERVE_FIXTURES.exists():
    pytest.skip("context-manager's tests/fixtures/ is absent in this checkout (public mirror)", allow_module_level=True)
_RECORD_KEYS = {"name", "expression_dialects", "data_source_id", "source_table", "fragment"}


def _load(path: Path) -> Any:
    text = path.read_text()
    return yaml.safe_load(text) if path.suffix in (".yaml", ".yml") else json.loads(text)


def _walk(value: Any) -> Iterator[Any]:
    yield value
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    for child in children:
        yield from _walk(child)


def _files() -> Iterator[tuple[str, Any]]:
    for root in ROOTS:
        for path in sorted(root.rglob("*")):
            if path.suffix in (".json", ".yaml", ".yml") and path.is_file():
                yield str(path.relative_to(root.parent)), _load(path)


def _canonical_spec(value: Any) -> dict[str, Any] | None:
    try:
        return FragmentSpec.from_dict(dict(value)).to_dict()
    except (ValueError, TypeError):
        return None


def _canonical_segment(value: Any) -> dict[str, Any] | None:
    try:
        return encode_segment(decode_segment(value, "fixture"))
    except (ModelError, TypeError, AttributeError):
        return None


def _entities(document: Any) -> dict[str, dict[str, Any]]:
    """The entity documents a file lists as ``{kind: entity, key, document}``, canonical, by key."""
    out = {}
    for item in _walk(document):
        if isinstance(item, dict) and item.get("kind") == "entity" and isinstance(item.get("document"), dict):
            try:
                out[str(item["key"])] = encode_entity(decode_entity(item["document"], str(item["key"])))
            except ModelError:
                continue
    return out


def _is_tree_segment(item: Any) -> bool:
    body = item.get("body") if isinstance(item, dict) else None
    return (
        isinstance(body, dict)
        and {"name", "scope"} <= set(item)
        and (isinstance(body.get("sparql"), dict) and "pattern" in body["sparql"] or isinstance(body.get("sql"), dict))
    )


def _corpus() -> dict[str, list[tuple[str, Any]]]:
    found: dict[str, list[tuple[str, Any]]] = {"specs": [], "records": [], "segments": []}
    for name, document in _files():
        entities = _entities(document)
        for n, item in enumerate(_walk(document)):
            if not isinstance(item, dict):
                continue
            if "member_key" in item and (spec := _canonical_spec(item)) is not None:
                found["specs"].append((f"{name}#{n}", spec))
            if _RECORD_KEYS.issubset(item):
                found["records"].append((f"{name}#{n}", item))
            if _is_tree_segment(item) and (segment := _canonical_segment(item)) is not None:
                entity_id = segment["scope"].get("entityId")
                found["segments"].append((f"{name}#{n}", (segment, entities.get(str(entity_id)), entity_id)))
    return found


CORPUS = _corpus()


def test_the_corpus_holds_every_kind_of_stored_record() -> None:
    """A floor, so a fixture move can't empty the corpus and leave the round trips vacuously green.

    The floor is what the remaining fixtures hold (the compat inputs, the previous-release import and the
    metric-model fixture), not a count of every recorded file.
    """
    counts = {kind: len(items) for kind, items in CORPUS.items()}
    assert counts["specs"] >= 3 and counts["records"] >= 3 and counts["segments"] >= 6, counts
    sparql = [s for _, (s, _, _) in CORPUS["segments"] if "sparql" in s["body"]]
    assert len(sparql) >= 5 and any(entity is not None for _, (_, entity, _) in CORPUS["segments"])
    spec_values = [spec for _, spec in CORPUS["specs"]]  # a spec setting every field: the metric_model unit tests
    assert any(j["relationship"] == "one_to_many" for s in spec_values for j in s["joins"])
    assert any(p["type"] == "entity" and ":" not in p["entity_class"] for s in spec_values for p in s["parameters"])


@pytest.mark.parametrize(("where", "spec"), CORPUS["specs"], ids=[w for w, _ in CORPUS["specs"]])
def test_every_stored_fragment_reads_as_an_aggregate_and_back(where: str, spec: dict[str, Any]) -> None:
    view = mm.fragment_view(spec, "ds-1", "customers")
    assert mm.fragment_record(view) == (spec, "ds-1", "customers"), where
    assert mm.fragment_view(*mm.fragment_record(view)) == view


def _canonical_record(record: dict[str, Any]) -> dict[str, Any]:
    """The record as today's store reads it: every ``MetricDefinition`` field (an older release's lacks some)."""
    defaults = {f.name: [] if f.name == "ontology_concepts" else None for f in dataclasses.fields(MetricDefinition)}
    fragment = record["fragment"]
    return {**defaults, **record, "fragment": None if fragment is None else FragmentSpec.from_dict(fragment).to_dict()}


@pytest.mark.parametrize(("where", "record"), CORPUS["records"], ids=[w for w, _ in CORPUS["records"]])
def test_every_metric_store_record_reads_with_its_kind_and_back(where: str, record: dict[str, Any]) -> None:
    view = mm.from_metric_store(record)
    assert view["kind"] == ("fragment" if record["fragment"] is not None else "raw"), where
    assert ("fragment" in view, "raw" in view) == (view["kind"] == "fragment", view["kind"] == "raw")
    assert mm.to_metric_store(view) == _canonical_record(record), where


@pytest.mark.parametrize(("where", "item"), CORPUS["segments"], ids=[w for w, _ in CORPUS["segments"]])
def test_every_governed_segment_reads_as_an_aggregate_and_back(where: str, item: Any) -> None:
    segment, entity, entity_id = item
    view = mm.from_segment(segment, entity, entity_id)
    assert view["kind"] == "fragment" and view["fragment"]["measures"] == []
    assert mm.to_segment(view) == (segment, entity), where
