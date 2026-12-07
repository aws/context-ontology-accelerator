# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import json
import multiprocessing
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from coa_metric_graph.admission import canonical_json, export_catalog, load_catalog
from coa_metric_graph.compiler import compile_request
from coa_metric_graph.grammar import parse_body
from coa_metric_graph.guard import guard_query
from coa_metric_graph.models import AdmissionError, QueryRows
from coa_metric_graph.runtime import execute
from coa_metric_graph.values import decimal_text, decimal_value, valid_iri

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
METRICS = EXAMPLES / "metrics.yaml"
SOURCES = EXAMPLES / "source-policy.json"
REQUEST = {"conditions": [{"metric": "interest", "preset": "jazz_direct"}], "read": "members"}


def edited_metrics(tmp_path: Path, change: object) -> Path:
    envelope = yaml.safe_load(METRICS.read_text())
    payload = json.loads(envelope["custom_extensions"][0]["data"])
    assert callable(change)
    change(payload)
    envelope["custom_extensions"][0]["data"] = canonical_json(payload)
    output = tmp_path / "metrics.yaml"
    output.write_text(yaml.safe_dump(envelope, sort_keys=False))
    return output


def test_composition_freshens_every_witness_and_parameter() -> None:
    request = {
        "conditions": [
            {"metric": "interest", "preset": "soccer_direct"},
            {"metric": "interest", "preset": "jazz_direct"},
        ],
        "read": "members",
    }
    query = compile_request(METRICS, SOURCES, request).query
    assert "?c0_v" in query and "?c1_v" in query
    assert "?helper" not in query and "?target" not in query
    assert query.count("GRAPH") == 1
    assert "SELECT DISTINCT ?member" in query
    assert "ORDER BY ASC(isIRI(?member)) ?member" in query and query.endswith("LIMIT 21")
    assert query == compile_request(METRICS, SOURCES, request).query


@pytest.mark.parametrize(
    "resolved_request",
    [
        {},
        {"conditions": [], "read": "members"},
        {"conditions": [{}, {}, {}], "read": "members"},
        {"conditions": [{"metric": "missing"}], "read": "members"},
        {"conditions": [{"metric": "interest", "preset": "missing"}], "read": "members"},
        {"conditions": [{"metric": "interest", "params": {"target": "relative"}}], "read": "members"},
        {"conditions": [{"metric": "interest", "params": {"target": "https://example.test/a> ?x"}}], "read": "members"},
        {"conditions": [{"metric": "interest", "params": {"missing": 1}}], "read": "members"},
        {"conditions": [{"metric": "interest", "params": {"minimum": None}}], "read": "members"},
        {"conditions": [{"metric": "interest", "params": {"minimum": "6"}}], "read": "members"},
        {"conditions": [{"metric": "interest", "params": {"minimum": True}}], "read": "members"},
        {"conditions": [{"metric": "interest", "params": {"minimum": float("nan")}}], "read": "members"},
        {"conditions": [{"metric": "interest", "params": {"minimum": 11}}], "read": "members"},
        {
            "conditions": [{"metric": "interest", "preset": "jazz_direct", "params": {"category": "bad"}}],
            "read": "members",
        },
        {"conditions": [{"metric": "interest", "polarity": "exclude"}], "read": "members"},
        {"conditions": [{"metric": "interest", "params": []}], "read": "members"},
        {"conditions": [{"metric": "interest"}], "read": "group"},
        {"conditions": [{"metric": "interest"}], "read": []},
        {"conditions": [{"metric": "interest"}], "read": {}},
        {"conditions": [{"metric": "interest"}], "read": "members", "group_by": "category"},
    ],
)
def test_invalid_request_returns_refusal_before_operation(resolved_request: object) -> None:
    calls = multiprocessing.get_context("fork").Value("i", 0)

    def operation(dataset: str, query: str) -> QueryRows:
        with calls.get_lock():
            calls.value += 1
        return QueryRows(columns=(), rows=())

    result = execute(METRICS, SOURCES, resolved_request, operation=operation)
    assert result["status"] == "refused"
    assert calls.value == 0


