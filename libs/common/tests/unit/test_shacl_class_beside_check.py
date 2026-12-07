# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""sh:class / sh:nodeKind beside a checked component must not fail correct rows at serve.

A result row carries every value as a literal, so sh:class and sh:nodeKind fail
on every row. Serve drops them from every shape it keeps, and keeps checking
the shape's other components.
"""

from __future__ import annotations

import pytest
from coa_common.shacl import RuntimeShaclValidator
from coa_common.shacl.shape_source import _parse_and_index
from rdflib import RDF, Graph, Literal, URIRef
from rdflib.namespace import SH, XSD

pytestmark = pytest.mark.unit

EX = "https://example.org/t#"

_SHAPES = f"""@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<{EX}S> a sh:NodeShape ; sh:targetClass <{EX}Claim> ; sh:nodeKind sh:IRI ;
  sh:property [ sh:path <{EX}trust> ; sh:minCount 1 ; sh:class <{EX}Trust> ; sh:nodeKind sh:IRI ] ,
              [ sh:path <{EX}amount> ; sh:datatype xsd:integer ; sh:class <{EX}Money> ] .
"""


class _Source:
    def __init__(self, shapes):
        self._shapes = shapes

    def load(self, namespace, ontology_version):
        return self._shapes


def _row(amount):
    g = Graph()
    row = URIRef("urn:row:0")
    g.add((row, RDF.type, URIRef(EX + "Claim")))
    g.add((row, URIRef(EX + "trust"), Literal("TR-1", datatype=XSD.string)))
    g.add((row, URIRef(EX + "amount"), amount))
    return g


def test_serve_drops_class_and_node_kind_from_shapes_it_keeps():
    shapes = _parse_and_index(_SHAPES)
    assert (None, SH["class"], None) not in shapes.graph
    assert (None, SH.nodeKind, None) not in shapes.graph
    assert shapes.constraint_count == 2  # sh:minCount and sh:datatype still run


def test_a_correct_row_passes_and_a_wrong_value_still_fails():
    validator = RuntimeShaclValidator(_Source(_parse_and_index(_SHAPES)), None)  # type: ignore[arg-type]
    ok = validator.validate_graph(_row(Literal(5)), "ns", "v1")
    assert ok.warnings == []
    bad = validator.validate_graph(_row(Literal("five", datatype=XSD.string)), "ns", "v1")
    assert [w.component for w in bad.warnings] == ["DatatypeConstraintComponent"]
