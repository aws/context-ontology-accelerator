# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Rules a generated SPARQL query must follow: defects (R1 scope, R3 MINUS, R4 aggregation) and canonical forms
(R2 declared predicates, R5 counting).

Each rule is checked against a corpus of buggy queries it must flag and correct queries it must leave alone; a rule
that rejects a correct query is a regression, not a stricter check.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.clients.base import ConverseResult
from coa_serve.tier2.ontop.nl_to_sparql import NLtoSPARQL
from coa_serve.tier2.ontop.sparql_validator import ValidationResult
from coa_serve.tier2.ontop.tbox_context import TBoxContext
from coa_serve.tier2.ontop.types import VectorHit
from coa_serve.tier2.sparql.nl_to_sparql import NativeNLtoSPARQL
from coa_serve.tier2.sparql.query_rules import check
from rdflib import Graph

pytestmark = pytest.mark.unit

_P = "PREFIX ind: <http://example.org/ontology#>\nPREFIX xsd: <http://www.w3.org/2001/XMLSchema#>\n"
_IND = "http://example.org/ontology#"

# The SP-13 query: the BIND branch binds nothing, so ?genre joins every housemate with any genre affinity.
_SP13 = (
    "SELECT (COUNT(DISTINCT ?h) AS ?n) WHERE { ?h a ind:Housemate ; ind:hasGenreAffinity ?aff . "
    '{ ?aff ?p ?genre . } UNION { BIND(?aff AS ?genre) } ?genre a ind:Genre ; ind:genreLabel "Comedy" . }'
)
_SP13_FIXED = (
    "SELECT (COUNT(DISTINCT ?h) AS ?housemateCount) WHERE { ?h a ind:Housemate ; ind:hasGenreAffinity ?aff . "
    '?aff ind:forGenre ?genre . ?genre ind:genreLabel "Comedy" . }'
)

SCOPE_DEFECTS = {
    "sp13_bind_in_union_branch": _SP13,
    "filter_in_nested_group_reads_outer_var": (
        "SELECT ?h WHERE { ?h ind:hasGenreAffinity ?aff ; ind:hhSize ?size . "
        "{ ?aff ind:affinityScore ?s FILTER(?s > ?size) } }"
    ),
    "bind_before_its_input_in_the_same_group": (
        "SELECT ?h ?x WHERE { BIND(?s * 2 AS ?x) ?h ind:hasGenreAffinity ?a . ?a ind:affinityScore ?s }"
    ),
    "bind_before_its_input_in_a_nested_group": (
        "SELECT ?h ?x WHERE { ?h ind:hasGenreAffinity ?a . { BIND(?s * 2 AS ?x) } ?a ind:affinityScore ?s }"
    ),
    "union_branch_filter_reads_outer_var": (
        "SELECT ?h WHERE { ?h ind:hasGenreAffinity ?a . { ?a ind:forGenre ?g FILTER(?h != ind:x) } "
        "UNION { ?a ind:forNetwork ?g } }"
    ),
    "optional_condition_reads_unknown_var": (
        "SELECT ?h WHERE { ?h ind:hasGenreAffinity ?a OPTIONAL { ?a ind:affinityScore ?s FILTER(?s > ?threshold) } }"
    ),
    "order_by_ungrouped_var": (
        "SELECT ?g (COUNT(DISTINCT ?h) AS ?housemates) WHERE { ?h ind:hasGenreAffinity ?a . "
        "?a ind:forGenre ?g ; ind:affinityScore ?s } GROUP BY ?g ORDER BY DESC(?s)"
    ),
    "subquery_filter_reads_outer_var": (
        "SELECT ?h ?top WHERE { ?h a ind:Housemate . { SELECT (MAX(?s) AS ?top) WHERE { "
        "?h2 ind:hasGenreAffinity ?a . ?a ind:affinityScore ?s FILTER(?h2 = ?h) } } }"
    ),
}

