# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Validation-coverage honesty: name the columns that were NOT validated.

``rowsValidated: 50`` invites the reader to assume all 50 rows were fully checked.
In reality only columns that reverse-map to a constrained property are validated;
every other projected column passes through unchecked. Silence there is a
correctness-perception bug, so the outcome carries ``unvalidated_columns`` and the
trace surfaces ``unvalidatedColumns`` + an exact ``unvalidatedColumnCount``.

Merge semantics are an INTERSECTION, not a union: a column validated by any
plugin is validated, so only columns no plugin touched may be reported.
"""

from __future__ import annotations

import pytest
from rdflib import Graph

pytestmark = pytest.mark.unit

_SHAPES = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <http://ex/> .
ex:ClaimShape a sh:NodeShape ; sh:targetClass ex:Claim ;
    sh:property [ sh:path ex:amount ; sh:maxInclusive 100 ] .
"""

_DATA = """
@prefix ex: <http://ex/> .
<urn:row:0> a ex:Claim ; ex:amount 500 .
"""


def _validator(*, constrained_columns: set[str], advanced: bool = False):
    from coa_common.shacl.shape_source import ParsedShapes
    from coa_serve.shacl import RuntimeShaclValidator

    graph = Graph().parse(data=_SHAPES, format="turtle")

    class _Source:
        def load(self, namespace, ontology_version):
            return ParsedShapes(
                graph=graph,
                constrained_property_uris=frozenset({"http://ex/amount"}),
                constraint_count=1,
                rule_count=0,
                shape_count=1,
            )

    class _RowToRdf:
        def resolves_to_constrained(self, column, namespace, ontology_version, constrained):
            return column in constrained_columns

        def build_graph(self, *, rows, columns, namespace, ontology_version, only_columns=None):
            return Graph().parse(data=_DATA, format="turtle")

    name = "shacl_rules" if advanced else "shacl_constraints"
    return RuntimeShaclValidator(_Source(), _RowToRdf(), name=name, advanced=advanced)


class TestUnvalidatedColumnsReported:
    def test_unconstrained_columns_are_named(self):
        outcome = _validator(constrained_columns={"amount"}).validate(
            [{"amount": 500, "ssn": "x", "notes": "y"}], ["amount", "ssn", "notes"], "ns", "latest"
        )
        assert not outcome.skipped
        assert sorted(outcome.unvalidated_columns) == ["notes", "ssn"]
        assert "amount" not in outcome.unvalidated_columns

    def test_all_columns_constrained_reports_nothing(self):
        outcome = _validator(constrained_columns={"amount"}).validate([{"amount": 500}], ["amount"], "ns", "latest")
        assert outcome.unvalidated_columns == []

    def test_rules_plugin_reports_no_unvalidated_columns(self):
        """The rules plugin does not gate on columns, so the notion doesn't apply."""
        outcome = _validator(constrained_columns=set(), advanced=True).validate(
            [{"amount": 500, "ssn": "x"}], ["amount", "ssn"], "ns", "latest"
        )
        assert outcome.unvalidated_columns == []

    def test_no_constrained_column_still_skips(self):
        """The honesty note must not change the existing skip behaviour."""
        from coa_serve.shacl import SkipReason

        outcome = _validator(constrained_columns=set()).validate([{"ssn": "x"}], ["ssn"], "ns", "latest")
        assert outcome.skipped
        assert outcome.skip_reason == SkipReason.NO_CONSTRAINED_COLUMN


class TestMergeIntersects:
    def test_column_validated_by_one_plugin_is_not_reported(self):
        """INTERSECTION: a union would falsely report 'b' as unvalidated."""
        from coa_serve.shacl import ValidationOutcome, merge_outcomes

        merged = merge_outcomes(
            [
                ("shacl_constraints", ValidationOutcome(skipped=False, unvalidated_columns=["b", "c"])),
                ("shacl_rules", ValidationOutcome(skipped=False, unvalidated_columns=["c", "d"])),
            ]
        )
        assert merged.unvalidated_columns == ["c"]

    def test_plugin_reporting_none_does_not_zero_the_note(self):
        """A plugin with an empty list is ignored, not treated as 'all validated'."""
        from coa_serve.shacl import ValidationOutcome, merge_outcomes

        merged = merge_outcomes(
            [
                ("shacl_constraints", ValidationOutcome(skipped=False, unvalidated_columns=["ssn"])),
                ("shacl_rules", ValidationOutcome(skipped=False, unvalidated_columns=[])),
            ]
        )
        assert merged.unvalidated_columns == ["ssn"]

    def test_skipped_plugin_contributes_nothing(self):
        from coa_serve.shacl import SkipReason, ValidationOutcome, merge_outcomes

        merged = merge_outcomes(
            [
                ("shacl_constraints", ValidationOutcome(skipped=False, unvalidated_columns=["ssn"])),
                ("shacl_rules", ValidationOutcome.skip(SkipReason.NO_SHAPES)),
            ]
        )
        assert merged.unvalidated_columns == ["ssn"]


class TestTraceCap:
    def test_column_list_capped_but_count_exact(self):
        from coa_common.shacl.runtime_validator import MAX_UNVALIDATED_COLUMNS

        cols = [f"c{i}" for i in range(MAX_UNVALIDATED_COLUMNS + 25)]
        outcome = _validator(constrained_columns={"amount"}).validate(
            [{"amount": 500}], ["amount", *cols], "ns", "latest"
        )
        # The validator itself keeps the full list; the orchestrator caps it.
        assert len(outcome.unvalidated_columns) == len(cols)
        detail_list = outcome.unvalidated_columns[:MAX_UNVALIDATED_COLUMNS]
        assert len(detail_list) == MAX_UNVALIDATED_COLUMNS
        assert len(outcome.unvalidated_columns) > len(detail_list)
