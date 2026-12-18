# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A stored graph body is always one the graph engine can load.

Create, import and update refuse a body outside the graph engine profile. That
means no literal with a datatype or a language tag (a number included: compare with a parameter instead), at most
``MAX_GRAPH_TRIPLES`` triples, no parameter as a subject, every parameter used, and triples connected to the
member. Reading a stored record is unchanged. ms-unit full proves the real compiler loads what this admits.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.bodies import decode_body, encode_body
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.compilable import MAX_GRAPH_TRIPLES
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sources import Source
from coa_common.governed_model.sparql_text import ACCEPTED_EXAMPLE, parse_sparql, render_sparql

pytestmark = pytest.mark.unit

S = "https://example.test/affinity/schema/"
NUMBER = {"type": "number", "operator": ">"}
SEGMENT: dict[str, Any] = {
    "name": "app_fans",
    "scope": {"dataset": "housemates"},
    "parameters": [{"name": "minAppScore", **NUMBER}, {"name": "minGenreScore", **NUMBER}],
    "absence": "no_row_or_edge",
    "body": {"sparql": ACCEPTED_EXAMPLE},
}


def _catalog() -> Catalog:
    c = Catalog()
    c.register_source("N1", Source("G1", "sparql", "1.1"))
    c.create_dataset(
        "N1",
        {
            "name": "housemates",
            "source": {"dataSourceId": "G1", "graphClass": f"{S}Housemate"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    return c


def _with(text: str, parameters: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    doc = copy.deepcopy(SEGMENT)
    doc["body"] = {"sparql": text}
    doc["parameters"] = parameters if parameters is not None else [{"name": "minScore", **NUMBER}]
    return doc


def _refused(doc: dict[str, Any]) -> str:
    with pytest.raises(ModelError) as raised:
        _catalog().create_segment("N1", doc)
    assert raised.value.code == refusals.UNSUPPORTED_SYNTAX, raised.value
    return str(raised.value)


SCORE = f"?member <{S}appAffinity> ?a .\n?a <{S}score> ?score .\n"


def test_the_accepted_example_has_no_literal_and_is_stored() -> None:
    assert "?appScore > ?minAppScore && ?genreScore > ?minGenreScore" in ACCEPTED_EXAMPLE
    segment = _catalog().create_segment("N1", SEGMENT)
    assert all(f.value.kind != "literal" for f in segment.body.filters)


@pytest.mark.parametrize(
    "comparison", ["?score <= 1", "?score > 0.5", '?score = "x"^^<http://example.test/t>', '?score = "x"@en']
)
def test_a_filter_with_a_literal_is_refused_and_says_to_use_a_parameter(comparison: str) -> None:
    message = _refused(_with(SCORE + f"FILTER (?score > ?minScore && {comparison})"))
    assert "use a parameter instead, such as ?score > ?minScore" in message
    assert ACCEPTED_EXAMPLE in message


@pytest.mark.parametrize(
    "obj", ['"0.5"^^<http://www.w3.org/2001/XMLSchema#decimal>', "7", '"tv"@en'], ids=["typed", "number", "lang"]
)
def test_a_triple_object_with_a_datatype_or_language_is_refused(obj: str) -> None:
    message = _refused(_with(SCORE + f"?a <{S}label> {obj} .\nFILTER (?score > ?minScore)"))
    assert "the graph engine cannot evaluate" in message


def test_a_plain_string_object_is_stored() -> None:
    _catalog().create_segment("N1", _with(SCORE + f'?a <{S}label> "tv" .\nFILTER (?score > ?minScore)'))


def test_the_triple_limit_is_named() -> None:
    def chain(n: int) -> str:
        return "".join(f"?member <{S}p{i}> ?v{i} .\n" for i in range(n)) + SCORE + "FILTER (?score > ?minScore)"

    _catalog().create_segment("N1", _with(chain(MAX_GRAPH_TRIPLES - 2)))
    message = _refused(_with(chain(MAX_GRAPH_TRIPLES - 1)))
    assert f"at most {MAX_GRAPH_TRIPLES} triple patterns" in message


def test_a_parameter_as_a_subject_is_refused() -> None:
    _refused(_with(SCORE + f"?minScore <{S}p> ?score .\nFILTER (?score > ?minScore)"))


def test_a_declared_parameter_the_body_never_uses_is_refused() -> None:
    parameters = [{"name": "minScore", **NUMBER}, {"name": "maxScore", "type": "number"}]
    assert "?maxScore" in _refused(_with(SCORE + "FILTER (?score > ?minScore)", parameters))


def test_triples_not_connected_to_the_member_are_refused() -> None:
    _refused(_with(SCORE + f"?x <{S}p> ?y .\nFILTER (?score > ?minScore)"))


def test_an_http_iri_without_a_host_is_refused() -> None:
    _refused(_with(SCORE + "?a <http:nohost> ?z .\nFILTER (?score > ?minScore)"))


def test_an_update_to_an_uncompilable_body_is_refused_and_the_stored_revision_kept() -> None:
    catalog = _catalog()
    segment = catalog.create_segment("N1", SEGMENT)
    with pytest.raises(ModelError) as raised:
        catalog.update(
            "N1", "segment", segment.segment_id, _with(SCORE + "FILTER (?score > ?minScore && ?score <= 1)"), 1, "P"
        )
    assert raised.value.code == refusals.UNSUPPORTED_SYNTAX
    assert catalog.get_segment("N1", segment.segment_id).revision == 1


def test_member_must_anchor_outgoing_edges_but_helpers_can_have_incoming_edges() -> None:
    incoming = f"?related <{S}region> ?member .\n"
    assert "member" in _refused(_with(SCORE + incoming + "FILTER (?score > ?minScore)"))
    helper = f"?related <{S}region> ?a .\n"
    _catalog().create_segment("N1", _with(SCORE + helper + "FILTER (?score > ?minScore)"))


COUNTED = (
    f"{{ SELECT ?member WHERE {{ ?member <{S}appAffinity> ?a }} GROUP BY ?member "
    "HAVING (COUNT(DISTINCT ?a) > ?minApps) }"
)


def test_a_count_body_whose_threshold_is_its_only_parameter_is_stored_and_renders_back() -> None:
    catalog = _catalog()
    stored = catalog.create_segment("N1", _with(COUNTED, [{"name": "minApps", **NUMBER}]))
    body = catalog.get_segment("N1", stored.segment_id).body
    assert body.count is not None and body.count.param == "minApps"
    assert parse_sparql(render_sparql(body), "member", {"minApps"}) == encode_body(body)["sparql"]


def test_a_count_body_still_parses_and_renders_back_to_its_tree() -> None:
    tree = parse_sparql(COUNTED, "member", {"minApps"})
    body = decode_body({"sparql": tree})
    assert body.count is not None and body.count.param == "minApps"
    assert parse_sparql(render_sparql(body), "member", {"minApps"}) == encode_body(body)["sparql"]


def test_a_count_threshold_that_is_not_a_number_is_refused() -> None:
    enum = {"name": "minApps", "type": "enum", "allowedValues": ["a", "b"], "operator": ">"}
    assert "?minApps" in _refused(_with(COUNTED, [enum]))


def test_a_count_body_on_a_sql_dataset_is_refused_at_write() -> None:
    catalog = Catalog()
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "shop.customers"},
            "primaryKey": ["customer_id"],
            "fields": [{"name": "customer_id", "datatype": "string"}],
        },
    )
    doc = _with(COUNTED, [{"name": "minApps", **NUMBER}]) | {"scope": {"dataset": "customers"}}
    with pytest.raises(ModelError, match="body language does not match"):
        catalog.create_segment("N1", doc)