CORRECT = {
    "sp13_fixed": _SP13_FIXED,
    "optional_condition_reads_left_var": (
        "SELECT ?h ?s WHERE { ?h ind:hhSize ?size ; ind:hasGenreAffinity ?a "
        "OPTIONAL { ?a ind:affinityScore ?s FILTER(?s > ?size) } }"
    ),
    "not_exists_reads_outer_var": (
        "SELECT ?h WHERE { ?h a ind:Housemate FILTER NOT EXISTS { ?h ind:hasGenreAffinity ?a } }"
    ),
    "exists_inside_an_expression": (
        "SELECT ?h WHERE { ?h a ind:Housemate ; ind:hhSize ?n "
        "FILTER(?n > 2 && EXISTS { ?h ind:hasNetworkAffinity ?x }) }"
    ),
    "bind_chain": (
        "SELECT ?h ?pct WHERE { ?h ind:hasGenreAffinity ?a . ?a ind:affinityScore ?s "
        "BIND(?s * 100 AS ?p100) BIND(ROUND(?p100) AS ?pct) }"
    ),
    "having_and_order_by_alias": (
        "SELECT ?g (COUNT(DISTINCT ?h) AS ?housemates) WHERE { ?h ind:hasGenreAffinity ?a . ?a ind:forGenre ?g } "
        "GROUP BY ?g HAVING (COUNT(DISTINCT ?h) > 3) ORDER BY DESC(?housemates)"
    ),
    "order_by_aggregate_expression": (
        "SELECT ?g (COUNT(DISTINCT ?h) AS ?housemates) WHERE { ?h ind:hasGenreAffinity ?a . ?a ind:forGenre ?g } "
        "GROUP BY ?g ORDER BY DESC(COUNT(DISTINCT ?h))"
    ),
    "values_bound_types": (
        "SELECT (COUNT(DISTINCT ?a) AS ?affinityCount) WHERE { VALUES ?type { ind:GenreAffinity ind:NetworkAffinity } "
        "?a a ?type }"
    ),
    "minus_sharing_a_var": "SELECT ?h WHERE { ?h a ind:Housemate MINUS { ?h ind:hasGenreAffinity ?y } }",
    "subquery_joined_on_projection": (
        "SELECT ?h ?top WHERE { ?h a ind:Housemate . { SELECT ?h (MAX(?s) AS ?top) WHERE { "
        "?h ind:hasGenreAffinity ?a . ?a ind:affinityScore ?s } GROUP BY ?h } }"
    ),
    "group_by_expression": (
        "SELECT ?bucket (COUNT(DISTINCT ?a) AS ?affinityCount) WHERE { ?a ind:affinityScore ?s } "
        "GROUP BY (FLOOR(?s * 10) AS ?bucket)"
    ),
    "coalesce_over_optional": (
        "SELECT ?h ?score WHERE { ?h ind:hasGenreAffinity ?a OPTIONAL { ?a ind:affinityScore ?s0 } "
        "BIND(COALESCE(?s0, 0) AS ?score) }"
    ),
    "filter_before_its_triples_in_the_same_group": (
        "SELECT ?h WHERE { FILTER(?s > 0.5) ?h ind:hasGenreAffinity ?a . ?a ind:affinityScore ?s }"
    ),
    "trailing_values": (
        "SELECT ?h WHERE { ?h ind:hasNetworkAffinity ?a . ?a ind:forNetwork ?n } VALUES ?n { <http://ex/n/1> }"
    ),
    "language_filter": "SELECT ?l WHERE { ?g ind:genreLabel ?l FILTER(lang(?l) = '' || langMatches(lang(?l), 'en')) }",
    "property_question_projects_the_predicate": "SELECT ?p ?o WHERE { <http://ex/h/1> ?p ?o }",
    "predicate_read_by_a_filter": (
        "SELECT ?h WHERE { ?h ?p ?a FILTER(?p IN (ind:hasGenreAffinity, ind:hasNetworkAffinity)) }"
    ),
    "predicate_bound_by_values": (
        "SELECT ?h WHERE { VALUES ?p { ind:hasGenreAffinity ind:hasNetworkAffinity } ?h ?p ?a }"
    ),
}

_JOIN_PATHS = [
    {"uri": _IND + "forGenre", "domain": _IND + "GenreAffinity", "range_class": _IND + "Genre"},
    {"uri": _IND + "hasGenreAffinity", "domain": _IND + "Housemate", "range_class": _IND + "GenreAffinity"},
]


class TestCorpus:
    @pytest.mark.parametrize("name", sorted(SCOPE_DEFECTS))
    def test_a_scope_defect_is_flagged(self, name: str) -> None:
        assert "scope" in {f.rule for f in check(_P + SCOPE_DEFECTS[name])}

    @pytest.mark.parametrize("name", sorted(CORRECT))
    def test_a_correct_query_passes_every_rule(self, name: str) -> None:
        assert check(_P + CORRECT[name], _JOIN_PATHS) == []

    def test_a_minus_sharing_no_variable_is_flagged(self) -> None:
        found = check(_P + "SELECT ?h WHERE { ?h a ind:Housemate MINUS { ?x ind:hasGenreAffinity ?y } }")
        assert [f.rule for f in found] == ["minus"] and "NOT EXISTS" in found[0].message

    def test_an_unparseable_query_is_left_to_the_validator(self) -> None:
        assert check("SELECT nonsense {") == []


class TestVariablePredicate:
    def test_sp13_names_the_declared_property(self) -> None:
        found = [f for f in check(_P + _SP13, _JOIN_PATHS) if f.rule == "variable_predicate"]
        assert len(found) == 1 and f"<{_IND}forGenre>" in found[0].message

    def test_without_typed_ends_the_feedback_points_at_the_schema(self) -> None:
        found = check(_P + "SELECT ?h WHERE { ?h ?p ?a . ?a ind:affinityScore ?s }", _JOIN_PATHS)
        assert [f.rule for f in found] == ["variable_predicate"] and "declared property from the schema" in found[
            0
        ].message