@pytest.mark.parametrize("number", ["NaN", "sNaN", "Infinity", "-Infinity"])
def test_nonfinite_decimal_request_refuses_at_json_admission(number: str) -> None:
    calls = multiprocessing.get_context("fork").Value("i", 0)

    def operation(dataset: str, query: str) -> QueryRows:
        with calls.get_lock():
            calls.value += 1
        return QueryRows(columns=(), rows=())

    request = {"conditions": [{"metric": "interest", "params": {"minimum": Decimal(number)}}], "read": "members"}
    result = execute(METRICS, SOURCES, request, operation=operation)
    assert result["status"] == "refused" and result["stage"] == "import" and result["code"] == "invalid_type"
    assert calls.value == 0


def test_equal_preset_binding_is_accepted_and_conflict_refused() -> None:
    equal = {
        "conditions": [
            {"metric": "interest", "preset": "jazz_direct", "params": {"target": "https://example.test/entity/jazz"}}
        ],
        "read": "count",
    }
    assert compile_request(METRICS, SOURCES, equal).read == "count"
    equal["conditions"][0]["params"]["target"] = "https://example.test/entity/soccer"
    result = execute(METRICS, SOURCES, equal)
    assert result["code"] == "binding_conflict"


@pytest.mark.parametrize("number", [Decimal("6.0000000000000000001"), Decimal("1e-100"), Decimal("-0.000"), 6])
def test_exact_decimal_rendering_and_json_preserve_value(number: Decimal | int) -> None:
    value = decimal_value(number)
    assert Decimal(decimal_text(value)) == value
    assert json.loads(canonical_json(value), parse_float=Decimal) == value


@pytest.mark.parametrize("number", [Decimal("1e1000000"), Decimal("1e-1000000")])
def test_decimal_resource_cap_refuses_before_expansion(number: Decimal) -> None:
    with pytest.raises(AdmissionError, match="1024") as caught:
        decimal_text(number)
    assert caught.value.payload.code == "resource_limit"


def test_decimal_integer_rendering_cap_includes_fractional_suffix() -> None:
    with pytest.raises(AdmissionError) as caught:
        decimal_text(Decimal("1e1022"))
    assert caught.value.payload.code == "resource_limit"
    assert len(decimal_text(Decimal("1e1021"))) == 1024


@pytest.mark.parametrize(
    "iri", ["", "relative", "_:blank", "https://", "https://example.test/%xx", "urn:x\\y", "urn:x\n"]
)
def test_unsafe_iris_are_refused(iri: str) -> None:
    with pytest.raises(AdmissionError):
        valid_iri(iri)


@pytest.mark.parametrize(
    "suffix",
    [
        "OPTIONAL { ?member <urn:p> ?other . }",
        "SERVICE <urn:remote> { ?member <urn:p> ?other . }",
        "FILTER NOT EXISTS { ?member <urn:p> ?other . }",
        "BIND (?member AS ?other)",
        "VALUES (?other) { (<urn:x>) }",
        "{ SELECT ?member WHERE { ?member <urn:p> ?other . } }",
        "GRAPH <urn:other> { ?member <urn:p> ?other . }",
        'FILTER (STR(?other) = "x")',
        "FILTER (?other + 1 >= 6)",
        "FILTER (?unbound >= ?minimum)",
        "?disconnected <urn:p> ?other .",
        "?member ?predicate ?other .",
        "?member <urn:p>/<urn:q> ?other .",
        "?member <urn:p> ?other ; <urn:q> ?third .",
    ],
)
def test_unsupported_or_disconnected_bodies_are_refused(suffix: str) -> None:
    with pytest.raises(AdmissionError):
        parse_body("?member <urn:p> ?value . " + suffix, "member", set(), {"urn:p", "urn:q"})


def test_literal_variable_spelling_is_data_not_a_rename_target() -> None:
    body = parse_body('?member <urn:p> "?member ?helper" .', "member", set(), {"urn:p"})
    assert body.triples[0].object.value == "?member ?helper"


