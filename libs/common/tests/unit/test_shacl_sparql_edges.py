# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SPARQL screen edges: prefix declarations, the prefix set, property paths and join scopes."""

from __future__ import annotations

import pytest
from coa_common.shacl.safety import UnsafeShapesError, _check_paths, screen_shapes_turtle
from rdflib import URIRef, Variable
from rdflib.paths import SequencePath

pytestmark = pytest.mark.unit

HEAD = (
    "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
    "@prefix ex: <http://ex.org/o#> .\n"
    "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .\n"
    "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
)


def _select(query: str, extra: str = "") -> str:
    return HEAD + extra + f'ex:S a sh:NodeShape ; sh:targetClass ex:Order ; sh:sparql [ sh:select """{query}""" ] .\n'


def _declared(prefix: str, namespace: str) -> str:
    return (
        HEAD
        + f'ex:D a owl:Ontology ; sh:declare [ sh:prefix "{prefix}" ; sh:namespace "{namespace}"^^xsd:anyURI ] .\n'
        + "ex:S a sh:NodeShape ; sh:targetClass ex:Order ; sh:sparql [ sh:prefixes ex:D ; "
        + f'sh:select """SELECT $this WHERE {{ $this {prefix}:p ?v }}""" ] .\n'
    )


@pytest.mark.parametrize(
    ("prefix", "namespace", "reason"),
    [
        ("q", "http://q.example/> . } SELECT * WHERE { ?s ?p ?o", "not an absolute IRI"),
        ("q", "relative/path#", "not an absolute IRI"),
        ("q", "http://q.example/\\u0020x#", "not an absolute IRI"),
        ("bad name", "http://q.example/", "plain prefix name"),
    ],
)
def test_prefix_declarations_must_be_a_name_and_an_absolute_iri(prefix, namespace, reason):
    with pytest.raises(UnsafeShapesError, match=reason):
        screen_shapes_turtle(_declared(prefix, namespace))


def test_a_prefix_declared_with_two_namespaces_is_refused():
    extra = 'ex:D2 a owl:Ontology ; sh:declare [ sh:prefix "q" ; sh:namespace "http://other.example/"^^xsd:anyURI ] .\n'
    with pytest.raises(UnsafeShapesError, match="two different namespaces"):
        screen_shapes_turtle(_declared("q", "http://q.example/") + extra)


def test_the_screen_resolves_prefixes_as_pyshacl_does():
    """pyshacl adds every owl:Ontology's declarations to a holder that is not one; @prefix lines are not used.

    Here the document binds ``f:`` to the XSD namespace (whose functions are
    allowed) while an ontology in the graph declares ``f:`` elsewhere. pyshacl
    runs ``f:fn`` as ``<http://elsewhere.example/fn>``, so the screen must too.
    """
    ttl = (
        HEAD
        + "@prefix f: <http://www.w3.org/2001/XMLSchema#> .\n"
        + 'ex:D1 sh:declare [ sh:prefix "ex" ; sh:namespace "http://ex.org/o#"^^xsd:anyURI ] .\n'
        + 'ex:D2 a owl:Ontology ; sh:declare [ sh:prefix "f" ; '
        + 'sh:namespace "http://elsewhere.example/"^^xsd:anyURI ] .\n'
        + "ex:S a sh:NodeShape ; sh:targetClass ex:Order ; sh:sparql [ sh:prefixes ex:D1 ; "
        + 'sh:select """SELECT $this WHERE { $this ex:p ?v . FILTER(f:fn(?v)) }""" ] .\n'
    )
    with pytest.raises(UnsafeShapesError, match="http://elsewhere.example/fn"):
        screen_shapes_turtle(ttl)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT $this WHERE { $this ex:p* ?o }",
        "SELECT $this WHERE { ?o ^ex:p+ $this }",
        "SELECT $this WHERE { $this ex:a ?x . ?x (ex:p|ex:q)/ex:r ?y }",
        "SELECT $this WHERE { $this ex:a ?x . FILTER NOT EXISTS { ?x ex:b ?y } }",
        "SELECT $this WHERE { $this ex:a ?x . OPTIONAL { ?x ex:b ?y } }",
        "SELECT $this WHERE { $this ex:a ?x . "
        "{ SELECT $this (COUNT(?l) AS ?n) WHERE { $this ex:l ?l } GROUP BY $this } }",
    ],
)
def test_safe_paths_and_joined_scopes_are_accepted(query):
    screen_shapes_turtle(_select(query))


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        ("SELECT $this WHERE { $this ex:a ?x . ?y ex:p* ?z . ?x ex:b ?y }", "must start or end at"),
        ("SELECT $this WHERE { $this (ex:p*)+ ?o }", "inside another repetition"),
        ("SELECT $this WHERE { $this (ex:p|ex:q*)* ?o }", "inside another repetition"),
        ("SELECT $this WHERE { $this ex:a ?x . OPTIONAL { ?q ex:b ?r } }", "cartesian product"),
        ("SELECT $this WHERE { $this ex:a ?x . FILTER EXISTS { ?q ex:b ?r } }", "cartesian product"),
        # The subquery's ?x is its own variable: only $this is projected, and its
        # patterns never bind $this, so it joins nothing outside.
        ("SELECT $this WHERE { $this ex:a ?x . { SELECT $this WHERE { ?y ex:b ?x } } }", "cartesian product"),
    ],
)
def test_unsafe_paths_and_unjoined_scopes_are_refused(query, reason):
    with pytest.raises(UnsafeShapesError, match=reason):
        screen_shapes_turtle(_select(query))


def test_a_path_iri_with_characters_iris_may_not_contain_is_refused():
    """The SPARQL grammar already rejects these; the path check refuses them too."""
    path = SequencePath(URIRef("http://ex.org/a b"), URIRef("http://ex.org/p"))
    with pytest.raises(UnsafeShapesError, match="characters IRIs may not contain"):
        _check_paths([(Variable("this"), path, Variable("o"))])