class TestTheBugOnData:
    """The SP-13 query on data shaped like the customer graph: the rule rejects the wrong count, not the right one."""

    _DATA = f"""
    @prefix ind: <{_IND}> .
    ind:h1 a ind:Housemate ; ind:hasGenreAffinity ind:a1 .
    ind:h2 a ind:Housemate ; ind:hasGenreAffinity ind:a2 .
    ind:h3 a ind:Housemate ; ind:hasGenreAffinity ind:a3 .
    ind:a1 ind:forGenre ind:comedy . ind:a2 ind:forGenre ind:comedy . ind:a3 ind:forGenre ind:drama .
    ind:comedy a ind:Genre ; ind:genreLabel "Comedy" . ind:drama a ind:Genre ; ind:genreLabel "Drama" .
    """

    def _count(self, sparql: str) -> int:
        g = Graph()
        g.parse(data=self._DATA, format="turtle")
        return int(next(iter(g.query(_P + sparql)))[0])

    def test_the_rejected_query_counts_every_housemate_and_the_accepted_one_the_right_ones(self) -> None:
        assert self._count(_SP13) == 3  # every housemate with any genre affinity
        assert self._count(_SP13_FIXED) == 2
        assert check(_P + _SP13) and not check(_P + _SP13_FIXED, _JOIN_PATHS)


def _response(sparql: str) -> ConverseResult:
    return ConverseResult(text=f"```sparql\n{_P}{sparql}\n```\nConfidence: 0.8\n")


class TestTranslatorRetry:
    async def test_a_rule_finding_is_sent_back_with_the_previous_query(self) -> None:
        llm = AsyncMock()
        llm.converse.side_effect = [_response(_SP13), _response(_SP13_FIXED)]
        translator = NativeNLtoSPARQL(AsyncMock(), llm)
        tbox = TBoxContext(classes=[{"uri": _IND + "Housemate", "label": "housemate"}], properties=[])
        tbox.object_properties = list(_JOIN_PATHS)
        builder = MagicMock(build=AsyncMock(return_value=tbox), format_for_prompt=MagicMock(return_value="schema"))
        translator._tbox_builder = builder
        translator._validator = MagicMock(validate=AsyncMock(return_value=ValidationResult(valid=True)))
        hit = VectorHit(type="ontology_class", score=0.9, entity_id=_IND + "Housemate", uri=_IND + "Housemate")
        result = await translator.translate("housemates with a comedy affinity", "ns", vector_hits=[hit])
        assert result.valid and "ind:forGenre" in result.sparql
        retry_text = llm.converse.await_args_list[1].kwargs["prompt"]
        assert "not bound inside the { } group" in retry_text
        assert "Your previous query" in retry_text and "BIND(?aff AS ?genre)" in retry_text


class TestReviewCases:
    """Cases from the SPARQL review of step 1."""

    def test_ask_and_construct_project_nothing_for_r2(self) -> None:
        assert [f.rule for f in check(_P + "ASK { ind:h1 ?p ind:g1 }")] == ["variable_predicate"]
        construct = "CONSTRUCT { ?h ind:x ?g } WHERE { ?h ?p ?g }"
        assert [f.rule for f in check(_P + construct)] == ["variable_predicate"]
        assert check(_P + "CONSTRUCT { ?h ?p ?g } WHERE { ?h ?p ?g }") == []  # the template asks for ?p

    def test_select_star_projects_nothing_for_r2(self) -> None:
        assert [f.rule for f in check(_P + "SELECT * WHERE { ?h ?p ?o }")] == ["variable_predicate"]

    def test_a_variable_predicate_inside_not_exists_is_flagged(self) -> None:
        sparql = "SELECT ?h WHERE { ?h a ind:Housemate FILTER NOT EXISTS { ?h ?p ?a } }"
        assert [f.rule for f in check(_P + sparql)] == ["variable_predicate"]

    def test_a_variable_predicate_read_inside_the_exists_body_passes(self) -> None:
        sparql = (
            "SELECT ?h WHERE { ?h a ind:Housemate FILTER NOT EXISTS { ?h ?p ?a FILTER(?p = ind:hasGenreAffinity) } }"
        )
        assert check(_P + sparql) == []

    def test_a_bind_inside_exists_reading_a_never_bound_variable_is_flagged(self) -> None:
        sparql = "SELECT ?h WHERE { ?h a ind:Housemate FILTER EXISTS { ?h ind:hasGenreAffinity ?a BIND(?zz AS ?y) } }"
        assert "scope" in {f.rule for f in check(_P + sparql)}

    def test_a_not_exists_body_filter_reading_the_outer_row_passes(self) -> None:
        sparql = (
            "SELECT ?h WHERE { ?h a ind:Housemate ; ind:hhSize ?n "
            "FILTER NOT EXISTS { ?h ind:hasGenreAffinity ?a . ?a ind:affinityScore ?s FILTER(?s > ?n) } }"
        )
        assert check(_P + sparql) == []

    def test_order_by_after_group_by_says_group_key(self) -> None:
        (finding,) = check(_P + SCOPE_DEFECTS["order_by_ungrouped_var"])
        assert "not a group key" in finding.message

    def test_an_ungrouped_variable_in_having_is_flagged(self) -> None:
        sparql = (
            "SELECT ?g (COUNT(DISTINCT ?h) AS ?n) WHERE { ?h ind:hasGenreAffinity ?a . ?a ind:forGenre ?g ; "
            "ind:affinityScore ?s } GROUP BY ?g HAVING (?s > 0.5)"
        )
        assert "aggregation" in {f.rule for f in check(_P + sparql)}

    def test_a_path_declared_on_a_superclass_is_suggested_for_a_subclass_end(self) -> None:
        paths = [{"uri": _IND + "affinityOf", "domain": _IND + "Affinity", "range_class": _IND + "Housemate"}]
        sparql = "SELECT ?h WHERE { ?a a ind:GenreAffinity . ?a ?p ?h . ?h a ind:Housemate }"
        (finding,) = check(_P + sparql, paths, {_IND + "Affinity": (_IND + "GenreAffinity",)})
        assert f"<{_IND}affinityOf>" in finding.message

    def test_findings_carry_their_kind(self) -> None:
        kinds = {f.rule: f.defect for f in check(_P + _SP13, _JOIN_PATHS)}
        assert kinds == {"scope": True, "variable_predicate": False}