@pytest.mark.parametrize("mutation", ["graph", "predicate", "limit", "service"])
def test_composed_query_guard_rejects_scope_or_operation_tampering(mutation: str) -> None:
    compiled = compile_request(METRICS, SOURCES, REQUEST)
    if mutation == "graph":
        query = compiled.query.replace("graph/primary", "graph/other")
    elif mutation == "predicate":
        query = compiled.query.replace("schema/affinity", "schema/unauthorized")
    elif mutation == "limit":
        query = compiled.query.replace("LIMIT 21", "LIMIT 20")
    else:
        query = compiled.query.replace("GRAPH ", "SERVICE ")
    with pytest.raises(AdmissionError):
        guard_query(query, compiled.source, compiled.read)


@pytest.mark.parametrize("fragment", ["name: again\n", "name: &a value\n", "name: *a\n", "name: !!str value\n"])
def test_duplicate_anchor_alias_and_tag_yaml_are_refused(tmp_path: Path, fragment: str) -> None:
    path = tmp_path / "invalid.yaml"
    path.write_text(METRICS.read_text() + fragment)
    with pytest.raises(AdmissionError):
        load_catalog(path)


def test_duplicate_json_payload_key_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "duplicate.yaml"
    path.write_text(
        METRICS.read_text().replace(
            '"profile": "coa.parameterized-metrics",',
            '"profile": "coa.parameterized-metrics", "profile": "coa.parameterized-metrics",',
        )
    )
    with pytest.raises(AdmissionError) as caught:
        load_catalog(path)
    assert caught.value.payload.code == "duplicate_key"


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.update(profileVersion="0.2.0"),
        lambda p: p.update(unknown=True),
        lambda p: p["metrics"][0]["parameters"]["minimum"].update(default=11),
        lambda p: p["metrics"][0]["parameters"]["minimum"].update(minimum=9, maximum=8),
        lambda p: p["metrics"][0]["presets"].update(bad={"category": "bad"}),
        lambda p: p["metrics"][0]["presets"].update(bad={"unknown": "value"}),
    ],
)
def test_invalid_declarations_are_refused_even_when_not_selected(tmp_path: Path, change: object) -> None:
    path = edited_metrics(tmp_path, change)
    with pytest.raises(AdmissionError):
        load_catalog(path)


def test_export_reimport_preserves_exact_payload_and_native_metadata(tmp_path: Path) -> None:
    catalog = load_catalog(METRICS)
    path = tmp_path / "roundtrip.yaml"
    path.write_text(export_catalog(catalog))
    restored = load_catalog(path)
    assert catalog.payload == restored.payload
    assert catalog.envelope["description"] == restored.envelope["description"]
    assert catalog.metrics == restored.metrics


@pytest.mark.parametrize("read", ["members", "count"])
def test_unused_requested_predicate_cannot_grant_authority(tmp_path: Path, read: str) -> None:
    calls = multiprocessing.get_context("fork").Value("i", 0)

    def counted(dataset: str, query: str) -> QueryRows:
        with calls.get_lock():
            calls.value += 1
        raise AssertionError("a predicate_scope refusal must not execute")

    path = edited_metrics(tmp_path, lambda p: p["source"]["allowedPredicates"].append("https://example.test/untrusted"))
    result = execute(path, SOURCES, {**REQUEST, "read": read}, operation=counted)  # the stage is pinned (T2-1-3)
    assert (result["status"], result["stage"], result["code"], calls.value) == (
        "refused", "composition", "predicate_scope", 0)  # fmt: skip


def test_empty_declared_enum_string_is_preserved_and_bound(tmp_path: Path) -> None:
    def change(payload: dict[str, object]) -> None:
        payload["metrics"][1]["parameters"]["category"].update(allowedValues=[""], default="")

    path = edited_metrics(tmp_path, change)
    compiled = compile_request(path, SOURCES, REQUEST)
    assert '""^^<http://www.w3.org/2001/XMLSchema#string>' in compiled.query


def test_unpaired_unicode_surrogate_entity_is_typed_refusal() -> None:
    result = execute(
        METRICS,
        SOURCES,
        {"conditions": [{"metric": "interest", "params": {"target": "urn:\ud800"}}], "read": "members"},
    )
    assert result["status"] == "refused"


