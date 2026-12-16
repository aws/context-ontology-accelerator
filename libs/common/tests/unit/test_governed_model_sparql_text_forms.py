# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Normal SPARQL pastes into a graph metric body, or is refused by name with an example.

Each accepted form is authoring syntax only: it parses to exactly the tree of its expanded text, so storage,
render_sparql, the engine and serve are unchanged. A form outside the grammar is ``unsupported_syntax`` naming the
construct, its line and column, and one accepted example (``ACCEPTED_EXAMPLE``, which itself parses).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.bodies import decode_body
from coa_common.governed_model.sparql_text import ACCEPTED_EXAMPLE, parse_sparql, render_sparql

pytestmark = pytest.mark.unit

S = "https://example.test/affinity/schema/"
APP = "https://example.test/affinity/id/app/"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
XSD = "http://www.w3.org/2001/XMLSchema#"
RENDER_FIXTURE = Path(__file__).resolve().parents[4] / "tests" / "unit" / "fixtures" / "sparql-body-render.json"
PARAMETERS = {"minScore", "minAppScore", "minGenreScore"}
PREFIXES = f"PREFIX s: <{S}>\nPREFIX app: <{APP}>\n"
EXPANDED = (
    f"?member <{S}appAffinity> ?a .\n"
    f"?a <{S}target> <{APP}streamflix> .\n"
    f"?a <{S}score> ?score .\n"
    "FILTER (?score > ?minScore)"
)


def _tree(text: str) -> dict:
    return parse_sparql(text, member_variable="member", parameters=PARAMETERS)


@pytest.mark.parametrize(
    "text, expanded",
    [
        pytest.param(
            PREFIXES + "?member s:appAffinity ?a .\n?a s:target app:streamflix .\n?a s:score ?score .\n"
            "FILTER (?score > ?minScore)",
            EXPANDED,
            id="prefix",
        ),
        pytest.param(
            f"prefix : <{S}>\n?member :appAffinity ?a .\n?a :target <{APP}streamflix> .\n?a :score ?score .\n"
            "FILTER (?score > ?minScore)",
            EXPANDED,
            id="empty-prefix-lowercase-keyword",
        ),
        pytest.param(
            f'PREFIX s: <{S}>\nPREFIX xsd: <{XSD}>\n?member s:weight "0.5"^^xsd:decimal .',
            f'?member <{S}weight> "0.5"^^<{XSD}decimal> .',
            id="prefixed-datatype",
        ),
        pytest.param(
            f"PREFIX s: <{S}>\n?member a s:Housemate .",
            f"?member <{RDF_TYPE}> <{S}Housemate> .",
            id="a",
        ),
        pytest.param(
            f"?member <{S}appAffinity> ?a .\n?a <{S}target> <{APP}streamflix> ; <{S}score> ?score .\n"
            "FILTER (?score > ?minScore)",
            EXPANDED,
            id="semicolon",
        ),
        pytest.param(
            f"?member <{S}appAffinity> ?a ;\n  <{S}housemate> ?h ; .",
            f"?member <{S}appAffinity> ?a .\n?member <{S}housemate> ?h .",
            id="semicolon-trailing",
        ),
        pytest.param(
            f"?member <{S}appAffinity> ?a , ?b .",
            f"?member <{S}appAffinity> ?a .\n?member <{S}appAffinity> ?b .",
            id="comma",
        ),
        pytest.param(
            f'?member <{S}appAffinity> ?a , ?b ; <{S}label> "x" , "y"@en .',
            f'?member <{S}appAffinity> ?a .\n?member <{S}appAffinity> ?b .\n?member <{S}label> "x" .\n'
            f'?member <{S}label> "y"@en .',
            id="comma-and-semicolon",
        ),
        pytest.param(
            f"?member <{S}score> ?score .\nFILTER (?score > ?minScore && ?score <= 1)",
            f"?member <{S}score> ?score .\nFILTER (?score > ?minScore)\nFILTER (?score <= 1)",
            id="and",
        ),
        pytest.param(
            f"?member <{S}score> ?score .\nFILTER ((?score > ?minScore) && (?score <= 1) && (?score != 0.5))",
            f"?member <{S}score> ?score .\nFILTER (?score > ?minScore)\nFILTER (?score <= 1)\nFILTER (?score != 0.5)",
            id="and-parenthesized",
        ),
        pytest.param(
            PREFIXES + "SELECT ?member WHERE {\n  ?member s:appAffinity ?a .\n  ?a s:target app:streamflix ;"
            " s:score ?score .\n  FILTER (?score > ?minScore)\n}",
            EXPANDED,
            id="select-where",
        ),
        pytest.param("select distinct ?member {\n" + EXPANDED + "\n}", EXPANDED, id="select-distinct-no-where"),
        pytest.param("{ " + EXPANDED + " }", EXPANDED, id="braces"),
        pytest.param("WHERE { " + EXPANDED + " }", EXPANDED, id="where-braces"),
        pytest.param(
            "# streamflix fans\n" + EXPANDED.replace(" .\n?a <", " . # the app\n?a <", 1) + "  # done",
            EXPANDED,
            id="comments",
        ),
        pytest.param(
            f"?member <{S}appAffinity> ?a .\n?a <{S}target> <{APP}streamflix> .\n?a <{S}score> ?score\n"
            "FILTER (?score > ?minScore)",
            EXPANDED,
            id="no-dot-before-filter",
        ),
        pytest.param("{ " + EXPANDED.replace("?score .", "?score") + " }", EXPANDED, id="no-dot-before-brace"),
    ],
)
def test_a_normal_sparql_form_parses_to_the_tree_of_its_expanded_text(text: str, expanded: str) -> None:
    assert _tree(text) == _tree(expanded)


