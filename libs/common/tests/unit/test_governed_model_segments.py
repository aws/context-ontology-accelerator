# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Segments as stored objects with one typed body."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.bodies import BODY_CODECS, decode_body, encode_body, parse_sql_predicate, render_sql
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.segments import decode_segment, encode_segment
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

AFFINITIES = {
    "name": "affinities",
    "source": {"dataSourceId": "S1", "table": "affinities"},
    "primaryKey": ["affinity_id"],
    "fields": [
        {"name": "affinity_id", "datatype": "string"},
        {"name": "member_id", "datatype": "string"},
        {"name": "topic", "datatype": "string"},
        {"name": "score", "datatype": "decimal"},
    ],
}
AFFINITY_TO = {
    "name": "affinity_to",
    "scope": {"dataset": "affinities"},
    "parameters": [
        {"name": "topic", "type": "entity", "entityClass": "https://example.test/Topic"},
        {"name": "threshold", "type": "number", "minimum": "0", "maximum": "1", "default": "0.5"},
    ],
    "presets": {"fanatics": {"threshold": "0.8"}},
    "body": {"sql": {"predicate": "topic = :topic AND score >= :threshold"}},
}
GRAPH_BODY = {
    "sparql": {
        "languageVersion": "1.1",
        "memberVariable": "member",
        "pattern": [
            {"s": {"var": "member"}, "p": "https://example.test/likes", "o": {"param": "topic"}},
            {"s": {"var": "member"}, "p": "https://example.test/score", "o": {"var": "score"}},
        ],
        "filters": [{"var": "score", "op": "GTE", "value": {"param": "threshold"}}],
    }
}


def _catalog() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source(data_source_id="S1", language="sql", dialect="POSTGRESQL"))
    catalog.register_source("N2", Source(data_source_id="S1", language="sql", dialect="POSTGRESQL"))
    catalog.create_dataset("N1", AFFINITIES)
    return catalog


def _refused(code: str, doc: dict, catalog: Catalog | None = None, namespace: str = "N1") -> None:
    catalog = catalog or _catalog()
    before = catalog.segment_ids(namespace)
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_segment(namespace, doc)
    assert caught.value.code == code
    assert catalog.segment_ids(namespace) == before


def test_segment_object_create_readback() -> None:
    catalog = _catalog()
    created = catalog.create_segment("N1", AFFINITY_TO)
    read = catalog.get_segment("N1", created.segment_id)
    assert read == created
    assert read.revision == 1
    assert read.presets == {"fanatics": {"threshold": Decimal("0.8")}}
    stored = encode_segment(read)
    assert stored["body"] == {
        "sql": {
            "predicate": {
                "all": [
                    {"field": "topic", "op": "EQ", "value": {"param": "topic"}},
                    {"field": "score", "op": "GTE", "value": {"param": "threshold"}},
                ]
            }
        }
    }
    assert stored["parameters"][1] == {
        "name": "threshold",
        "type": "number",
        "minimum": "0",
        "maximum": "1",
        "default": "0.5",
    }


def test_segment_name_unique_per_scope() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", AFFINITY_TO)
    _refused(refusals.DUPLICATE_NAME, AFFINITY_TO, catalog)


@pytest.mark.parametrize("bodies", [{}, {"sql": AFFINITY_TO["body"]["sql"], **GRAPH_BODY}])
def test_segment_needs_exactly_one_body(bodies: dict) -> None:
    _refused(refusals.SCHEMA_VALIDATION, {**AFFINITY_TO, "body": bodies})


@pytest.mark.parametrize("extra", ["measure", "returnType", "defaultTimeGrain", "unit", "joins"])
def test_segment_refuses_metric_only_fields_and_joins(extra: str) -> None:
    _refused(refusals.UNDECLARED_FIELD, {**AFFINITY_TO, extra: "x"})


def test_segment_scope_and_fields_must_exist_in_namespace() -> None:
    _refused(refusals.UNKNOWN_REFERENCE, {**AFFINITY_TO, "scope": {"dataset": "nope"}})
    _refused(refusals.UNKNOWN_REFERENCE, AFFINITY_TO, namespace="N2")
    _refused(refusals.UNKNOWN_REFERENCE, {**AFFINITY_TO, "body": {"sql": {"predicate": "colour = 'red'"}}})
    _refused(refusals.UNKNOWN_REFERENCE, {**AFFINITY_TO, "scope": {"entityId": "01ARZ3NDEKTSV4RRFFQ69G5FAV"}})


