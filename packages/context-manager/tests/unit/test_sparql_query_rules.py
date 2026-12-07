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
from coa_serve.tier2.sparql import query_rules
from coa_serve.tier2.sparql.nl_to_sparql import NativeNLtoSPARQL
from coa_serve.tier2.sparql.query_rules import check
from rdflib import Graph

from .sparql_fakes import EX

pytestmark = pytest.mark.unit

_P = "PREFIX ind: <http://example.org/ontology#>\nPREFIX xsd: <http://www.w3.org/2001/XMLSchema#>\n"
_IND = "http://example.org/ontology#"

# The SP-13 query: the BIND branch binds nothing, so ?genre joins every household with any genre affinity.
_SP13 = (
    "SELECT (COUNT(DISTINCT ?h) AS ?n) WHERE { ?h a ind:Household ; ind:hasGenreInterest ?aff . "
    '{ ?aff ?p ?genre . } UNION { BIND(?aff AS ?genre) } ?genre a ind:Genre ; ind:genreLabel "Comedy" . }'
)
_SP13_FIXED = (
    "SELECT (COUNT(DISTINCT ?h) AS ?householdCount) WHERE { ?h a ind:Household ; ind:hasGenreInterest ?aff . "
    '?aff ind:aboutGenre ?genre . ?genre ind:genreLabel "Comedy" . }'
)

SCOPE_DEFECTS = {
    "sp13_bind_in_union_branch": _SP13,
    "filter_in_nested_group_reads_outer_var": (
        "SELECT ?h WHERE { ?h ind:hasGenreInterest ?aff ; ind:hhSize ?size . "
        "{ ?aff ind:interestLevel ?s FILTER(?s > ?size) } }"
    ),
    "bind_before_its_input_in_the_same_group": (
        "SELECT ?h ?x WHERE { BIND(?s * 2 AS ?x) ?h ind:hasGenreInterest ?a . ?a ind:interestLevel ?s }"
    ),
    "bind_before_its_input_in_a_nested_group": (
        "SELECT ?h ?x WHERE { ?h ind:hasGenreInterest ?a . { BIND(?s * 2 AS ?x) } ?a ind:interestLevel ?s }"
    ),
    "union_branch_filter_reads_outer_var": (
        "SELECT ?h WHERE { ?h ind:hasGenreInterest ?a . { ?a ind:aboutGenre ?g FILTER(?h != ind:x) } "
        "UNION { ?a ind:forNetwork ?g } }"
    ),
    "optional_condition_reads_unknown_var": (
        "SELECT ?h WHERE { ?h ind:hasGenreInterest ?a OPTIONAL { ?a ind:interestLevel ?s FILTER(?s > ?threshold) } }"
    ),
    "order_by_ungrouped_var": (
        "SELECT ?g (COUNT(DISTINCT ?h) AS ?households) WHERE { ?h ind:hasGenreInterest ?a . "
        "?a ind:aboutGenre ?g ; ind:interestLevel ?s } GROUP BY ?g ORDER BY DESC(?s)"
    ),
    "bind_inside_exists_reads_a_never_bound_var": (
        "SELECT ?h WHERE { ?h a ind:Household FILTER EXISTS { ?h ind:hasGenreInterest ?a BIND(?zz AS ?y) } }"
    ),
    "subquery_filter_reads_outer_var": (
        "SELECT ?h ?top WHERE { ?h a ind:Household . { SELECT (MAX(?s) AS ?top) WHERE { "
        "?h2 ind:hasGenreInterest ?a . ?a ind:interestLevel ?s FILTER(?h2 = ?h) } } }"
    ),
}