def test_the_accepted_example_parses_and_renders_to_a_fixed_point() -> None:
    body = decode_body({"sparql": _tree(ACCEPTED_EXAMPLE)})
    assert len(body.pattern) == 6 and len(body.filters) == 2
    assert decode_body({"sparql": _tree(render_sparql(body))}) == body


def test_every_rendered_body_of_the_render_contract_parses_back_to_itself() -> None:
    """The rewritten parser still reads every text render_sparql writes (the 322 named and fuzz bodies)."""
    for case in json.loads(RENDER_FIXTURE.read_text())["cases"]:
        body = decode_body(case["body"])
        terms = [t for p in body.pattern for t in (p.s, p.o)] + [f.value for f in body.filters]
        parameters = {t.value for t in terms if t.kind == "param"}
        tree = parse_sparql(render_sparql(body), member_variable=body.member_variable, parameters=parameters)
        assert decode_body({"sparql": tree}) == body, case["name"]


def test_a_hash_inside_an_iri_or_a_string_is_not_a_comment() -> None:
    tree = _tree(f'?member <{S}label> "#1"^^<{XSD}string> .')
    assert tree["pattern"][0]["o"] == {"literal": "#1", "datatype": f"{XSD}string"}


@pytest.mark.parametrize(
    "text, construct, at",
    [
        (EXPANDED.replace("FILTER", f"OPTIONAL {{ ?a <{S}x> ?x }}\nFILTER"), "OPTIONAL", "OPTIONAL"),
        ("{ " + EXPANDED + " } UNION { " + EXPANDED + " }", "UNION", "UNION"),
        (EXPANDED + f"\nMINUS {{ ?member <{S}x> ?x }}", "MINUS", "MINUS"),
        (EXPANDED + f"\nGRAPH <{S}g> {{ ?member <{S}x> ?x }}", "GRAPH", "GRAPH"),
        (EXPANDED + f"\nSERVICE <{S}g> {{ ?member <{S}x> ?x }}", "SERVICE", "SERVICE"),
        ("{ SELECT ?member WHERE { " + EXPANDED + " } }", "a nested SELECT", "SELECT"),
        (f"?member <{S}p> {{ ?x <{S}q> ?y }}", "a nested group", "{"),
        (EXPANDED + "\nBIND (?score * 2 AS ?d)", "BIND", "BIND"),
        (EXPANDED + f"\nVALUES ?a {{ <{APP}a> }}", "VALUES", "VALUES"),
        (EXPANDED.replace("?score > ?minScore", "?score IN (0.5, 0.9)"), "IN", "IN ("),
        (EXPANDED.replace("?minScore)", "?minScore || ?score < 0.1)"), "'||' (or)", "||"),
        (EXPANDED.replace("(?score > ?minScore)", "(!(?score > ?minScore))"), "'!' (not)", "!"),
        (EXPANDED + f"\nFILTER NOT EXISTS {{ ?a <{S}x> ?x }}", "NOT", "NOT"),
        (EXPANDED + f"\nFILTER EXISTS {{ ?a <{S}x> ?x }}", "EXISTS", "EXISTS"),
        (EXPANDED + '\nFILTER regex(str(?a), "x")', "the function regex", "regex"),
        (f"?member <{S}appAffinity>/<{S}score> ?score .", "a property path", "/<"),
        (f"?member ^<{S}appAffinity> ?a .", "a property path", "^"),
        (f"?member <{S}appAffinity>* ?a .", "a property path", "*"),
        (f"?member <{S}appAffinity> [ <{S}score> ?score ] .", "a blank node", "["),
        (f"?member <{S}appAffinity> _:b .", "a blank node", "_:b"),
        (f"?member ?p ?a .\n?a <{S}score> ?score .", "a variable predicate", "?p"),
        ("SELECT (COUNT(?member) AS ?n) WHERE { " + EXPANDED + " }", "a SELECT of anything but ?member", "("),
        ("SELECT ?a WHERE { " + EXPANDED + " }", "SELECT ?a (the member variable is ?member)", "?a WHERE"),
        ("SELECT * WHERE { " + EXPANDED + " }", "a SELECT of anything but ?member", "*"),
        ("SELECT ?member WHERE { " + EXPANDED + " } LIMIT 10", "LIMIT", "LIMIT"),
        ("SELECT ?member WHERE { " + EXPANDED + " } ORDER BY ?member", "ORDER", "ORDER"),
        ("SELECT ?member WHERE { " + EXPANDED + " } GROUP BY ?a", "a GROUP BY of anything but ?member", "GROUP"),
        ("CONSTRUCT { ?member <urn:x> ?a } WHERE { " + EXPANDED + " }", "CONSTRUCT", "CONSTRUCT"),
        ("ASK { " + EXPANDED + " }", "ASK", "ASK"),
        ("DESCRIBE ?member", "DESCRIBE", "DESCRIBE"),
        (f"?member ex:appAffinity ?a .\n?a <{S}score> ?score .", "the undeclared prefix 'ex:'", "ex:"),
        (EXPANDED + f"\n?a <{S}active> true .", "the boolean true", "true"),
        (f"BASE <{S}>\n" + EXPANDED, "BASE", "BASE"),
    ],
)
def test_a_form_outside_the_grammar_is_refused_by_name_with_an_accepted_example(
    text: str, construct: str, at: str
) -> None:
    offset = text.index(at)
    line, column = text.count("\n", 0, offset) + 1, offset - (text.rfind("\n", 0, offset) + 1) + 1
    with pytest.raises(refusals.ModelError) as caught:
        _tree(text)
    message = caught.value.message
    assert caught.value.code == refusals.UNSUPPORTED_SYNTAX
    assert message.startswith(f"{construct} is not supported in a graph metric body (line {line}, column {column})")
    assert ACCEPTED_EXAMPLE in message


def test_an_unclosed_group_is_named_with_the_example() -> None:
    with pytest.raises(refusals.ModelError) as caught:
        _tree("SELECT ?member WHERE { " + EXPANDED)
    assert caught.value.code == refusals.UNSUPPORTED_SYNTAX
    assert "'}'" in caught.value.message and ACCEPTED_EXAMPLE in caught.value.message


def test_a_prefix_declared_twice_with_different_iris_is_refused() -> None:
    with pytest.raises(refusals.ModelError) as caught:
        _tree(f"PREFIX s: <{S}>\nPREFIX s: <{APP}>\n?member s:appAffinity ?a .")
    assert caught.value.code == refusals.UNSUPPORTED_SYNTAX
    assert "'s:'" in caught.value.message and "twice" in caught.value.message
