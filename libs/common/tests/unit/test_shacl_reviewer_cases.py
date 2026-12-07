# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A review's case list for the rule screen and the regex engine, as regression tests.

(a) SPARQL screen: every listed unsafe rule is refused at the write boundary
    (``screen_shapes_turtle``) and when serve loads either published artifact
    (``shape_source._parse_and_index`` for constraints, ``_parse_rules`` for rules).
    A plain ``sh:select`` constraint is the positive control.
(b) Regex: nested-quantifier patterns are accepted and match in linear time
    through pyshacl ``sh:pattern`` and SPARQL ``REGEX`` with the engine guards
    installed; ordinary repetition patterns are accepted and enforced; a
    lookahead inside ``FILTER REGEX`` is refused at write and at load.
"""

from __future__ import annotations

import time

import pytest
from coa_common.shacl import shape_source
from coa_common.shacl.safety import UnsafeShapesError, check_pattern, install_engine_guards, screen_shapes_turtle
from pyshacl import validate as shacl_validate
from rdflib import Graph, Literal, Namespace, URIRef
from rdflib.namespace import RDF

pytestmark = pytest.mark.unit

install_engine_guards()

EX = Namespace("https://example.org/case#")
HEAD = (
    "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
    "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .\n"
    "@prefix ex: <https://example.org/case#> .\n"
)
SERVICE = "SERVICE <http://x.invalid/> { ?this ?p ?o }"

_UNSAFE = {
    "service-in-sparqlrule-construct": (
        "ex:S a sh:NodeShape ; sh:targetClass ex:C ;\n"
        '  sh:rule [ a sh:SPARQLRule ; sh:construct """CONSTRUCT { $this ex:q 1 } WHERE { '
        + SERVICE.replace("?this", "$this")
        + ' }""" ] .\n'
    ),
    "service-in-sparqltarget-select": (
        "ex:S a sh:NodeShape ;\n"
        '  sh:target [ a sh:SPARQLTarget ; sh:select """SELECT ?this WHERE { ' + SERVICE + ' }""" ] ;\n'
        "  sh:property [ sh:path ex:p ; sh:minCount 1 ] .\n"
    ),
    "untyped-sh-target-select": (
        'ex:S a sh:NodeShape ; sh:target [ sh:select """SELECT ?this WHERE { '
        + SERVICE
        + ' }""" ] ; sh:property [ sh:path ex:p ; sh:minCount 1 ] .\n'
    ),
    "unparseable-body-without-service": (
        "ex:S a sh:NodeShape ; sh:targetClass ex:C ;\n"
        '  sh:sparql [ sh:select """SELECT $this WHERE { $this ex:p ?v . FILTER( }""" ] .\n'
    ),
    "service-in-sparqlrule-with-declared-prefixes": (
        'ex:Decl sh:declare [ sh:prefix "q" ; sh:namespace "https://q.example/"^^xsd:anyURI ] .\n'
        "ex:S a sh:NodeShape ; sh:targetClass ex:C ;\n"
        '  sh:rule [ a sh:SPARQLRule ; sh:prefixes ex:Decl ; sh:construct """CONSTRUCT { $this q:q 1 } WHERE { '
        'SERVICE <http://x.invalid/> { $this q:p ?o } }""" ] .\n'
    ),
    "node-level-sparql-service-in-constraints": (
        "ex:S a sh:NodeShape ; sh:targetClass ex:C ;\n"
        '  sh:sparql [ sh:select """SELECT $this WHERE { ' + SERVICE.replace("?this", "$this") + ' }""" ] ;\n'
        "  sh:property [ sh:path ex:p ; sh:minCount 1 ] .\n"
    ),
    "insert-data": (
        "ex:S a sh:NodeShape ; sh:targetClass ex:C ;\n"
        '  sh:sparql [ sh:select """INSERT DATA { <https://example.org/case#a> <https://example.org/case#p> 1 }"""'
        " ] .\n"
    ),
    "delete-where": (
        'ex:S a sh:NodeShape ; sh:targetClass ex:C ;\n  sh:sparql [ sh:select """DELETE WHERE { ?s ?p ?o }""" ] .\n'
    ),
    "load": (
        'ex:S a sh:NodeShape ; sh:targetClass ex:C ;\n  sh:sparql [ sh:select """LOAD <http://x.invalid/g>""" ] .\n'
    ),
    "clear-all": ('ex:S a sh:NodeShape ; sh:targetClass ex:C ;\n  sh:sparql [ sh:select """CLEAR ALL""" ] .\n'),
}

_SAFE = (
    "ex:S a sh:NodeShape ; sh:targetClass ex:C ;\n"
    '  sh:sparql [ sh:select """SELECT $this WHERE { $this <https://example.org/case#p> ?v . FILTER(?v < 0) }""" ] .\n'
)