CORRECT = {
    "sp13_fixed": _SP13_FIXED,
    "optional_condition_reads_left_var": (
        "SELECT ?h ?s WHERE { ?h ind:hhSize ?size ; ind:hasGenreInterest ?a "
        "OPTIONAL { ?a ind:interestLevel ?s FILTER(?s > ?size) } }"
    ),
    "not_exists_reads_outer_var": (
        "SELECT ?h WHERE { ?h a ind:Household FILTER NOT EXISTS { ?h ind:hasGenreInterest ?a } }"
    ),
    "exists_inside_an_expression": (
        "SELECT ?h WHERE { ?h a ind:Household ; ind:hhSize ?n "
        "FILTER(?n > 2 && EXISTS { ?h ind:hasNetworkAffinity ?x }) }"
    ),
    "bind_chain": (
        "SELECT ?h ?pct WHERE { ?h ind:hasGenreInterest ?a . ?a ind:interestLevel ?s "
        "BIND(?s * 100 AS ?p100) BIND(ROUND(?p100) AS ?pct) }"
    ),
    "having_and_order_by_alias": (
        "SELECT ?g (COUNT(DISTINCT ?h) AS ?households) WHERE { ?h ind:hasGenreInterest ?a . ?a ind:aboutGenre ?g } "
        "GROUP BY ?g HAVING (COUNT(DISTINCT ?h) > 3) ORDER BY DESC(?households)"
    ),
    "order_by_aggregate_expression": (
        "SELECT ?g (COUNT(DISTINCT ?h) AS ?households) WHERE { ?h ind:hasGenreInterest ?a . ?a ind:aboutGenre ?g } "
        "GROUP BY ?g ORDER BY DESC(COUNT(DISTINCT ?h))"
    ),
    "values_bound_types": (
        "SELECT (COUNT(DISTINCT ?a) AS ?affinityCount) WHERE { VALUES ?type { ind:GenreInterest ind:NetworkAffinity } "
        "?a a ?type }"
    ),
    "minus_sharing_a_var": "SELECT ?h WHERE { ?h a ind:Household MINUS { ?h ind:hasGenreInterest ?y } }",
    "subquery_joined_on_projection": (
        "SELECT ?h ?top WHERE { ?h a ind:Household . { SELECT ?h (MAX(?s) AS ?top) WHERE { "
        "?h ind:hasGenreInterest ?a . ?a ind:interestLevel ?s } GROUP BY ?h } }"
    ),
    "group_by_expression": (
        "SELECT ?bucket (COUNT(DISTINCT ?a) AS ?affinityCount) WHERE { ?a ind:interestLevel ?s } "
        "GROUP BY (FLOOR(?s * 10) AS ?bucket)"
    ),
    "coalesce_over_optional": (
        "SELECT ?h ?score WHERE { ?h ind:hasGenreInterest ?a OPTIONAL { ?a ind:interestLevel ?s0 } "
        "BIND(COALESCE(?s0, 0) AS ?score) }"
    ),
    "filter_before_its_triples_in_the_same_group": (
        "SELECT ?h WHERE { FILTER(?s > 0.5) ?h ind:hasGenreInterest ?a . ?a ind:interestLevel ?s }"
    ),
    "trailing_values": (
        "SELECT ?h WHERE { ?h ind:hasNetworkAffinity ?a . ?a ind:forNetwork ?n } VALUES ?n { <http://ex/n/1> }"
    ),
    "language_filter": "SELECT ?l WHERE { ?g ind:genreLabel ?l FILTER(lang(?l) = '' || langMatches(lang(?l), 'en')) }",
    "property_question_projects_the_predicate": "SELECT ?p ?o WHERE { <http://ex/h/1> ?p ?o }",
    "predicate_read_by_a_filter": (
        "SELECT ?h WHERE { ?h ?p ?a FILTER(?p IN (ind:hasGenreInterest, ind:hasNetworkAffinity)) }"
    ),
    "predicate_bound_by_values": (
        "SELECT ?h WHERE { VALUES ?p { ind:hasGenreInterest ind:hasNetworkAffinity } ?h ?p ?a }"
    ),
}

_JOIN_PATHS = [
    {"uri": _IND + "aboutGenre", "domain": _IND + "GenreInterest", "range_class": _IND + "Genre"},
    {"uri": _IND + "hasGenreInterest", "domain": _IND + "Household", "range_class": _IND + "GenreInterest"},
]

