# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SPARQL bodies authored as text parse to the typed tree, with a render fixed point."""

from __future__ import annotations

import json

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.bodies import decode_body
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_common.governed_model.sparql_text import parse_sparql, render_sparql

pytestmark = pytest.mark.unit

S = "https://example.test/schema/"
TEXT = (
    f"?member <{S}affinity> ?helper .\n"
    f"?helper <{S}target> ?target .\n"
    f"?helper <{S}strength> ?value .\n"
    f'?helper <{S}label> "jazz \\"club\\""@en .\n'
    f'?helper <{S}weight> "0.5"^^<http://www.w3.org/2001/XMLSchema#decimal> .\n'
    "FILTER (?value >= ?minimum)"
)
# What the graph engine can load: the same body with a plain string label and no typed literal.
STORABLE_TEXT = TEXT.replace('"@en .', '" .').replace(
    f'?helper <{S}weight> "0.5"^^<http://www.w3.org/2001/XMLSchema#decimal> .\n', ""
)


def test_text_parses_to_the_typed_tree_and_renders_back() -> None:
    tree = parse_sparql(TEXT, member_variable="member", parameters={"target", "minimum"})
    body = decode_body({"sparql": tree})
    assert body.pattern[1].o.kind == "param"
    assert body.pattern[0].o.kind == "var"
    assert body.filters[0].value.kind == "param"
    rendered = render_sparql(body)
    again = decode_body({"sparql": parse_sparql(rendered, member_variable="member", parameters={"target", "minimum"})})
    assert again == body
    assert "FILTER" not in json.dumps(tree)


@pytest.mark.parametrize(
    "text",
    [
        f"?member <{S}p> ?x . OPTIONAL {{ ?x <{S}q> ?y }}",
        f"{{ ?member <{S}p> ?x }} UNION {{ ?member <{S}q> ?x }}",
        f"?member <{S}p>/<{S}q> ?x",
        f"?member ^<{S}p> ?x",
        "?member ex:p ?x",
        f"?member <{S}p> ?x . BIND (1 AS ?y)",
        f"?member <{S}p> ?x . VALUES ?x {{ 1 }}",
        f"?member <{S}p> ?x . FILTER (?x IN (1, 2))",
        f"?member <{S}p> {{ SELECT ?x WHERE {{ ?x <{S}q> ?y }} }}",
        "?member ?predicate ?x",
        "",
    ],
)
def test_text_outside_the_grammar_is_unsupported_syntax(text: str) -> None:
    with pytest.raises(refusals.ModelError) as caught:
        parse_sparql(text, member_variable="member", parameters=set())
    assert caught.value.code == refusals.UNSUPPORTED_SYNTAX


def test_segment_authored_as_sparql_text_is_stored_as_a_tree() -> None:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    catalog.create_dataset(
        "N1",
        {
            "name": "members",
            "source": {"dataSourceId": "G1", "graphClass": f"{S}Member"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    entity = catalog.create_entity(
        "N1", {"name": "member", "identity": {"kind": "RDF_IRI", "class": f"{S}Member", "memberVariable": "member"}}
    )
    segment = catalog.create_segment(
        "N1",
        {
            "name": "fans",
            "scope": {"entityId": entity.entity_id},
            "parameters": [
                {"name": "target", "type": "entity", "entityClass": f"{S}Topic"},
                {"name": "minimum", "type": "number", "default": "0.5"},
            ],
            "body": {"sparql": {"languageVersion": "1.1", "memberVariable": "member", "text": STORABLE_TEXT}},
        },
    )
    stored = json.loads(catalog.raw("N1", "segment", segment.segment_id))["document"]["body"]["sparql"]
    assert (
        "text" not in stored and len(stored["pattern"]) == 4 and stored["filters"][0]["value"] == {"param": "minimum"}
    )