@pytest.mark.parametrize("case", sorted(_UNSAFE))
def test_unsafe_rule_is_refused_at_write(case: str) -> None:
    with pytest.raises((UnsafeShapesError, ValueError)):
        screen_shapes_turtle(HEAD + _UNSAFE[case])


@pytest.mark.parametrize(
    "parse", [shape_source._parse_and_index, shape_source._parse_rules], ids=["constraints", "rules"]
)
@pytest.mark.parametrize("case", sorted(_UNSAFE))
def test_unsafe_rule_is_refused_when_serve_loads_it(case: str, parse) -> None:
    with pytest.raises((UnsafeShapesError, ValueError)):
        parse(HEAD + _UNSAFE[case])


def test_a_plain_select_constraint_is_accepted_everywhere() -> None:
    screen_shapes_turtle(HEAD + _SAFE)
    shape_source._parse_and_index(HEAD + _SAFE)
    assert shape_source._parse_rules(HEAD + _SAFE).rule_count == 1


# ── (b) regex ────────────────────────────────────────────────────────────────

_NESTED = [r"(a+)+$", r"(a|aa)+$", r"(a|a?)+$", r"(\w+\s?)+$", r"([a-z]+)*\d$"]
_ORDINARY = [
    (r"^[a-z]+(\.[a-z]+)*$", "abc.def.gh", "abc..def"),
    (r"^[^,]+(,[^,]+)*$", "a,b,c", "a,,b"),
    (r"^/[a-z0-9-]+(/[a-z0-9-]+)*$", "/api/v1/rules", "/api//rules"),
    (r"^\w+( \w+)*$", "hello big world", "hello  world"),
]


def _pattern_shapes(pattern: str) -> Graph:
    escaped = pattern.replace("\\", "\\\\")
    return screen_shapes_turtle(
        HEAD + f'ex:S a sh:NodeShape ; sh:targetClass ex:C ; sh:property [ sh:path ex:p ; sh:pattern "{escaped}" ] .\n'
    )


def _one_value(value: str) -> Graph:
    g = Graph()
    g.add((URIRef(EX.x), RDF.type, URIRef(EX.C)))
    g.add((URIRef(EX.x), URIRef(EX.p), Literal(value)))
    return g


def _conforms(shapes: Graph, data: Graph) -> tuple[bool, float]:
    start = time.perf_counter()
    conforms, _g, _t = shacl_validate(data_graph=data, shacl_graph=shapes, inference="none", advanced=True)
    return conforms, time.perf_counter() - start


@pytest.mark.parametrize("pattern", _NESTED)
def test_nested_quantifier_pattern_is_accepted_and_matches_in_linear_time(pattern: str) -> None:
    assert check_pattern(pattern) is None
    shapes = _pattern_shapes(pattern)
    _conforms(shapes, _one_value("a"))  # warm pyshacl up so the timing is the match, not the first load
    # Only the time is asserted: whether the value matches differs by pattern
    # ("(a|a?)+$" matches the empty string at the end, the others do not match).
    _conforms_unused, seconds = _conforms(shapes, _one_value("a" * 40 + "!"))
    assert seconds < 0.1


@pytest.mark.parametrize(("pattern", "valid", "invalid"), _ORDINARY)
def test_ordinary_repetition_pattern_is_accepted_and_enforced(pattern: str, valid: str, invalid: str) -> None:
    assert check_pattern(pattern) is None
    shapes = _pattern_shapes(pattern)
    assert _conforms(shapes, _one_value(valid))[0] is True
    assert _conforms(shapes, _one_value(invalid))[0] is False


def _regex_filter_shapes(pattern: str) -> str:
    return (
        HEAD
        + "ex:S a sh:NodeShape ; sh:targetClass ex:C ;\n"
        + '  sh:sparql [ sh:select """SELECT $this WHERE { $this <https://example.org/case#p> ?v . '
        + f'FILTER(REGEX(STR(?v), "{pattern}")) }}""" ] .\n'
    )


def test_nested_quantifier_regex_in_a_sparql_filter_matches_in_linear_time() -> None:
    shapes = screen_shapes_turtle(_regex_filter_shapes("(a+)+$"))
    _conforms(shapes, _one_value("a"))
    conforms, seconds = _conforms(shapes, _one_value("a" * 40 + "!"))
    assert conforms is True  # the value does not match, so the SELECT reports nothing
    assert seconds < 0.1


@pytest.mark.parametrize("load", [screen_shapes_turtle, shape_source._parse_and_index, shape_source._parse_rules])
def test_lookahead_in_a_filter_regex_is_refused_at_write_and_load(load) -> None:
    with pytest.raises(UnsafeShapesError, match="lookahead"):
        load(_regex_filter_shapes("a(?=b)"))