_VP = ["variable_predicate"]
RULE_LISTS = {
    "ask_projects_nothing_for_r2": ("ASK { ind:h1 ?p ind:g1 }", _VP),
    "construct_projects_nothing_for_r2": ("CONSTRUCT { ?h ind:x ?g } WHERE { ?h ?p ?g }", _VP),
    "construct_template_asks_for_the_predicate": ("CONSTRUCT { ?h ?p ?g } WHERE { ?h ?p ?g }", []),
    "select_star_projects_nothing_for_r2": ("SELECT * WHERE { ?h ?p ?o }", _VP),
    "select_star_with_limit": ("SELECT * WHERE { ?g a ind:Genre . ?g ?p ?o } LIMIT 5", _VP),
    "select_distinct_star": ("SELECT DISTINCT * WHERE { ?g a ind:Genre . ?g ?p ?o }", _VP),
    "construct_with_limit": ("CONSTRUCT { ?h ind:x ?g } WHERE { ?h ?p ?g } LIMIT 10", _VP),
    "variable_predicate_inside_not_exists": (
        "SELECT ?h WHERE { ?h a ind:Household FILTER NOT EXISTS { ?h ?p ?a } }",
        _VP,
    ),
    "variable_predicate_read_inside_the_exists_body": (
        "SELECT ?h WHERE { ?h a ind:Household FILTER NOT EXISTS { ?h ?p ?a FILTER(?p = ind:hasGenreInterest) } }",
        [],
    ),
    "not_exists_body_filter_reads_the_outer_row": (
        "SELECT ?h WHERE { ?h a ind:Household ; ind:hhSize ?n "
        "FILTER NOT EXISTS { ?h ind:hasGenreInterest ?a . ?a ind:interestLevel ?s FILTER(?s > ?n) } }",
        [],
    ),
}


class TestCorpus:
    @pytest.mark.parametrize("name", sorted(SCOPE_DEFECTS))
    def test_a_scope_defect_is_flagged(self, name: str) -> None:
        assert "scope" in {f.rule for f in check(_P + SCOPE_DEFECTS[name])}

    @pytest.mark.parametrize("name", sorted(CORRECT))
    def test_a_correct_query_passes_every_rule(self, name: str) -> None:
        assert check(_P + CORRECT[name], _JOIN_PATHS) == []

    @pytest.mark.parametrize(("sparql", "rules"), RULE_LISTS.values(), ids=RULE_LISTS)
    def test_the_rules_found(self, sparql: str, rules: list[str]) -> None:
        assert [f.rule for f in check(_P + sparql)] == rules

    def test_an_unparseable_query_is_left_to_the_validator(self) -> None:
        assert check("SELECT nonsense {") == []

    def test_a_minus_sharing_no_variable_is_flagged(self) -> None:
        found = check(_P + "SELECT ?h WHERE { ?h a ind:Household MINUS { ?x ind:hasGenreInterest ?y } }")
        assert [f.rule for f in found] == ["minus"] and "NOT EXISTS" in found[0].message

    def test_without_typed_ends_the_feedback_points_at_the_schema(self) -> None:
        found = check(_P + "SELECT ?h WHERE { ?h ?p ?a . ?a ind:interestLevel ?s }", _JOIN_PATHS)
        assert [f.rule for f in found] == ["variable_predicate"]
        assert "declared property from the schema" in found[0].message

    def test_order_by_after_group_by_says_group_key(self) -> None:
        (finding,) = check(_P + SCOPE_DEFECTS["order_by_ungrouped_var"])
        assert "not a group key" in finding.message

    def test_a_path_declared_on_a_superclass_is_suggested_for_a_subclass_end(self) -> None:
        paths = [{"uri": _IND + "affinityOf", "domain": _IND + "Affinity", "range_class": _IND + "Household"}]
        sparql = "SELECT ?h WHERE { ?a a ind:GenreInterest . ?a ?p ?h . ?h a ind:Household }"
        (finding,) = check(_P + sparql, paths, {_IND + "Affinity": (_IND + "GenreInterest",)})
        assert f"<{_IND}affinityOf>" in finding.message

    def test_a_filter_over_a_grouped_subquery_is_not_itself_grouped(self) -> None:
        sparql = (
            "SELECT ?h WHERE { ?h a ind:Household . { SELECT (MAX(?s) AS ?m) WHERE { ?a ind:interestLevel ?s } } "
            "FILTER(?zz > ?m) }"
        )
        (finding,) = check(_P + sparql)
        assert "not bound inside the { } group" in finding.message

    def test_sp13_distinguishes_the_scope_defect_and_names_the_declared_property(self) -> None:
        findings = check(_P + _SP13, _JOIN_PATHS)
        assert {f.rule: f.defect for f in findings} == {"scope": True, "variable_predicate": False}
        (suggestion,) = [f for f in findings if f.rule == "variable_predicate"]
        assert f"<{_IND}aboutGenre>" in suggestion.message


