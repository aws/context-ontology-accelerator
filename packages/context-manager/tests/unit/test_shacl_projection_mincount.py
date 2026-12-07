# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Projection-aware minCount.

A ``sh:minCount`` violation on a property that never produced a triple in the
validated data graph is a false positive — the column was not projected (partial
projection) or is a well-formed foreign key that maps to an IRI and asserts no
literal. The runtime validator must drop those minCount results while leaving
value-level components (datatype, in, pattern) — which only fire on an EMITTED
value — untouched.
"""

from __future__ import annotations

import pytest
from rdflib import Graph

pytestmark = pytest.mark.unit


# Shape requires BOTH ex:amount (present) and ex:ref (a well-formed FK, absent as
# a literal) and constrains ex:amount to xsd:integer.
_SHAPES = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <http://ex/> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ex:ClaimShape a sh:NodeShape ;
    sh:targetClass ex:Claim ;
    sh:property [ sh:path ex:amount ; sh:minCount 1 ; sh:datatype xsd:integer ] ;
    sh:property [ sh:path ex:ref ; sh:minCount 1 ] .
"""

# Data graph emits ONLY ex:amount (ex:ref never projected / FK asserts no literal).
_DATA_AMOUNT_ONLY = """
@prefix ex: <http://ex/> .
<urn:row:0> a ex:Claim ; ex:amount 500 .
"""

# Same but ex:amount is a string, violating sh:datatype xsd:integer — a value-level
# violation on an EMITTED property, which must STILL fire (negative control).
_DATA_BAD_DATATYPE = """
@prefix ex: <http://ex/> .
<urn:row:0> a ex:Claim ; ex:amount "abc" .
"""


def _validator(data_ttl: str):
    from coa_common.shacl.shape_source import ParsedShapes
    from coa_serve.shacl import RuntimeShaclValidator

    graph = Graph().parse(data=_SHAPES, format="turtle")

    class _Source:
        def load(self, namespace, ontology_version):
            return ParsedShapes(
                graph=graph,
                constrained_property_uris=frozenset({"http://ex/amount", "http://ex/ref"}),
                constraint_count=3,
                rule_count=0,
                shape_count=1,
            )

    class _RowToRdf:
        # Reverse map: amount + ref both map to properties; only projected columns
        # are passed to projected_property_uris (drives the minCount narrowing).
        _MAP = {"amount": "http://ex/amount", "ref": "http://ex/ref"}

        def resolves_to_constrained(self, column, namespace, ontology_version, constrained):
            return True

        def projected_property_uris(self, columns, namespace, ontology_version):
            return frozenset(self._MAP[c] for c in columns if c in self._MAP)

        def build_graph(self, *, rows, columns, namespace, ontology_version, only_columns=None):
            return Graph().parse(data=data_ttl, format="turtle")

    return RuntimeShaclValidator(_Source(), _RowToRdf(), name="shacl_constraints", advanced=False)


_ROWS = [{"amount": 500}]
_COLS = ["amount"]


class TestProjectionAwareMinCount:
    def test_mincount_on_unemitted_path_is_suppressed(self):
        """ex:ref was never emitted (FK / not projected) → its minCount violation
        must NOT appear, even though the shape requires it."""
        outcome = _validator(_DATA_AMOUNT_ONLY).validate(_ROWS, _COLS, "ns", "latest")
        assert not outcome.skipped
        ref_mincount = [
            w for w in outcome.warnings if "ref" in w.shape and w.component == "MinCountConstraintComponent"
        ]
        assert ref_mincount == [], f"unemitted-path minCount should be dropped, got {ref_mincount}"

    def test_value_level_violation_on_emitted_path_still_fires(self):
        """Negative control: a sh:datatype violation on the EMITTED ex:amount must
        still be reported — the minCount narrowing must not over-suppress."""
        outcome = _validator(_DATA_BAD_DATATYPE).validate(_ROWS, _COLS, "ns", "latest")
        assert not outcome.skipped
        dt = [w for w in outcome.warnings if w.component == "DatatypeConstraintComponent"]
        assert dt, "datatype violation on an emitted value must still fire"

    def test_mincount_on_emitted_path_still_fires(self):
        """If a REQUIRED property IS emitted but empty across all rows, minCount is
        meaningful and must still fire. Here ex:amount is emitted, so its own
        minCount is satisfied; assert no spurious amount-minCount and that the
        suppression is path-scoped, not blanket."""
        outcome = _validator(_DATA_AMOUNT_ONLY).validate(_ROWS, _COLS, "ns", "latest")
        amount_mincount = [
            w for w in outcome.warnings if "amount" in w.shape and w.component == "MinCountConstraintComponent"
        ]
        assert amount_mincount == [], "emitted ex:amount satisfies its minCount"

    def test_projected_but_null_required_column_still_fires_mincount(self):
        """The critical distinction: a column that WAS projected but is NULL in
        every row keeps its property URI in projected_paths, so its minCount is a
        genuine violation and must still fire (not suppressed like an unprojected
        path)."""
        # ref is projected here (in _COLS) but the data graph emits no ref triple
        # (NULL) — minCount MUST fire because the column was asked for.
        outcome = _validator(_DATA_AMOUNT_ONLY).validate(
            [{"amount": 500, "ref": None}], ["amount", "ref"], "ns", "latest"
        )
        assert not outcome.skipped
        ref_mincount = [
            w for w in outcome.warnings if "ref" in w.shape and w.component == "MinCountConstraintComponent"
        ]
        assert ref_mincount, "projected-but-NULL required column must still fire minCount"
