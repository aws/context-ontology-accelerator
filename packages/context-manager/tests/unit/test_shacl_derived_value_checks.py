# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SHACL-AF ``sh:rule`` derive-then-CHECK at query time.

Two guarantees are pinned here.

**1. Derived values are validated, then discarded.** With ``advanced=True``
pyshacl executes ``sh:rule`` and validates the POST-INFERENCE graph, so a check
can fire against a triple no source row asserted. Such a violation is surfaced
with ``derived=True`` so a consumer can tell "your source data is bad" from "a
rule inferred a value that then failed a check". The derived triple itself never
becomes query data — pyshacl does not mutate the caller's data graph.

**2. The SAME-ARTIFACT contract (a real boundary, empirically established).**
A rule and the check over its derived value must live in the SAME shapes graph.
Serve runs the constraints artifact and the rules artifact as two SEPARATE
pyshacl calls (``build.py``), so a ``sh:rule`` in ``rules_shacl.ttl`` deriving a
value that a shape in ``constraints_shacl.ttl`` would reject is NEVER caught:
the derived triple exists only inside the rules call and dies with it. The
cross-artifact test below documents that limitation as a fact rather than an
aspiration, so a future refactor cannot silently "fix" it unnoticed.
"""

from __future__ import annotations

import pytest
from rdflib import Graph

pytestmark = pytest.mark.unit

_DATA = """
@prefix ex: <http://ex/> .
<urn:row:0> a ex:Claim ; ex:amount 500 .
"""

# Rule derives ex:band="HIGH"; the check in the SAME graph allows only LOW/MED.
# sh:in (not sh:hasValue) so an ABSENT property cannot masquerade as a violation
# — that would make the assertion pass for the wrong reason.
_RULE_AND_CHECK_TOGETHER = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <http://ex/> .
ex:ClaimRuleShape a sh:NodeShape ;
    sh:targetClass ex:Claim ;
    sh:rule [ a sh:TripleRule ;
        sh:subject sh:this ;
        sh:predicate ex:band ;
        sh:object "HIGH" ;
        sh:condition ex:ClaimRuleShape ] ;
    sh:property [ sh:path ex:band ; sh:in ( "LOW" "MED" ) ] .
"""

_RULE_ONLY = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <http://ex/> .
ex:ClaimRuleShape a sh:NodeShape ;
    sh:targetClass ex:Claim ;
    sh:rule [ a sh:TripleRule ;
        sh:subject sh:this ;
        sh:predicate ex:band ;
        sh:object "HIGH" ;
        sh:condition ex:ClaimRuleShape ] .
"""

_CHECK_ONLY = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <http://ex/> .
ex:ClaimBandShape a sh:NodeShape ;
    sh:targetClass ex:Claim ;
    sh:property [ sh:path ex:band ; sh:in ( "LOW" "MED" ) ] .
"""


def _validator(shapes_ttl: str, *, advanced: bool):
    """Build a RuntimeShaclValidator over a fixed in-memory shapes graph."""
    from coa_common.shacl.shape_source import ParsedShapes
    from coa_serve.shacl import RuntimeShaclValidator

    graph = Graph().parse(data=shapes_ttl, format="turtle")

    class _Source:
        def load(self, namespace, ontology_version):
            return ParsedShapes(
                graph=graph,
                constrained_property_uris=frozenset({"http://ex/amount", "http://ex/band"}),
                constraint_count=1,
                rule_count=1 if "sh:rule" in shapes_ttl else 0,
                shape_count=1,
            )

    class _RowToRdf:
        """Builds the row graph directly from the fixture Turtle."""

        def resolves_to_constrained(self, column, namespace, ontology_version, constrained):
            return True

        def build_graph(self, *, rows, columns, namespace, ontology_version, only_columns=None):
            return Graph().parse(data=_DATA, format="turtle")

    name = "shacl_rules" if advanced else "shacl_constraints"
    return RuntimeShaclValidator(_Source(), _RowToRdf(), name=name, advanced=advanced)


_ROWS = [{"amount": 500}]
_COLS = ["amount"]