class TestTheBugOnData:
    """The SP-13 query on data shaped like the customer graph: the rule rejects the wrong count, not the right one."""

    _DATA = f"""
    @prefix ind: <{_IND}> .
    ind:h1 a ind:Household ; ind:hasGenreInterest ind:a1 .
    ind:h2 a ind:Household ; ind:hasGenreInterest ind:a2 .
    ind:h3 a ind:Household ; ind:hasGenreInterest ind:a3 .
    ind:a1 ind:aboutGenre ind:comedy . ind:a2 ind:aboutGenre ind:comedy . ind:a3 ind:aboutGenre ind:drama .
    ind:comedy a ind:Genre ; ind:genreLabel "Comedy" . ind:drama a ind:Genre ; ind:genreLabel "Drama" .
    """

    def _count(self, sparql: str) -> int:
        return int(next(iter(Graph().parse(data=self._DATA, format="turtle").query(_P + sparql)))[0])

    def test_the_rejected_query_counts_every_household_and_the_accepted_one_the_right_ones(self) -> None:
        assert self._count(_SP13) == 3  # every household with any genre affinity
        assert self._count(_SP13_FIXED) == 2
        assert check(_P + _SP13) and not check(_P + _SP13_FIXED, _JOIN_PATHS)


_HIT = VectorHit(type="ontology_class", score=0.9, entity_id=_IND + "Household", uri=_IND + "Household")


def _response(sparql: str) -> ConverseResult:
    return ConverseResult(text=f"```sparql\n{_P}{sparql}\n```\nConfidence: 0.8\n")


async def _translate(responses: list[str], question: str = "q", **kwargs):
    llm = AsyncMock()
    llm.converse.side_effect = [_response(r) for r in responses]
    translator = NativeNLtoSPARQL(AsyncMock(), llm)
    tbox = TBoxContext(classes=[{"uri": _IND + "Household", "label": "household"}], properties=[])
    tbox.object_properties = list(_JOIN_PATHS)
    translator._tbox_builder = MagicMock(
        build=AsyncMock(return_value=tbox), format_for_prompt=MagicMock(return_value="schema")
    )
    validate = AsyncMock(return_value=ValidationResult(valid=True))
    translator._validator = MagicMock(validate=validate)
    return await translator.translate(question, "ns", **kwargs), llm, validate


class TestTranslator:
    async def test_a_rule_finding_is_sent_back_with_the_previous_query(self) -> None:
        result, llm, validate = await _translate(
            [_SP13, _SP13_FIXED], "households with a comedy affinity", vector_hits=[_HIT]
        )
        assert validate.await_count == 1  # only the accepted query reached the validator
        assert result.valid and "ind:aboutGenre" in result.sparql
        retry_text = llm.converse.await_args_list[1].kwargs["prompt"]
        assert "not bound inside the { } group" in retry_text
        assert "Your previous query" in retry_text and "BIND(?aff AS ?genre)" in retry_text

    async def test_canonical_findings_are_waived_on_the_last_attempt(self) -> None:
        wildcard = "SELECT ?h WHERE { ?h a ind:Household ; ?p ?a }"
        result, llm, _ = await _translate([wildcard] * 3, vector_hits=[_HIT])
        assert result.valid and llm.converse.await_count == 3

    async def test_a_defect_on_the_last_attempt_discards_the_query(self) -> None:
        result, _, _ = await _translate([_SP13] * 3, vector_hits=[_HIT])
        assert not result.valid

    async def test_each_retry_shows_only_the_latest_attempts_errors(self) -> None:
        minus = "SELECT ?h WHERE { ?h a ind:Household MINUS { ?x ind:hasGenreInterest ?y } }"
        _, llm, _ = await _translate([_SP13, minus, _SP13_FIXED], vector_hits=[_HIT])
        third = llm.converse.await_args_list[2].kwargs["prompt"]
        assert "MINUS shares no variable" in third and "not bound inside the { } group" not in third

    async def test_native_retry_retains_the_data_source_constraint(self) -> None:
        tbox = TBoxContext(classes=[{"uri": _IND + "Household", "label": "household"}], properties=[])
        hint = "hasInterest has no stored triples"
        result, llm, _ = await _translate([_SP13, _SP13_FIXED], vkg_error_hint=hint, tbox_context=tbox)
        assert result.valid
        assert all(hint in call.kwargs["prompt"] for call in llm.converse.await_args_list)


