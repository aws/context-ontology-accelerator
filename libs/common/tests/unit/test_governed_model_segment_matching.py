# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A segment's matching words (triggers, synonyms) and a parameter's value synonyms: admitted, stored, round-tripped.

They are the vocabulary the Tier 1 matcher reads for SQL and graph segments alike, so both bodies take them.
"""

from __future__ import annotations

import copy

import pytest
from coa_common.governed_model.refusals import SCHEMA_VALIDATION, ModelError
from coa_common.governed_model.segments import MATCHING_WORDS_MAX, SegmentMatching, decode_segment, encode_segment

pytestmark = pytest.mark.unit

GENRES = ["Jazz", "Rock", "Hip Hop/Rap"]
SQL_SEGMENT = {
    "name": "bought_genre",
    "scope": {"dataset": "purchase_lines"},
    "parameters": [{"name": "genre", "type": "enum", "allowedValues": GENRES, "operator": "="}],
    "absence": "no_row_or_edge",
    "body": {"sqlText": "genre = :genre"},
}
GRAPH_SEGMENT = {
    "name": "bought_genre",
    "scope": {"entityId": "customer"},
    "parameters": [{"name": "genre", "type": "entity", "entityClass": "https://example.test/Genre"}],
    "absence": "no_row_or_edge",
    "body": {
        "sparql": {
            "languageVersion": "1.1",
            "memberVariable": "member",
            "text": "?member <https://example.test/purchased> ?l . ?l <https://example.test/genre> ?genre",
        }
    },
}


def _with(doc: dict, *, matching: dict | None = None, value_synonyms: dict | None = None) -> dict:
    out = copy.deepcopy(doc)
    if matching is not None:
        out["matching"] = matching
    if value_synonyms is not None:
        out["parameters"][0]["valueSynonyms"] = value_synonyms
    return out


@pytest.mark.parametrize("doc", [SQL_SEGMENT, GRAPH_SEGMENT], ids=["sql", "graph"])
def test_matching_words_are_admitted_and_round_trip_on_both_bodies(doc: dict) -> None:
    authored = _with(doc, matching={"triggers": ["bought", "listens to"], "synonyms": ["genre buyers"]})
    segment = decode_segment(authored, "S1")
    assert segment.matching == SegmentMatching(triggers=("bought", "listens to"), synonyms=("genre buyers",))
    assert encode_segment(segment)["matching"] == {"triggers": ["bought", "listens to"], "synonyms": ["genre buyers"]}
    assert decode_segment(encode_segment(segment), "S1") == segment


def test_a_segment_without_matching_words_encodes_exactly_as_before() -> None:
    assert "matching" not in encode_segment(decode_segment(SQL_SEGMENT, "S1"))


def test_value_synonyms_map_an_alias_to_an_allowed_value() -> None:
    segment = decode_segment(_with(SQL_SEGMENT, value_synonyms={"rap": "Hip Hop/Rap", "hip hop": "Hip Hop/Rap"}), "S1")
    assert segment.parameters[0].value_synonyms == {"rap": "Hip Hop/Rap", "hip hop": "Hip Hop/Rap"}
    stored = encode_segment(segment)["parameters"][0]
    assert stored["valueSynonyms"] == {"rap": "Hip Hop/Rap", "hip hop": "Hip Hop/Rap"}


def test_an_entity_parameter_value_synonym_names_a_member_iri() -> None:
    iri = "https://example.test/genre/2"
    segment = decode_segment(_with(GRAPH_SEGMENT, value_synonyms={"jazz music": iri}), "S1")
    assert segment.parameters[0].value_synonyms == {"jazz music": iri}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"matching": {"triggers": ["bought", " "]}}, "blank phrase"),
        ({"matching": {"triggers": ["Bought", "bought "]}}, "segment.matching.triggers"),
        ({"matching": {"triggers": [f"word{i}" for i in range(MATCHING_WORDS_MAX + 1)]}}, "more than"),
        ({"matching": {"verbs": ["bought"]}}, "verbs"),
        ({"value_synonyms": {"rap": "K-Pop"}}, "not an allowed value"),
        ({"value_synonyms": {"rap": "Hip Hop/Rap", "RAP": "Hip Hop/Rap"}}, "valueSynonyms"),
    ],
    ids=["blank", "duplicate-ignoring-case", "too-many", "unknown-member", "value-not-allowed", "duplicate-alias"],
)
def test_ill_formed_matching_words_are_refused(change: dict, message: str) -> None:
    doc = _with(SQL_SEGMENT, matching=change.get("matching"), value_synonyms=change.get("value_synonyms"))
    with pytest.raises(ModelError) as caught:
        decode_segment(doc, "S1")
    assert message in str(caught.value)


def test_value_synonyms_on_a_number_parameter_are_refused() -> None:
    doc = copy.deepcopy(SQL_SEGMENT)
    doc["parameters"].append(
        {"name": "minAmount", "type": "number", "minimum": "0", "operator": ">", "valueSynonyms": {"a lot": "10"}}
    )
    doc["body"] = {"sqlText": "genre = :genre AND amount > :minAmount"}
    with pytest.raises(ModelError) as caught:
        decode_segment(doc, "S1")
    assert caught.value.code == SCHEMA_VALIDATION and "enum and entity parameters only" in str(caught.value)