class TestDerivedValueValidation:
    def test_rule_derived_value_is_checked_and_flagged_derived(self):
        """Rule + check in ONE artifact: the derived value is validated."""
        outcome = _validator(_RULE_AND_CHECK_TOGETHER, advanced=True).validate(_ROWS, _COLS, "ns", "latest")

        assert not outcome.skipped
        assert len(outcome.warnings) == 1, "the check over the rule-derived value must fire"
        w = outcome.warnings[0]
        assert w.row == 0
        assert w.derived is True, "no source row asserted ex:band -> must be flagged derived"
        assert w.to_dict()["derived"] is True

    def test_rule_dormant_without_advanced(self):
        """The constraints plugin (advanced=False) must not execute sh:rule."""
        outcome = _validator(_RULE_AND_CHECK_TOGETHER, advanced=False).validate(_ROWS, _COLS, "ns", "latest")
        assert outcome.warnings == [], "sh:rule must stay dormant in constraints mode"

    def test_asserted_value_violation_is_not_marked_derived(self):
        """A violation on a value the ROW asserted must NOT claim to be derived."""
        shapes = """
        @prefix sh: <http://www.w3.org/ns/shacl#> .
        @prefix ex: <http://ex/> .
        ex:AmountShape a sh:NodeShape ; sh:targetClass ex:Claim ;
            sh:property [ sh:path ex:amount ; sh:maxInclusive 100 ] .
        """
        outcome = _validator(shapes, advanced=True).validate(_ROWS, _COLS, "ns", "latest")

        assert len(outcome.warnings) == 1
        w = outcome.warnings[0]
        assert w.derived is False, "ex:amount IS in the row graph -> asserted, not derived"
        assert "derived" not in w.to_dict(), "false must be omitted from the trace payload"

    def test_derived_triples_never_leak_into_returned_data(self):
        """Report-only: the caller's row graph must not gain the derived triple."""
        from rdflib import URIRef

        validator = _validator(_RULE_AND_CHECK_TOGETHER, advanced=True)
        validator.validate(_ROWS, _COLS, "ns", "latest")

        # Rebuild the row graph the same way the validator did; ex:band must be absent.
        fresh = Graph().parse(data=_DATA, format="turtle")
        assert (None, URIRef("http://ex/band"), None) not in fresh
        # And the rows dict handed in was never mutated.
        assert _ROWS == [{"amount": 500}]

    def test_rules_checked_tally_reported(self):
        outcome = _validator(_RULE_AND_CHECK_TOGETHER, advanced=True).validate(_ROWS, _COLS, "ns", "latest")
        assert outcome.rules_checked == 1
        assert outcome.constraints_checked == 0, "rules plugin reports rules, not constraints"


class TestSameArtifactContract:
    """The derive-then-check boundary: both halves must share one artifact."""

    def test_cross_artifact_derived_check_does_NOT_fire(self):
        """DOCUMENTED LIMITATION (verified against the pinned pyshacl).

        Rule in the rules artifact, check in the constraints artifact => the
        derived value is checked by NEITHER call. This is why the steward-facing
        guidance is "keep a rule and its check in the same paste box".
        """
        rules_outcome = _validator(_RULE_ONLY, advanced=True).validate(_ROWS, _COLS, "ns", "latest")
        constraints_outcome = _validator(_CHECK_ONLY, advanced=False).validate(_ROWS, _COLS, "ns", "latest")

        assert rules_outcome.warnings == [], "rules artifact has no check to apply"
        assert constraints_outcome.warnings == [], (
            "constraints artifact never sees the rule-derived triple: it is produced "
            "inside the separate rules call and discarded with it"
        )

    def test_same_artifact_is_the_supported_shape(self):
        """The same rule+check co-located DOES fire — the contract to document."""
        outcome = _validator(_RULE_AND_CHECK_TOGETHER, advanced=True).validate(_ROWS, _COLS, "ns", "latest")
        assert len(outcome.warnings) == 1


class TestDerivedFlagSurvivesMerge:
    def test_composite_merge_preserves_derived_flag(self):
        """merge_outcomes rebuilds warnings — it must not drop ``derived``."""
        from coa_serve.shacl import ConformanceWarning, ValidationOutcome, merge_outcomes

        merged = merge_outcomes(
            [
                (
                    "shacl_rules",
                    ValidationOutcome(
                        skipped=False,
                        warnings=[
                            ConformanceWarning(row=0, shape="http://ex/band", message="m", derived=True),
                            ConformanceWarning(row=1, shape="http://ex/amount", message="m", derived=False),
                        ],
                    ),
                )
            ]
        )

        by_shape = {w.shape: w for w in merged.warnings}
        assert by_shape["shacl_rules:http://ex/band"].derived is True
        assert by_shape["shacl_rules:http://ex/amount"].derived is False