def test_ontop_retains_its_existing_validation_policy() -> None:
    translator = NLtoSPARQL(AsyncMock(), AsyncMock())
    assert translator._rule_findings(_P + _SP13, TBoxContext(classes=[], properties=[])) == []


# ── R4 aggregation and R5 counting (neutral vocabulary) ───────────────────────

_X = f"PREFIX ex: <{EX}>\n"
_W = "WHERE { ?h ex:hasGenreInterest ?a . ?a ex:aboutGenre ?g ; ex:interestLevel ?s }"
_EX_PATHS = [
    {"uri": EX + "hasGenreInterest", "domain": EX + "Household", "range_class": EX + "GenreInterest"},
    {"uri": EX + "aboutGenre", "domain": EX + "GenreInterest", "range_class": EX + "Genre"},
]

AGGREGATION_DEFECTS = {
    "implicit_grouping_projects_a_plain_var": f"SELECT ?g (COUNT(DISTINCT ?h) AS ?households) {_W}",
    "projected_var_not_grouped": f"SELECT ?g ?s (COUNT(DISTINCT ?h) AS ?households) {_W} GROUP BY ?g",
    "select_expression_reads_an_ungrouped_var": f"SELECT ?g (MAX(?s) - ?s AS ?gap) {_W} GROUP BY ?g",
    "having_reads_an_ungrouped_var": (
        f"SELECT ?g (COUNT(DISTINCT ?h) AS ?households) {_W} GROUP BY ?g HAVING (?s > 0.5)"
    ),
    "group_by_alias_but_projects_its_input": (
        f"SELECT ?s (COUNT(DISTINCT ?a) AS ?affinities) {_W} GROUP BY (FLOOR(?s * 10) AS ?bucket)"
    ),
    "aggregate_only_in_order_by": f"SELECT ?g {_W} ORDER BY DESC(COUNT(DISTINCT ?h))",
    "select_star_with_group_by": f"SELECT * {_W} GROUP BY ?g",
    "subquery_projects_an_ungrouped_var": (
        "SELECT ?h ?top WHERE { ?h a ex:Household . { SELECT ?h ?a (MAX(?s) AS ?top) WHERE { "
        "?h ex:hasGenreInterest ?a . ?a ex:interestLevel ?s } GROUP BY ?h } }"
    ),
    "subquery_having_reads_an_ungrouped_var": (
        "SELECT ?h WHERE { ?h a ex:Household . { SELECT ?h WHERE { ?h ex:hasGenreInterest ?a . "
        "?a ex:interestLevel ?s } GROUP BY ?h HAVING (?s > 0.5) } }"
    ),
}

COUNT_DEFECTS = {
    "a_subject": "SELECT (COUNT(?h) AS ?households) WHERE { ?h ex:hasGenreInterest ?a }",
    "a_typed_subject": "SELECT (COUNT(?h) AS ?households) WHERE { ?h a ex:Household ; ex:hasGenreInterest ?a }",
    "the_object_of_rdf_type": "SELECT (COUNT(?t) AS ?types) WHERE { ?x a ?t }",
    "the_object_of_a_declared_object_property": (
        "SELECT (COUNT(?g) AS ?genres) WHERE { ?h a ex:Household ; ex:hasGenreInterest ?a . ?a ex:aboutGenre ?g }"
    ),
    "inside_having": f"SELECT ?g (COUNT(DISTINCT ?h) AS ?households) {_W} GROUP BY ?g HAVING (COUNT(?h) > 2)",
    "inside_a_subquery": (
        "SELECT ?g ?n WHERE { ?g a ex:Genre . { SELECT ?g (COUNT(?a) AS ?n) WHERE { ?a ex:aboutGenre ?g }"
        " GROUP BY ?g } }"
    ),
}

# R4b: a grouped query repeats an expression instead of reading its SELECT alias (canonical form).
GROUPED_ALIAS_BUGGY = {
    "having_reads_a_select_alias": (
        f"SELECT ?g (COUNT(DISTINCT ?h) AS ?households) {_W} GROUP BY ?g HAVING (?households > 3)"
    ),
    "scaled_count": f"SELECT ?g (COUNT(DISTINCT ?h) AS ?n) (?n * 2 AS ?doubled) {_W} GROUP BY ?g",
    "ratio_of_aliases": f"SELECT ?g (MAX(?s) AS ?top) (MIN(?s) AS ?low) (?top - ?low AS ?gap) {_W} GROUP BY ?g",
    "plain_alias": f"SELECT (STR(?g) AS ?k) (UCASE(?k) AS ?u) {_W} GROUP BY ?g",
}