class TestTranslatorFinalAttempt:
    async def _translate(self, responses: list[str]):
        llm = AsyncMock()
        llm.converse.side_effect = [_response(r) for r in responses]
        translator = NativeNLtoSPARQL(AsyncMock(), llm)
        tbox = TBoxContext(classes=[{"uri": _IND + "Housemate", "label": "housemate"}], properties=[])
        tbox.object_properties = list(_JOIN_PATHS)
        translator._tbox_builder = MagicMock(
            build=AsyncMock(return_value=tbox), format_for_prompt=MagicMock(return_value="schema")
        )
        validate = AsyncMock(return_value=ValidationResult(valid=True))
        translator._validator = MagicMock(validate=validate)
        hit = VectorHit(type="ontology_class", score=0.9, entity_id=_IND + "Housemate", uri=_IND + "Housemate")
        return await translator.translate("q", "ns", vector_hits=[hit]), llm, validate

    async def test_canonical_findings_are_waived_on_the_last_attempt(self) -> None:
        wildcard = "SELECT ?h WHERE { ?h a ind:Housemate ; ?p ?a }"
        result, llm, _ = await self._translate([wildcard] * 3)
        assert result.valid and llm.converse.await_count == 3

    async def test_a_defect_on_the_last_attempt_discards_the_query(self) -> None:
        result, _, _ = await self._translate([_SP13] * 3)
        assert not result.valid

    async def test_rules_run_before_the_validators_round_trips(self) -> None:
        _, _, validate = await self._translate([_SP13, _SP13_FIXED])
        assert validate.await_count == 1  # only the accepted query reached the validator

    async def test_each_retry_shows_only_the_latest_attempts_errors(self) -> None:
        minus = "SELECT ?h WHERE { ?h a ind:Housemate MINUS { ?x ind:hasGenreAffinity ?y } }"
        _, llm, _ = await self._translate([_SP13, minus, _SP13_FIXED])
        third = llm.converse.await_args_list[2].kwargs["prompt"]
        assert "MINUS shares no variable" in third and "not bound inside the { } group" not in third


class TestReview2Cases:
    @pytest.mark.parametrize(
        "sparql",
        [
            "SELECT * WHERE { ?g a ind:Genre . ?g ?p ?o } LIMIT 5",
            "SELECT DISTINCT * WHERE { ?g a ind:Genre . ?g ?p ?o }",
            "CONSTRUCT { ?h ind:x ?g } WHERE { ?h ?p ?g } LIMIT 10",
        ],
    )
    def test_solution_modifiers_do_not_hide_the_synthetic_projection(self, sparql: str) -> None:
        assert [f.rule for f in check(_P + sparql)] == ["variable_predicate"]

    def test_a_filter_over_a_grouped_subquery_is_not_itself_grouped(self) -> None:
        sparql = (
            "SELECT ?h WHERE { ?h a ind:Housemate . { SELECT (MAX(?s) AS ?m) WHERE { ?a ind:affinityScore ?s } } "
            "FILTER(?zz > ?m) }"
        )
        (finding,) = check(_P + sparql)
        assert "not bound inside the { } group" in finding.message


class TestStandingHint:
    async def test_the_data_source_constraint_stays_on_every_attempt(self) -> None:
        llm = AsyncMock()
        llm.converse.side_effect = [_response(_SP13), _response(_SP13_FIXED)]
        translator = NativeNLtoSPARQL(AsyncMock(), llm)
        tbox = TBoxContext(classes=[{"uri": _IND + "Housemate", "label": "housemate"}], properties=[])
        translator._validator = MagicMock(validate=AsyncMock(return_value=ValidationResult(valid=True)))
        translator._tbox_builder = MagicMock(format_for_prompt=MagicMock(return_value="schema"))
        await translator.translate(
            "q", "ns", vkg_error_hint="hasAffinity has no stored triples", previous_sparql="ASK {}", tbox_context=tbox
        )
        first, second = (c.kwargs["prompt"] for c in llm.converse.await_args_list)
        assert "hasAffinity has no stored triples" in first and "ASK {}" in first
        assert "hasAffinity has no stored triples" in second and "BIND(?aff AS ?genre)" in second

    async def test_a_waived_query_runs_at_a_lower_confidence(self) -> None:
        wildcard = "SELECT ?h WHERE { ?h a ind:Housemate ; ?p ?a }"
        clean = "SELECT ?h WHERE { ?h a ind:Housemate ; ind:hasGenreAffinity ?a }"
        results = []
        for responses in ([wildcard] * 3, [clean]):
            llm = AsyncMock()
            llm.converse.side_effect = [_response(r) for r in responses]
            translator = NativeNLtoSPARQL(AsyncMock(), llm)
            tbox = TBoxContext(classes=[{"uri": _IND + "Housemate", "label": "housemate"}], properties=[])
            translator._validator = MagicMock(validate=AsyncMock(return_value=ValidationResult(valid=True)))
            translator._tbox_builder = MagicMock(format_for_prompt=MagicMock(return_value="schema"))
            results.append(await translator.translate("q", "ns", tbox_context=tbox))
        waived, clean_result = results
        assert waived.valid and waived.confidence < clean_result.confidence