def test_normalized_numeric_preset_equality_is_exact(tmp_path: Path) -> None:
    def change(payload: dict[str, object]) -> None:
        payload["metrics"][1]["presets"]["jazz_direct"]["minimum"] = 6

    path = edited_metrics(tmp_path, change)
    equal = {
        "conditions": [{"metric": "interest", "preset": "jazz_direct", "params": {"minimum": Decimal("6.0000")}}],
        "read": "count",
    }
    assert compile_request(path, SOURCES, equal).read == "count"
    equal["conditions"][0]["params"]["minimum"] = Decimal("6.0000000000000000001")
    assert execute(path, SOURCES, equal)["code"] == "binding_conflict"


@pytest.mark.parametrize(
    "source",
    [
        "SELECT DISTINCT ?member WHERE { GRAPH <https://example.test/graph/primary> "
        "{ ?member ?predicate ?object . FILTER (?predicate IN (<https://example.test/schema/affinity>)) } }",
        "SELECT DISTINCT ?member WHERE { GRAPH <https://example.test/graph/primary> "
        "{ ?member ?predicate ?object . FILTER (?predicate IN (<https://example.test/schema/affinity>, "
        "<https://example.test/schema/gender>, <urn:foreign>)) } }",
        "SELECT DISTINCT ?member WHERE { GRAPH <urn:wrong> "
        "{ ?member ?predicate ?object . FILTER (?predicate IN (<https://example.test/schema/affinity>, "
        "<https://example.test/schema/gender>)) } }",
        "SELECT DISTINCT ?object WHERE { GRAPH <https://example.test/graph/primary> "
        "{ ?member ?predicate ?object . FILTER (?predicate IN (<https://example.test/schema/affinity>, "
        "<https://example.test/schema/gender>)) } }",
        "SELECT ?member WHERE { GRAPH <https://example.test/graph/primary> "
        "{ ?member ?predicate ?object . FILTER (?predicate IN (<https://example.test/schema/affinity>, "
        "<https://example.test/schema/gender>)) } }",
        "SELECT DISTINCT ?member WHERE { ?member ?predicate ?object . "
        "FILTER (?predicate IN (<https://example.test/schema/affinity>, <https://example.test/schema/gender>)) }",
        "SELECT DISTINCT ?member WHERE { GRAPH <https://example.test/graph/primary> "
        "{ ?member ?predicate ?object . OPTIONAL { ?member <urn:p> ?other . } "
        "FILTER (?predicate IN (<https://example.test/schema/affinity>, <https://example.test/schema/gender>)) } }",
    ],
)
def test_incoherent_or_unsupported_dataset_metadata_is_refused(tmp_path: Path, source: str) -> None:
    envelope = yaml.safe_load(METRICS.read_text())
    envelope["datasets"][0]["source"] = source
    path = tmp_path / "metadata.yaml"
    path.write_text(yaml.safe_dump(envelope, sort_keys=False))
    with pytest.raises(AdmissionError):
        load_catalog(path)


def test_equivalent_metadata_variable_names_and_whitespace_are_preserved(tmp_path: Path) -> None:
    envelope = yaml.safe_load(METRICS.read_text())
    source = (
        "select DISTINCT ?person where {\n GRAPH <https://example.test/graph/primary> {\n"
        " ?person ?relation ?value .\n FILTER (?relation IN "
        "(<https://example.test/schema/gender>,<https://example.test/schema/affinity>))\n} }\n"
    )
    envelope["datasets"][0]["source"] = source
    path = tmp_path / "equivalent.yaml"
    path.write_text(yaml.safe_dump(envelope, sort_keys=False))
    catalog = load_catalog(path)
    restored = yaml.safe_load(export_catalog(catalog))
    assert restored["datasets"][0]["source"] == source


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_metadata_comments_with_fake_tokens_preserve_catalog_admission(tmp_path: Path, newline: str) -> None:
    envelope = yaml.safe_load(METRICS.read_text())
    source = "# documented ((( {{{ <fake#iri> <" + newline + envelope["datasets"][0]["source"]
    envelope["datasets"][0]["source"] = source
    path = tmp_path / "commented.yaml"
    path.write_text(yaml.safe_dump(envelope, sort_keys=False))
    baseline = load_catalog(METRICS)
    admitted = load_catalog(path)
    assert admitted.metrics == baseline.metrics and admitted.payload == baseline.payload
    assert admitted.envelope["datasets"][0]["source"] == source
    assert yaml.safe_load(export_catalog(admitted))["datasets"][0]["source"] == source