CORRECT_AGGREGATES = {
    "grouped_projection": f"SELECT ?g (COUNT(DISTINCT ?h) AS ?households) {_W} GROUP BY ?g",
    "having_on_an_aggregate": (
        f"SELECT ?g (COUNT(DISTINCT ?h) AS ?households) {_W} GROUP BY ?g HAVING (MAX(?s) > 0.5)"
    ),
    "having_repeats_the_aggregate": (
        f"SELECT ?g (COUNT(DISTINCT ?h) AS ?households) {_W} GROUP BY ?g HAVING (COUNT(DISTINCT ?h) > 3)"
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
        f"SELECT (STR(?g) AS ?genre) (COUNT(DISTINCT ?h) AS ?households) {_W} GROUP BY STR(?g)"
    ),
    "sample_of_an_ungrouped_var": f"SELECT ?g (SAMPLE(?s) AS ?anyScore) {_W} GROUP BY ?g",
    "aggregate_only_inside_the_subquery": (
        "SELECT ?h ?top WHERE { ?h a ex:Household . { SELECT ?h (MAX(?s) AS ?top) WHERE { "
        "?h ex:hasGenreInterest ?a . ?a ex:interestLevel ?s } GROUP BY ?h } }"
    ),
    "implicit_grouping_ordered_by_its_alias": (
        f"SELECT (COUNT(DISTINCT ?h) AS ?households) {_W} ORDER BY DESC(?households)"
    ),
    "having_exists_names_pattern_vars": (
        f"SELECT ?g (COUNT(DISTINCT ?h) AS ?households) {_W} GROUP BY ?g HAVING EXISTS {{ ?g ex:genreLabel ?l }}"
    ),
    "no_aggregation": f"SELECT ?g ?s {_W}",
    "repeated_aggregate": (
        f"SELECT ?g (COUNT(DISTINCT ?h) AS ?n) (COUNT(DISTINCT ?h) * 2 AS ?doubled) {_W} GROUP BY ?g"
    ),
    "repeated_key_expression": f"SELECT (STR(?g) AS ?k) (UCASE(STR(?g)) AS ?u) {_W} GROUP BY ?g",
    "distinct_subject": "SELECT (COUNT(DISTINCT ?h) AS ?households) WHERE { ?h ex:hasGenreInterest ?a }",
    "rows": "SELECT (COUNT(*) AS ?rows) WHERE { ?h ex:hasGenreInterest ?a }",
    "a_literal_value": "SELECT (COUNT(?s) AS ?scores) WHERE { ?a ex:interestLevel ?s }",
    "a_label": "SELECT (COUNT(?l) AS ?labels) WHERE { ?g a ex:Genre ; ex:genreLabel ?l }",
    "distinct_inside_having": (
        f"SELECT ?g (COUNT(DISTINCT ?h) AS ?households) {_W} GROUP BY ?g HAVING (COUNT(DISTINCT ?h) > 2)"
    ),
    "a_bound_string": (
        "SELECT (COUNT(?name) AS ?names) WHERE { ?g a ex:Genre ; ex:genreLabel ?l BIND(STR(?l) AS ?name) }"
    ),
    "distinct_object_of_an_object_property": ("SELECT (COUNT(DISTINCT ?g) AS ?genres) WHERE { ?a ex:aboutGenre ?g }"),
}