# ── R4 aggregation and R5 counting (neutral vocabulary) ───────────────────────

_EX = "http://example.org/ontology#"
_X = f"PREFIX ex: <{_EX}>\n"
_W = "WHERE { ?h ex:hasGenreAffinity ?a . ?a ex:forGenre ?g ; ex:affinityScore ?s }"
_EX_PATHS = [
    {"uri": _EX + "hasGenreAffinity", "domain": _EX + "Housemate", "range_class": _EX + "GenreAffinity"},
    {"uri": _EX + "forGenre", "domain": _EX + "GenreAffinity", "range_class": _EX + "Genre"},
]

AGGREGATION_DEFECTS = {
    "implicit_grouping_projects_a_plain_var": f"SELECT ?g (COUNT(DISTINCT ?h) AS ?housemates) {_W}",
    "projected_var_not_grouped": f"SELECT ?g ?s (COUNT(DISTINCT ?h) AS ?housemates) {_W} GROUP BY ?g",
    "select_expression_reads_an_ungrouped_var": f"SELECT ?g (MAX(?s) - ?s AS ?gap) {_W} GROUP BY ?g",
    "having_reads_an_ungrouped_var": (
        f"SELECT ?g (COUNT(DISTINCT ?h) AS ?housemates) {_W} GROUP BY ?g HAVING (?s > 0.5)"
    ),
    "group_by_alias_but_projects_its_input": (
        f"SELECT ?s (COUNT(DISTINCT ?a) AS ?affinities) {_W} GROUP BY (FLOOR(?s * 10) AS ?bucket)"
    ),
    "aggregate_only_in_order_by": f"SELECT ?g {_W} ORDER BY DESC(COUNT(DISTINCT ?h))",
    "select_star_with_group_by": f"SELECT * {_W} GROUP BY ?g",
    "subquery_projects_an_ungrouped_var": (
        "SELECT ?h ?top WHERE { ?h a ex:Housemate . { SELECT ?h ?a (MAX(?s) AS ?top) WHERE { "
        "?h ex:hasGenreAffinity ?a . ?a ex:affinityScore ?s } GROUP BY ?h } }"
    ),
    "subquery_having_reads_an_ungrouped_var": (
        "SELECT ?h WHERE { ?h a ex:Housemate . { SELECT ?h WHERE { ?h ex:hasGenreAffinity ?a . "
        "?a ex:affinityScore ?s } GROUP BY ?h HAVING (?s > 0.5) } }"
    ),
}

AGGREGATION_CORRECT = {
    "grouped_projection": f"SELECT ?g (COUNT(DISTINCT ?h) AS ?housemates) {_W} GROUP BY ?g",
    "having_on_an_aggregate": (
        f"SELECT ?g (COUNT(DISTINCT ?h) AS ?housemates) {_W} GROUP BY ?g HAVING (MAX(?s) > 0.5)"
    ),
    "having_repeats_the_aggregate": (
        f"SELECT ?g (COUNT(DISTINCT ?h) AS ?housemates) {_W} GROUP BY ?g HAVING (COUNT(DISTINCT ?h) > 3)"
    ),
    "having_on_a_group_by_alias": (
        f"SELECT ?bucket (COUNT(DISTINCT ?a) AS ?affinities) {_W} GROUP BY (FLOOR(?s * 10) AS ?bucket) "
        "HAVING (?bucket > 2)"
    ),
    "grouped_select_repeats_a_key_expression": (
        f'SELECT (STR(?g) AS ?genre) (CONCAT(STR(?g), "!") AS ?shout) (MAX(?s) AS ?top) {_W} GROUP BY ?g'
    ),
    "ungrouped_select_reads_an_earlier_alias": f'SELECT (STR(?g) AS ?genre) (CONCAT(?genre, "!") AS ?shout) {_W}',
    "select_expression_over_a_key": f"SELECT (STR(?g) AS ?genre) (MAX(?s) AS ?top) {_W} GROUP BY ?g",
    "group_by_alias_projected": (
        f"SELECT ?bucket (COUNT(DISTINCT ?a) AS ?affinities) {_W} GROUP BY (FLOOR(?s * 10) AS ?bucket)"
    ),
    "group_by_bare_expression_projected": (
        f"SELECT (STR(?g) AS ?genre) (COUNT(DISTINCT ?h) AS ?housemates) {_W} GROUP BY STR(?g)"
    ),
    "sample_of_an_ungrouped_var": f"SELECT ?g (SAMPLE(?s) AS ?anyScore) {_W} GROUP BY ?g",
    "aggregate_only_inside_the_subquery": (
        "SELECT ?h ?top WHERE { ?h a ex:Housemate . { SELECT ?h (MAX(?s) AS ?top) WHERE { "
        "?h ex:hasGenreAffinity ?a . ?a ex:affinityScore ?s } GROUP BY ?h } }"
    ),
    "implicit_grouping_ordered_by_its_alias": (
        f"SELECT (COUNT(DISTINCT ?h) AS ?housemates) {_W} ORDER BY DESC(?housemates)"
    ),
    "having_exists_names_pattern_vars": (
        f"SELECT ?g (COUNT(DISTINCT ?h) AS ?housemates) {_W} GROUP BY ?g HAVING EXISTS {{ ?g ex:genreLabel ?l }}"
    ),
    "no_aggregation": f"SELECT ?g ?s {_W}",
}

