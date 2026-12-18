# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Tier 1 grammar regression phrasings: each text parses to its expected intent DSL, or declines as expected.

The phrasings (``fixtures/grammar_regressions.json``) are read over the benchmark catalog in
``fixtures/tier1_grammar_bench`` (its governed documents and grant, and each string dimension's values). The checks on
the file itself (fields, ids, catalog names) run everywhere; the parse check runs where ``coa_serve.tier1.grammar`` is.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from tests.unit.tier1_intent_dsl import normalize, parse, render

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PHRASINGS = FIXTURES / "grammar_regressions.json"
BENCH = FIXTURES / "tier1_grammar_bench"
DOCUMENTS = BENCH / "governed" / "sql.governed-documents.json"
GRANT = BENCH / "governed" / "grant.json"
FIELDS = {"phrasing_id", "intent_id", "kind", "text", "expect_dsl"}
KINDS = {"canonical", "decoy"}
INTENTS = {"count", "aggregate", "grouped", "members"}
DECLINES = {
    "aggregate_mismatch",
    "ambiguous_reference",
    "depth_exceeded",
    "missing_parameter",
    "no_output",
    "param_out_of_bounds",
    "relative_time",
    "unknown_term",
    "unparsed",
    "unsupported_operator",
}
INTENT = re.compile(r"(\w+)\((.*)\)")
DECLINE = re.compile(r"decline\((\w+)\)")
SEGMENT_CALL = re.compile(r"\b(\w+)\[([^\]]*)\]")
PRESET = re.compile(r"\b(\w+)@(\w+)")


class LaneCatalog(NamedTuple):
    metrics: set[str]
    parameters: dict[str, set[str]]
    presets: dict[str, set[str]]


def _lane_catalog(documents: dict[str, Any], grant: dict[str, Any]) -> LaneCatalog:
    granted = set(grant["allowedMetrics"])

    def of(kind: str) -> list[dict[str, Any]]:
        return [d["document"] for d in documents["documents"] if d["kind"] == kind]

    segments = [s for s in of("segment") if s["segmentId"] in granted]
    return LaneCatalog(
        metrics={m["name"] for m in of("metric") if m["name"] in granted}
        | {f"count {e['name']}" for e in of("entity")},
        parameters={s["segmentId"]: {p["name"] for p in s["parameters"]} for s in segments},
        presets={s["segmentId"]: {p["name"] for p in s["presets"]} for s in segments},
    )


LANE = _lane_catalog(json.loads(DOCUMENTS.read_text()), json.loads(GRANT.read_text()))


def _entries() -> list[dict[str, Any]]:
    return json.loads(PHRASINGS.read_text())


def test_every_entry_has_exactly_the_fields_and_a_known_kind() -> None:
    for entry in _entries():
        assert set(entry) == FIELDS, entry
        assert entry["kind"] in KINDS, entry
        assert all(isinstance(entry[f], str) and entry[f] for f in FIELDS), entry


def test_phrasing_ids_are_unique_and_zero_padded() -> None:
    ids = [e["phrasing_id"] for e in _entries()]
    assert all(re.fullmatch(r"R\d{3}", i) for i in ids), [i for i in ids if not re.fullmatch(r"R\d{3}", i)]
    assert len(ids) == len(set(ids))
    assert ids == sorted(ids)


@pytest.mark.parametrize("entry", _entries(), ids=lambda e: e["phrasing_id"])
def test_expect_dsl_names_only_the_lane_catalog(entry: dict[str, Any]) -> None:
    dsl = entry["expect_dsl"]
    declined = DECLINE.fullmatch(dsl)
    if declined:
        assert declined.group(1) in DECLINES
        return
    intent = INTENT.fullmatch(dsl)
    assert intent and intent.group(1) in INTENTS, dsl
    assert intent.group(2).split(" | ")[0] in LANE.metrics, dsl
    for segment, arguments in SEGMENT_CALL.findall(dsl):
        for argument in arguments.split(","):
            parameter = re.split(r"\W", argument.strip(), maxsplit=1)[0]
            assert parameter in LANE.parameters.get(segment, set()), (segment, parameter)
    for segment, preset in PRESET.findall(dsl):
        assert preset in LANE.presets.get(segment, set()), (segment, preset)


def test_the_lane_catalog_is_read_from_the_governed_documents_and_grant() -> None:
    documents = json.loads(DOCUMENTS.read_text())
    lane = _lane_catalog(documents, json.loads(GRANT.read_text()))
    assert {"count customer", "total_revenue", "largest_order", "units_sold"} <= lane.metrics
    assert "supplier_margin" not in lane.metrics
    assert lane.parameters["big_spenders"] == {"min_total"} and lane.presets["big_spenders"] == {"vip", "whale"}
    preset = next(d["document"]["presets"][0] for d in documents["documents"] if d["key"] == "big_spenders")
    preset["name"] = "vip_tier"
    assert _lane_catalog(documents, json.loads(GRANT.read_text())).presets["big_spenders"] == {"vip_tier", "whale"}


@pytest.mark.parametrize("entry", _entries(), ids=lambda e: e["phrasing_id"])
def test_the_expected_dsl_round_trips_through_the_comparator(entry: dict[str, Any]) -> None:
    canonical = normalize(entry["expect_dsl"])
    assert normalize(canonical) == canonical
    if not DECLINE.fullmatch(entry["expect_dsl"]):
        assert render(parse(canonical)) == canonical


def test_the_comparator_ignores_spacing_case_and_argument_order() -> None:
    assert normalize("count(count customer | or(b[x=1],  a[y=2]) | - | - | -)") == normalize(
        "count(count customer | OR(a[y=2], b[x=1]) | - | - | -)"
    )
    assert normalize("decline(unparsed: no verb)") == "decline(unparsed)"


@pytest.fixture(scope="module")
def grammar_catalog() -> tuple[Any, Any]:
    grammar = pytest.importorskip("coa_serve.tier1.grammar", exc_type=ModuleNotFoundError)
    return grammar, grammar.load_catalog(BENCH)


@pytest.mark.parametrize("entry", _entries(), ids=lambda e: e["phrasing_id"])
def test_the_text_parses_to_its_expected_dsl(grammar_catalog: tuple[Any, Any], entry: dict[str, Any]) -> None:
    grammar, catalog = grammar_catalog
    result = grammar.parse(catalog, entry["text"])
    declined = DECLINE.fullmatch(entry["expect_dsl"])
    if declined:
        assert result.kind != "tree", (entry["text"], result.spec)
        assert result.reason == declined.group(1), (entry["text"], result.reason, result.detail)
        return
    assert result.kind == "tree", (entry["text"], result.reason, result.detail)
    assert normalize(render(result.spec)) == normalize(entry["expect_dsl"]), entry["text"]