class TestAggregation:
    @pytest.mark.parametrize("name", sorted(AGGREGATION_DEFECTS))
    def test_an_ungrouped_read_is_flagged(self, name: str) -> None:
        assert "aggregation" in {f.rule for f in check(_X + AGGREGATION_DEFECTS[name], _EX_PATHS)}

    @pytest.mark.parametrize("name", sorted(CORRECT_AGGREGATES))
    def test_a_well_formed_aggregation_passes_every_rule(self, name: str) -> None:
        assert check(_X + CORRECT_AGGREGATES[name], _EX_PATHS) == []

    def test_the_feedback_names_the_variable_and_the_fix(self) -> None:
        (finding,) = check(_X + AGGREGATION_DEFECTS["implicit_grouping_projects_a_plain_var"], _EX_PATHS)
        assert "?g" in finding.message and "GROUP BY ?g" in finding.message and finding.defect

    def test_a_select_alias_in_having_is_rewritten_not_refused(self) -> None:
        # Per the spec HAVING runs before the SELECT expressions (§18.2.4), so HAVING (?households > 3) drops every
        # group; engines differ, so it is a canonical form, waivable on the last attempt.
        (finding,) = check(_X + GROUPED_ALIAS_BUGGY["having_reads_a_select_alias"], _EX_PATHS)
        assert "unbound" in finding.message and "COUNT(DISTINCT ?h)" in finding.message and not finding.defect

    def test_the_select_alias_in_having_really_drops_every_group(self) -> None:
        g = Graph().parse(
            data=f"@prefix ex: <{EX}> . ex:h1 ex:hasGenreInterest ex:a1 . ex:h2 ex:hasGenreInterest ex:a2 . "
            "ex:a1 ex:aboutGenre ex:comedy ; ex:interestLevel 1 . ex:a2 ex:aboutGenre ex:comedy ; ex:interestLevel 1 .",
            format="turtle",
        )
        alias = f"SELECT ?g (COUNT(DISTINCT ?h) AS ?n) {_W} GROUP BY ?g HAVING (?n > 1)"
        repeated = f"SELECT ?g (COUNT(DISTINCT ?h) AS ?n) {_W} GROUP BY ?g HAVING (COUNT(DISTINCT ?h) > 1)"
        assert len(g.query(_X + alias)) == 0 and len(g.query(_X + repeated)) == 1

    def test_order_by_an_ungrouped_var_is_reported_once(self) -> None:
        # ORDER BY is R1's (the algebra keeps it as written), so R4 does not report it again.
        sparql = f"SELECT (COUNT(DISTINCT ?h) AS ?households) {_W} ORDER BY DESC(?s)"
        assert [f.rule for f in check(_X + sparql, _EX_PATHS)] == ["scope"]


class TestGroupedAlias:
    @pytest.mark.parametrize("name", sorted(GROUPED_ALIAS_BUGGY))
    def test_reading_an_alias_in_a_grouped_query_is_a_canonical_finding(self, name: str) -> None:
        found = check(_X + GROUPED_ALIAS_BUGGY[name], _EX_PATHS)
        assert {f.rule for f in found} == {"grouped_alias"} and not any(f.defect for f in found)
        assert "unbound" in found[0].message

    def test_the_fix_names_the_aggregate_or_the_expression(self) -> None:
        (aggregate,) = check(_X + GROUPED_ALIAS_BUGGY["scaled_count"], _EX_PATHS)
        assert "aggregate expression instead: COUNT(DISTINCT ?h)" in aggregate.message
        (plain,) = check(_X + GROUPED_ALIAS_BUGGY["plain_alias"], _EX_PATHS)
        assert "expression that defines it" in plain.message

    def test_the_plain_alias_really_is_unbound_in_rdflib(self) -> None:
        g = Graph().parse(data=f"@prefix ex: <{EX}> . ex:a1 ex:aboutGenre ex:comedy .", format="turtle")
        (row,) = g.query(_X + "SELECT (STR(?g) AS ?k) (UCASE(?k) AS ?u) WHERE { ?a ex:aboutGenre ?g } GROUP BY ?g")
        assert row.u is None