COUNT_DEFECTS = {
    "a_subject": "SELECT (COUNT(?h) AS ?housemates) WHERE { ?h ex:hasGenreAffinity ?a }",
    "a_typed_subject": "SELECT (COUNT(?h) AS ?housemates) WHERE { ?h a ex:Housemate ; ex:hasGenreAffinity ?a }",
    "the_object_of_rdf_type": "SELECT (COUNT(?t) AS ?types) WHERE { ?x a ?t }",
    "the_object_of_a_declared_object_property": (
        "SELECT (COUNT(?g) AS ?genres) WHERE { ?h a ex:Housemate ; ex:hasGenreAffinity ?a . ?a ex:forGenre ?g }"
    ),
    "inside_having": f"SELECT ?g (COUNT(DISTINCT ?h) AS ?housemates) {_W} GROUP BY ?g HAVING (COUNT(?h) > 2)",
    "inside_a_subquery": (
        "SELECT ?g ?n WHERE { ?g a ex:Genre . { SELECT ?g (COUNT(?a) AS ?n) WHERE { ?a ex:forGenre ?g } GROUP BY ?g } }"
    ),
}

COUNT_CORRECT = {
    "distinct_subject": "SELECT (COUNT(DISTINCT ?h) AS ?housemates) WHERE { ?h ex:hasGenreAffinity ?a }",
    "rows": "SELECT (COUNT(*) AS ?rows) WHERE { ?h ex:hasGenreAffinity ?a }",
    "a_literal_value": "SELECT (COUNT(?s) AS ?scores) WHERE { ?a ex:affinityScore ?s }",
    "a_label": "SELECT (COUNT(?l) AS ?labels) WHERE { ?g a ex:Genre ; ex:genreLabel ?l }",
    "distinct_inside_having": (
        f"SELECT ?g (COUNT(DISTINCT ?h) AS ?housemates) {_W} GROUP BY ?g HAVING (COUNT(DISTINCT ?h) > 2)"
    ),
    "a_bound_string": (
        "SELECT (COUNT(?name) AS ?names) WHERE { ?g a ex:Genre ; ex:genreLabel ?l BIND(STR(?l) AS ?name) }"
    ),
    "distinct_object_of_an_object_property": ("SELECT (COUNT(DISTINCT ?g) AS ?genres) WHERE { ?a ex:forGenre ?g }"),
}


class TestAggregation:
    @pytest.mark.parametrize("name", sorted(AGGREGATION_DEFECTS))
    def test_an_ungrouped_read_is_flagged(self, name: str) -> None:
        assert "aggregation" in {f.rule for f in check(_X + AGGREGATION_DEFECTS[name], _EX_PATHS)}

    @pytest.mark.parametrize("name", sorted(AGGREGATION_CORRECT))
    def test_a_well_formed_aggregation_passes_every_rule(self, name: str) -> None:
        assert check(_X + AGGREGATION_CORRECT[name], _EX_PATHS) == []

    def test_the_feedback_names_the_variable_and_the_fix(self) -> None:
        (finding,) = check(_X + AGGREGATION_DEFECTS["implicit_grouping_projects_a_plain_var"], _EX_PATHS)
        assert "?g" in finding.message and "GROUP BY ?g" in finding.message and finding.defect

    def test_a_select_alias_in_having_is_rewritten_not_refused(self) -> None:
        # Per the spec HAVING runs before the SELECT expressions (§18.2.4), so HAVING (?housemates > 3) drops every
        # group; engines differ, so it is a canonical form, waivable on the last attempt.
        (finding,) = check(_X + TestGroupedAlias.BUGGY["having_reads_a_select_alias"], _EX_PATHS)
        assert "unbound" in finding.message and "COUNT(DISTINCT ?h)" in finding.message and not finding.defect

    def test_the_select_alias_in_having_really_drops_every_group(self) -> None:
        g = Graph()
        g.parse(
            data=f"@prefix ex: <{_EX}> . ex:h1 ex:hasGenreAffinity ex:a1 . ex:h2 ex:hasGenreAffinity ex:a2 . "
            "ex:a1 ex:forGenre ex:comedy ; ex:affinityScore 1 . ex:a2 ex:forGenre ex:comedy ; ex:affinityScore 1 .",
            format="turtle",
        )
        alias = f"SELECT ?g (COUNT(DISTINCT ?h) AS ?n) {_W} GROUP BY ?g HAVING (?n > 1)"
        repeated = f"SELECT ?g (COUNT(DISTINCT ?h) AS ?n) {_W} GROUP BY ?g HAVING (COUNT(DISTINCT ?h) > 1)"
        assert len(g.query(_X + alias)) == 0 and len(g.query(_X + repeated)) == 1

    def test_order_by_an_ungrouped_var_is_reported_once(self) -> None:
        # ORDER BY is R1's (the algebra keeps it as written), so R4 does not report it again.
        sparql = f"SELECT (COUNT(DISTINCT ?h) AS ?housemates) {_W} ORDER BY DESC(?s)"
        assert [f.rule for f in check(_X + sparql, _EX_PATHS)] == ["scope"]