def test_segment_body_params_must_be_declared() -> None:
    _refused(refusals.SCHEMA_VALIDATION, {**AFFINITY_TO, "body": {"sql": {"predicate": "score >= :cutoff"}}})


def test_segment_parameter_declarations() -> None:
    out_of_range = {"name": "threshold", "type": "number", "minimum": "0", "maximum": "1", "default": "2"}
    _refused(refusals.OUT_OF_BOUNDS, {**AFFINITY_TO, "parameters": [AFFINITY_TO["parameters"][0], out_of_range]})
    _refused(refusals.OUT_OF_BOUNDS, {**AFFINITY_TO, "presets": {"fanatics": {"threshold": "1.5"}}})
    _refused(refusals.SCHEMA_VALIDATION, {**AFFINITY_TO, "presets": {"fanatics": {"nope": "1"}}})
    window = {"name": "window", "type": "time_window"}
    _refused(refusals.SCHEMA_VALIDATION, {**AFFINITY_TO, "parameters": [*AFFINITY_TO["parameters"], window]})
    nan = {"name": "threshold", "type": "number", "default": "NaN"}
    _refused(refusals.SCHEMA_VALIDATION, {**AFFINITY_TO, "parameters": [AFFINITY_TO["parameters"][0], nan]})
    enum = {"name": "tier", "type": "enum", "allowedValues": ["gold", "silver"], "default": "bronze"}
    _refused(refusals.OUT_OF_BOUNDS, {**AFFINITY_TO, "parameters": [*AFFINITY_TO["parameters"], enum]})


def test_exact_decimal_parameters_survive_storage() -> None:
    precise = {"name": "threshold", "type": "number", "default": "0.30000000000000000001"}
    doc = {**AFFINITY_TO, "parameters": [AFFINITY_TO["parameters"][0], precise], "presets": {}}
    segment = _catalog().create_segment("N1", doc)
    assert segment.parameters[1].default == Decimal("0.30000000000000000001")


def test_quoted_sql_column_and_bare_column_in_one_predicate() -> None:
    body = parse_sql_predicate('"order" >= 100 AND amt = 1', quoted_columns=True)
    assert [condition.field for condition in body.conditions] == ["order", "amt"]


def test_quoted_sql_columns_do_not_allow_double_quoted_values() -> None:
    with pytest.raises(refusals.ModelError) as caught:
        parse_sql_predicate('"order" = "x"', quoted_columns=True)
    assert caught.value.code == refusals.UNSUPPORTED_SYNTAX


def test_bodies_stored_as_ast_roundtrip_fixed_point() -> None:
    ast = parse_sql_predicate("status = 'it''s' AND amount > 10.50 AND paid = TRUE AND tier <> :tier")
    text = render_sql(ast)
    assert text == "status = 'it''s' AND amount > 10.50 AND paid = TRUE AND tier <> :tier"
    assert parse_sql_predicate(text) == ast
    stored = json.dumps(encode_body(decode_body({"sql": {"predicate": text}})))
    assert "'it''s'" not in stored
    assert decode_body(json.loads(stored)) == ast


@pytest.mark.parametrize(
    "text",
    [
        "status = 'a' OR status = 'b'",
        "amount > (SELECT 1)",
        "status = 'a'; DROP TABLE x",
        "lower(status) = 'a'",
        "status LIKE 'a%'",
        "status = ",
        "",
    ],
)
def test_text_outside_the_grammar_is_unsupported_syntax(text: str) -> None:
    with pytest.raises(refusals.ModelError) as caught:
        parse_sql_predicate(text)
    assert caught.value.code == refusals.UNSUPPORTED_SYNTAX


def test_graph_body_is_typed_and_checked() -> None:
    body = decode_body(GRAPH_BODY)
    assert encode_body(body) == GRAPH_BODY
    unbound = {"sparql": {**GRAPH_BODY["sparql"], "filters": [{"var": "nope", "op": "GTE", "value": {"param": "x"}}]}}
    with pytest.raises(refusals.ModelError) as caught:
        decode_body(unbound)
    assert caught.value.code == "unbound_variable"
    disconnected = {"sparql": {**GRAPH_BODY["sparql"], "memberVariable": "m"}}
    with pytest.raises(refusals.ModelError) as caught:
        decode_body(disconnected)
    assert caught.value.code == "disconnected_body"
    nested = {"sparql": {**GRAPH_BODY["sparql"], "pattern": [{"select": "x"}]}}
    with pytest.raises(refusals.ModelError) as caught:
        decode_body(nested)
    assert caught.value.code == refusals.UNDECLARED_FIELD