class TestCounting:
    @pytest.mark.parametrize("name", sorted(COUNT_DEFECTS))
    def test_a_plain_count_of_a_node_is_flagged(self, name: str) -> None:
        assert "count" in {f.rule for f in check(_X + COUNT_DEFECTS[name], _EX_PATHS)}

    def test_an_object_counts_as_a_node_only_through_a_declared_object_property(self) -> None:
        sparql = _X + "SELECT (COUNT(?a) AS ?affinities) WHERE { ?h ex:hasGenreInterest ?a }"
        assert check(sparql) == []  # the T-Box is silent: ?a may be a literal
        assert [f.rule for f in check(sparql, _EX_PATHS)] == ["count"]

    def test_the_feedback_names_distinct_and_rows(self) -> None:
        (finding,) = check(_X + COUNT_DEFECTS["a_subject"], _EX_PATHS)
        assert "COUNT(DISTINCT ?h)" in finding.message and "COUNT(*)" in finding.message and not finding.defect

    @pytest.mark.parametrize(
        "sparql",
        [
            "SELECT (COUNT(?g) AS ?n) WHERE { VALUES ?g { ex:comedy ex:drama } ?a ex:aboutGenre ?g }",
            "SELECT (COUNT(?x) AS ?n) WHERE { ?a ex:aboutGenre ?g BIND(?g AS ?x) ?x ex:genreLabel ?l }",
        ],
        ids=["values", "bind"],
    )
    def test_a_values_or_bind_bound_node_is_always_bound(self, sparql: str) -> None:
        (finding,) = check(_X + sparql, _EX_PATHS)
        assert "COUNT(*) counts rows" in finding.message and "BOUND" not in finding.message

    def test_a_count_of_an_optional_node_points_at_bound_rows(self) -> None:
        # COUNT(*) would also count the rows where the OPTIONAL matched nothing.
        sparql = "SELECT (COUNT(?a) AS ?n) WHERE { ?h a ex:Household OPTIONAL { ?h ex:hasGenreInterest ?a } }"
        (finding,) = check(_X + sparql, _EX_PATHS)
        assert "SUM(IF(BOUND(?a), 1, 0))" in finding.message and "COUNT(*) counts rows" not in finding.message


def test_a_failing_rule_yields_no_findings(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_tree: object) -> list:
        raise AttributeError("unforeseen shape")

    monkeypatch.setattr(query_rules, "_aggregation", broken)
    assert check(_X + "SELECT ?h WHERE { ?h a ex:Household MINUS { ?x ex:hasGenreInterest ?y } }") == []


@pytest.mark.parametrize(
    "where",
    [
        'FILTER(LCASE(STR(?t)) = LCASE("Game of Thrones"))',
        'FILTER(STR(?t) = "Game of Thrones")',
        'FILTER("game of thrones" = LCASE(?t))',
    ],
)
def test_a_wrapped_equality_on_a_triple_object_is_reported(where) -> None:
    # A whole-name equality through LCASE/UCASE/STR defeats the store's index: one rewrite to a triple literal.
    (finding,) = check(_X + f"SELECT ?c WHERE {{ ?c ex:title ?t . {where} }}")
    assert finding.rule == "wrapped_equality" and not finding.defect and "triple pattern" in finding.message


_NOT_WRAPPED = {
    "triple_literal": '?c ex:title "Game of Thrones" .',
    "plain_equality": '?c ex:title ?t . FILTER(?t = "x")',
    "negated": '?c ex:title ?t . FILTER(LCASE(?t) != "x")',
    "contains": '?c ex:title ?t . FILTER(CONTAINS(LCASE(?t), "x"))',
    "word_regex": '?c ex:title ?t . FILTER(REGEX(STR(?t), "(^|[^A-Za-z0-9])ABC([^A-Za-z0-9]|$)", "i"))',
    "computed_in_an_aggregate": 'SELECT (SUM(IF(LCASE(?t) = "x", 1, 0)) AS ?n) WHERE { ?c ex:title ?t }',
    "computed_in_a_bind": 'SELECT ?c ?f WHERE { ?c ex:title ?t . BIND(IF(STR(?t) = "x", 1, 0) AS ?f) }',
    "non_string": "SELECT ?c WHERE { ?c ex:title ?t . FILTER(STR(?t) = 5) }",
}


@pytest.mark.parametrize("query", _NOT_WRAPPED.values(), ids=_NOT_WRAPPED)
def test_index_friendly_partial_computed_and_non_string_tests_are_not_wrapped_equality(query) -> None:
    sparql = query if query.startswith("SELECT") else f"SELECT ?c WHERE {{ {query} }}"
    assert [f for f in check(_X + sparql) if f.rule == "wrapped_equality"] == []


def test_the_ontop_path_does_not_apply_wrapped_equality() -> None:
    assert check(_X + 'SELECT ?c WHERE { ?c ex:title ?t . FILTER(STR(?t) = "x") }', canonical=False) == []


def test_a_conjunct_and_a_language_tag_are_reported_with_the_tag() -> None:
    query = 'SELECT ?c WHERE { ?c ex:title ?t . FILTER(LCASE(?t) = "a"@en && ?c != ex:z) }'
    (finding,) = [f for f in check(_X + query) if f.rule == "wrapped_equality"]
    assert '"a"@en' in finding.message