class TestGroupedAlias:
    """R4b: a grouped query repeats an expression instead of reading its SELECT alias (canonical form)."""

    BUGGY = {
        "having_reads_a_select_alias": (
            f"SELECT ?g (COUNT(DISTINCT ?h) AS ?housemates) {_W} GROUP BY ?g HAVING (?housemates > 3)"
        ),
        "scaled_count": f"SELECT ?g (COUNT(DISTINCT ?h) AS ?n) (?n * 2 AS ?doubled) {_W} GROUP BY ?g",
        "ratio_of_aliases": f"SELECT ?g (MAX(?s) AS ?top) (MIN(?s) AS ?low) (?top - ?low AS ?gap) {_W} GROUP BY ?g",
        "plain_alias": f"SELECT (STR(?g) AS ?k) (UCASE(?k) AS ?u) {_W} GROUP BY ?g",
    }
    CORRECT = {
        "repeated_aggregate": (
            f"SELECT ?g (COUNT(DISTINCT ?h) AS ?n) (COUNT(DISTINCT ?h) * 2 AS ?doubled) {_W} GROUP BY ?g"
        ),
        "having_repeats_the_aggregate": AGGREGATION_CORRECT["having_repeats_the_aggregate"],
        "repeated_key_expression": f"SELECT (STR(?g) AS ?k) (UCASE(STR(?g)) AS ?u) {_W} GROUP BY ?g",
        "having_on_a_group_by_alias": AGGREGATION_CORRECT["having_on_a_group_by_alias"],
        "ungrouped": AGGREGATION_CORRECT["ungrouped_select_reads_an_earlier_alias"],
    }

    @pytest.mark.parametrize("name", sorted(BUGGY))
    def test_reading_an_alias_in_a_grouped_query_is_a_canonical_finding(self, name: str) -> None:
        found = check(_X + self.BUGGY[name], _EX_PATHS)
        assert {f.rule for f in found} == {"grouped_alias"} and not any(f.defect for f in found)
        assert "unbound" in found[0].message

    @pytest.mark.parametrize("name", sorted(CORRECT))
    def test_repeating_the_expression_or_not_grouping_passes(self, name: str) -> None:
        assert check(_X + self.CORRECT[name], _EX_PATHS) == []

    def test_the_fix_names_the_aggregate_or_the_expression(self) -> None:
        (aggregate,) = check(_X + self.BUGGY["scaled_count"], _EX_PATHS)
        assert "aggregate expression instead: COUNT(DISTINCT ?h)" in aggregate.message
        (plain,) = check(_X + self.BUGGY["plain_alias"], _EX_PATHS)
        assert "expression that defines it" in plain.message

    def test_the_plain_alias_really_is_unbound_in_rdflib(self) -> None:
        g = Graph()
        g.parse(data=f"@prefix ex: <{_EX}> . ex:a1 ex:forGenre ex:comedy .", format="turtle")
        (row,) = g.query(_X + "SELECT (STR(?g) AS ?k) (UCASE(?k) AS ?u) WHERE { ?a ex:forGenre ?g } GROUP BY ?g")
        assert row.u is None


class TestCounting:
    @pytest.mark.parametrize("name", sorted(COUNT_DEFECTS))
    def test_a_plain_count_of_a_node_is_flagged(self, name: str) -> None:
        assert "count" in {f.rule for f in check(_X + COUNT_DEFECTS[name], _EX_PATHS)}

    @pytest.mark.parametrize("name", sorted(COUNT_CORRECT))
    def test_a_distinct_row_or_value_count_passes_every_rule(self, name: str) -> None:
        assert check(_X + COUNT_CORRECT[name], _EX_PATHS) == []

    def test_an_object_counts_as_a_node_only_through_a_declared_object_property(self) -> None:
        sparql = _X + "SELECT (COUNT(?a) AS ?affinities) WHERE { ?h ex:hasGenreAffinity ?a }"
        assert check(sparql) == []  # the T-Box is silent: ?a may be a literal
        assert [f.rule for f in check(sparql, _EX_PATHS)] == ["count"]

    def test_the_feedback_names_distinct_and_rows(self) -> None:
        (finding,) = check(_X + COUNT_DEFECTS["a_subject"], _EX_PATHS)
        assert "COUNT(DISTINCT ?h)" in finding.message and "COUNT(*)" in finding.message and not finding.defect

    def test_a_values_or_bind_bound_node_is_always_bound(self) -> None:
        for sparql in (
            "SELECT (COUNT(?g) AS ?n) WHERE { VALUES ?g { ex:comedy ex:drama } ?a ex:forGenre ?g }",
            "SELECT (COUNT(?x) AS ?n) WHERE { ?a ex:forGenre ?g BIND(?g AS ?x) ?x ex:genreLabel ?l }",
        ):
            (finding,) = check(_X + sparql, _EX_PATHS)
            assert "COUNT(*) counts rows" in finding.message and "BOUND" not in finding.message

    def test_a_count_of_an_optional_node_points_at_bound_rows(self) -> None:
        # COUNT(*) would also count the rows where the OPTIONAL matched nothing.
        sparql = "SELECT (COUNT(?a) AS ?n) WHERE { ?h a ex:Housemate OPTIONAL { ?h ex:hasGenreAffinity ?a } }"
        (finding,) = check(_X + sparql, _EX_PATHS)
        assert "SUM(IF(BOUND(?a), 1, 0))" in finding.message and "COUNT(*) counts rows" not in finding.message