@pytest.mark.parametrize("language", ["openCypher", "gremlin", "SQL"])
def test_unknown_or_unimplemented_body_language_refused(language: str) -> None:
    _refused(refusals.UNSUPPORTED_KIND, {**AFFINITY_TO, "body": {language: {}}})


def test_body_union_member_addition_is_additive() -> None:
    def cypher(value: object) -> object:
        return ("cypher", value)

    extended = {**BODY_CODECS, "openCypher": (cypher, lambda body: {"openCypher": body[1]})}
    sql = {"sql": {"predicate": "score >= :threshold"}}
    assert encode_body(decode_body(sql, extended)) == encode_body(decode_body(sql))
    assert encode_body(decode_body(GRAPH_BODY, extended)) == GRAPH_BODY
    assert decode_body({"openCypher": {"q": 1}}, extended) == ("cypher", {"q": 1})


DESCRIBED = {
    **AFFINITY_TO,
    "name": "topic_fans",
    "description": "Members with an affinity to the topic at or above the threshold.",
}


def test_a_segment_description_reads_back_and_is_stored_only_when_set() -> None:
    """A governed segment may carry a description, as a governed metric does."""
    catalog = _catalog()
    described = catalog.create_segment("N1", DESCRIBED)
    assert catalog.get_segment("N1", described.segment_id).description == DESCRIBED["description"]
    assert encode_segment(described)["description"] == DESCRIBED["description"]
    plain = catalog.create_segment("N1", AFFINITY_TO)
    assert plain.description is None
    assert "description" not in encode_segment(plain)


@pytest.mark.parametrize("description", ["", "   ", "\n\t", 7, None, ["text"], "x" * 2049])
def test_a_segment_description_is_a_non_empty_string_of_at_most_2048_characters(description: object) -> None:
    _refused(refusals.SCHEMA_VALIDATION, {**DESCRIBED, "description": description})


def test_a_2048_character_description_is_admitted() -> None:
    assert _catalog().create_segment("N1", {**DESCRIBED, "description": "x" * 2048}).description == "x" * 2048


# A stored graph segment from an evaluate catalog, without its id.
REAL_STORED = {
    "name": "appAffinity",
    "scope": {"entityId": "housemate"},
    "parameters": [
        {"name": "app", "type": "entity", "entityClass": "https://example.test/affinity/schema/App"},
        {"name": "minScore", "type": "number", "minimum": "0", "maximum": "1", "default": "0.5", "operator": ">"},
    ],
    "presets": {},
    "body": {
        "sparql": {
            "languageVersion": "1.1",
            "memberVariable": "member",
            "pattern": [
                {"s": {"var": "member"}, "p": "https://example.test/affinity/schema/appAffinity", "o": {"var": "a"}},
                {"s": {"var": "a"}, "p": "https://example.test/affinity/schema/target", "o": {"param": "app"}},
                {"s": {"var": "a"}, "p": "https://example.test/affinity/schema/score", "o": {"var": "score"}},
            ],
            "filters": [{"var": "score", "op": "GT", "value": {"param": "minScore"}}],
        }
    },
    "absence": "no_row_or_edge",
}


def test_a_stored_segment_without_a_description_encodes_byte_identically() -> None:
    """Decode then encode gives back the stored document, so no stored digest changes."""
    encoded = encode_segment(decode_segment(REAL_STORED, "appAffinity"))
    assert json.dumps(encoded, sort_keys=True) == json.dumps(REAL_STORED, sort_keys=True)
    described = {**REAL_STORED, "description": "Housemates with an app affinity above the threshold."}
    assert encode_segment(decode_segment(described, "appAffinity")) == described


def test_authored_predicate_refuses_double_quoted_value_at_original_offset() -> None:
    with pytest.raises(refusals.ModelError, match="unsupported text at offset 9$"):
        parse_sql_predicate('status = "completed"')