class TestOntopPath:
    """The defects hold for any SPARQL; the canonical forms are native-SPARQL policy."""

    def _findings(self, sparql: str) -> tuple[list[str], bool]:
        translator = NLtoSPARQL(AsyncMock(), AsyncMock())
        found = translator._rule_findings(_X + sparql, TBoxContext(classes=[], properties=[]))
        return [f.message for f in found], bool(found) and not any(f.defect for f in found)

    def test_a_scope_defect_is_reported_and_never_waivable(self) -> None:
        sparql = "SELECT ?h WHERE { ?h ex:hasGenreAffinity ?a . { BIND(?a AS ?g) } UNION { ?a ex:forGenre ?g } }"
        messages, waivable = self._findings(sparql)
        assert len(messages) == 1 and "not bound inside the { } group" in messages[0] and not waivable

    def test_minus_and_aggregation_defects_are_reported(self) -> None:
        assert self._findings("SELECT ?h WHERE { ?h a ex:Housemate MINUS { ?x ex:hasGenreAffinity ?y } }")[0]
        assert self._findings(AGGREGATION_DEFECTS["having_reads_an_ungrouped_var"])[0]

    def test_canonical_forms_are_not(self) -> None:
        assert self._findings("SELECT ?h WHERE { ?h a ex:Housemate ; ?p ?a }") == ([], False)
        assert self._findings(COUNT_DEFECTS["a_typed_subject"]) == ([], False)
        for name in sorted(TestGroupedAlias.BUGGY):
            assert self._findings(TestGroupedAlias.BUGGY[name]) == ([], False)


class TestFailOpen:
    """A rule that breaks on an unforeseen query shape reports nothing: it never fails the request."""

    def test_a_failing_rule_yields_no_findings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coa_serve.tier2.sparql import query_rules

        def broken(_tree: object) -> list:
            raise AttributeError("unforeseen shape")

        monkeypatch.setattr(query_rules, "_aggregation", broken)
        assert check(_X + "SELECT ?h WHERE { ?h a ex:Housemate MINUS { ?x ex:hasGenreAffinity ?y } }") == []


class TestWrappedEquality:
    """A whole-name equality through LCASE/UCASE/STR defeats the store's index: one rewrite to a triple literal."""

    @pytest.mark.parametrize(
        "where",
        [
            'FILTER(LCASE(STR(?t)) = LCASE("Game of Thrones"))',
            'FILTER(STR(?t) = "Game of Thrones")',
            'FILTER("game of thrones" = LCASE(?t))',
        ],
    )
    def test_a_wrapped_equality_on_a_triple_object_is_reported(self, where) -> None:
        (finding,) = check(_X + f"SELECT ?c WHERE {{ ?c ex:title ?t . {where} }}")
        assert finding.rule == "wrapped_equality" and not finding.defect and "triple pattern" in finding.message

    @pytest.mark.parametrize(
        "where",
        [
            '?c ex:title "Game of Thrones" .',
            '?c ex:title ?t . FILTER(?t = "x")',
            '?c ex:title ?t . FILTER(LCASE(?t) != "x")',
            '?c ex:title ?t . FILTER(CONTAINS(LCASE(?t), "x"))',
            '?c ex:title ?t . FILTER(REGEX(STR(?t), "(^|[^A-Za-z0-9])ABC([^A-Za-z0-9]|$)", "i"))',
        ],
    )
    def test_index_friendly_and_partial_tests_are_not(self, where) -> None:
        assert [f for f in check(_X + f"SELECT ?c WHERE {{ {where} }}") if f.rule == "wrapped_equality"] == []

    def test_the_ontop_path_does_not_apply_it(self) -> None:
        assert check(_X + 'SELECT ?c WHERE { ?c ex:title ?t . FILTER(STR(?t) = "x") }', canonical=False) == []


class TestWrappedEqualityScope:
    @pytest.mark.parametrize(
        "query",
        [
            'SELECT (SUM(IF(LCASE(?t) = "x", 1, 0)) AS ?n) WHERE { ?c ex:title ?t }',
            'SELECT ?c ?f WHERE { ?c ex:title ?t . BIND(IF(STR(?t) = "x", 1, 0) AS ?f) }',
            "SELECT ?c WHERE { ?c ex:title ?t . FILTER(STR(?t) = 5) }",
        ],
    )
    def test_values_computed_outside_a_filter_and_non_strings_are_not_reported(self, query) -> None:
        assert [f for f in check(_X + query) if f.rule == "wrapped_equality"] == []

    def test_a_conjunct_and_a_language_tag_are_reported_with_the_tag(self) -> None:
        query = 'SELECT ?c WHERE { ?c ex:title ?t . FILTER(LCASE(?t) = "a"@en && ?c != ex:z) }'
        (finding,) = [f for f in check(_X + query) if f.rule == "wrapped_equality"]
        assert '"a"@en' in finding.message
