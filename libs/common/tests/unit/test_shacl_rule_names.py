# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A violated or passed shape is reported by the name of the rule behind it.

Covers the publish-time marking (``rule_identity``), the shape sources that read the
marks, the validator's warnings, groups and ``rules_applied``, and the merge across
the constraints and rules plugins. A shape published without marks keeps today's
generic report.
"""

from __future__ import annotations

import pytest
from coa_common.shacl import (
    CompositeValidator,
    RuntimeShaclValidator,
    S3ConstraintsTtlSource,
    group_violations,
    parse_rule_shapes,
    rules_applied,
)
from coa_common.shacl.rule_identity import (
    MAX_RULE_NAME_LENGTH,
    RULE_ID,
    RULE_NAME,
    annotate_rule_shapes,
    clean_rule_name,
    rule_refs_by_shape,
)
from coa_common.shacl.runtime_validator import MAX_RULES_APPLIED
from coa_common.shacl.shape_source import _parse_and_index
from rdflib import RDF, BNode, Graph, Literal, URIRef
from rdflib.namespace import SH

pytestmark = pytest.mark.unit

T = "https://example.org/trust#"
PREFIX = f"@prefix sh: <{SH}> .\n@prefix t: <{T}> .\n"

_FIRES_ON_BAD_USE = (
    f"SELECT $this WHERE {{ $this <{T}permittedUse> true . $this <{T}fromTrust> ?x . ?x <{T}permitsTuition> false }}"
)
_FIRES_ON_EXCLUDED = (
    f"SELECT $this ?value WHERE {{ $this $PATH ?value . FILTER(?value = true) $this <{T}excluded> true }}"
)

# A cross-field rule: a request is flagged when the trust it draws on bars tuition.
_CROSS_FIELD = (
    PREFIX
    + f"""
t:PermittedUseShape a sh:NodeShape ; sh:targetClass t:Request ;
  sh:sparql [ sh:message "no" ; sh:select "{_FIRES_ON_BAD_USE}" ] .
"""
)
# The same kind of rule, written as a property-level check (the sparql sits on a property shape).
_PROPERTY_SPARQL = (
    PREFIX
    + f"""
t:ExcludedShape a sh:NodeShape ; sh:targetClass t:Trust ;
  sh:property [ sh:path t:permitsTuition ;
    sh:sparql [ sh:message "no" ; sh:select "{_FIRES_ON_EXCLUDED}" ] ] .
"""
)
# A value rule: a request must state its charge category.
_VALUE = (
    PREFIX
    + """
t:ChargeShape a sh:NodeShape ; sh:targetClass t:Request ;
  sh:property [ sh:path t:chargeCategory ; sh:minCount 1 ] .
"""
)


def _data(*, bad_use: bool, excluded: bool, no_category: bool) -> Graph:
    """Three trusts and three requests; each flag makes exactly one rule fire."""
    trust = "bar" if bad_use else "harr"
    ttl = f"""{PREFIX}
t:cole a t:Trust ; t:permitsTuition true ; t:excluded {str(excluded).lower()} .
t:harr a t:Trust ; t:permitsTuition true ; t:excluded false .
t:bar a t:Trust ; t:permitsTuition false ; t:excluded false .
t:r1 a t:Request ; t:permittedUse {str(bad_use).lower()} ; t:fromTrust t:{trust} ; t:chargeCategory "tuition" .
t:r2 a t:Request ; t:permittedUse false ; t:fromTrust t:harr ; t:chargeCategory "tuition" .
t:r3 a t:Request ; t:permittedUse false ; t:fromTrust t:harr {"" if no_category else '; t:chargeCategory "tuition"'} .
"""
    return Graph().parse(data=ttl, format="turtle")


ALL_FIRE = {"bad_use": True, "excluded": True, "no_category": True}
NONE_FIRE = {"bad_use": False, "excluded": False, "no_category": False}


def _marked(ttl: str, rule_id: str, name: str) -> str:
    g = Graph().parse(data=ttl, format="turtle")
    annotate_rule_shapes(g, rule_id, name)
    return g.serialize(format="turtle")


def _merge(*parts: str) -> str:
    g = Graph()
    for part in parts:
        g.parse(data=part, format="turtle")
    return g.serialize(format="turtle")


class _Source:
    def __init__(self, ttl: str, parser):
        self._parsed = S3ConstraintsTtlSource(lambda _n, _v: ttl, parser=parser)

    def load(self, namespace, ontology_version):
        return self._parsed.load(namespace, ontology_version)


def _composite(constraints_ttl: str, rules_ttl: str) -> CompositeValidator:
    return CompositeValidator(
        [
            RuntimeShaclValidator(_Source(constraints_ttl, _parse_and_index), None, name="shacl_constraints"),  # type: ignore[arg-type]
            RuntimeShaclValidator(_Source(rules_ttl, parse_rule_shapes), None, name="shacl_rules", advanced=True),  # type: ignore[arg-type]
        ]
    )


def _published(*, marked: bool = True) -> tuple[str, str]:
    def mark(ttl: str, rid: str, name: str) -> str:
        return _marked(ttl, rid, name) if marked else ttl

    constraints = mark(_VALUE, "r3", "Claim request must state charge category")
    rules = _merge(
        mark(_CROSS_FIELD, "r1", "Permitted use must match trust tuition permission"),
        mark(_PROPERTY_SPARQL, "r2", "Trust cannot both exclude and permit tuition"),
    )
    return constraints, rules


# ── marking ────────────────────────────────────────────────────────────────


def test_clean_rule_name_is_one_bounded_line():
    assert clean_rule_name("  A\n\tB   C  ") == "A B C"
    assert clean_rule_name("a\u0000b\u202ec") == "a bc"
    assert clean_rule_name("") == "(unnamed rule)"
    long = clean_rule_name("x" * 500)
    assert len(long) == MAX_RULE_NAME_LENGTH and long.endswith("…")


def test_annotate_marks_property_shapes_and_the_checks_but_not_the_node_shape_holding_them():
    g = Graph().parse(data=_CROSS_FIELD + _VALUE, format="turtle")
    annotate_rule_shapes(g, "r1", "Some rule")
    holder = next(g.subjects(SH.sparql, None))
    check = next(g.objects(None, SH.sparql))
    prop = next(g.objects(None, SH.property))
    assert (check, RULE_NAME, Literal("Some rule")) in g
    assert (prop, RULE_ID, Literal("r1")) in g
    # Several rules can share a node shape named after the class, so it carries no single name.
    assert (holder, RULE_NAME, None) not in g
    assert (URIRef(T + "ChargeShape"), RULE_NAME, None) not in g


def test_two_rules_on_one_shared_node_shape_are_each_named_for_their_own_check():
    shared = (
        PREFIX
        + "t:SharedRuleShape a sh:NodeShape ; sh:targetClass t:Request ;"
        + " sh:sparql [ sh:message 'x' ; sh:select '{q}' ] ."
    )
    fires = _marked(shared.format(q=_FIRES_ON_BAD_USE), "rA", "Rule A")
    quiet = _marked(shared.format(q=f"SELECT $this WHERE {{ $this <{T}neverSet> ?x }}"), "rB", "Rule B")
    outcome = _composite("", _merge(fires, quiet)).validate_graph(_data(**{**NONE_FIRE, "bad_use": True}), "ns", "v1")
    assert {w.rule for w in outcome.warnings} == {"Rule A"}
    assert {e["name"]: e["result"] for e in rules_applied(outcome)[0]} == {
        "Rule A": "violated",
        "Rule B": "passed",
    }


def test_a_shape_marked_by_two_rules_belongs_to_neither():
    g = Graph()
    shape, other = URIRef(T + "Borrowed"), BNode()
    for rid, name in (("rA", "Rule A"), ("rB", "Rule B")):
        g.add((shape, RULE_ID, Literal(rid)))
        g.add((shape, RULE_NAME, Literal(name)))
    g.add((other, SH.node, shape))
    g.add((other, RULE_ID, Literal("rC")))
    g.add((other, RULE_NAME, Literal("Rule C")))
    refs = rule_refs_by_shape(g)
    assert shape not in refs and refs[other].name == "Rule C"


def test_a_rule_cannot_claim_another_rules_name_in_its_own_turtle():
    forged = _CROSS_FIELD.replace("sh:sparql [", 'sh:sparql [ <http://coa.amazon.com/vocab/coa#ruleName> "Forged" ;', 1)
    g = Graph().parse(data=forged, format="turtle")
    annotate_rule_shapes(g, "r1", "Real name")
    assert {str(o) for o in g.objects(None, RULE_NAME)} == {"Real name"}


def test_marks_reach_the_shapes_nested_inside_a_marked_shape():
    g = Graph()
    outer, inner, check = BNode(), BNode(), BNode()
    g.add((outer, SH.node, inner))
    g.add((inner, SH.sparql, check))
    g.add((outer, RULE_ID, Literal("r9")))
    g.add((outer, RULE_NAME, Literal("Nested")))
    refs = rule_refs_by_shape(g)
    assert refs[inner].name == "Nested" and refs[check].rule_id == "r9"


# ── parsing and validation ─────────────────────────────────────────────────


def test_parsers_collect_the_named_rules():
    constraints, rules = _published()
    cs = _parse_and_index(constraints)
    rs = parse_rule_shapes(rules)
    assert [r.name for r in cs.rules] == ["Claim request must state charge category"]
    assert [r.name for r in rs.rules] == [
        "Permitted use must match trust tuition permission",
        "Trust cannot both exclude and permit tuition",
    ]
    assert cs.rule_paths[cs.rules[0]] == frozenset({T + "chargeCategory"})


def test_warnings_carry_the_rule_name_and_groups_split_by_rule():
    outcome = _composite(*_published()).validate_graph(_data(**ALL_FIRE), "ns", "v1")
    by_rule = {w.rule: w for w in outcome.warnings}
    assert set(by_rule) == {
        "Permitted use must match trust tuition permission",
        "Trust cannot both exclude and permit tuition",
        "Claim request must state charge category",
    }
    assert by_rule["Claim request must state charge category"].to_dict()["rule"] == (
        "Claim request must state charge category"
    )
    groups = group_violations(outcome.warnings)
    assert {g["rule"] for g in groups} == set(by_rule)
    # The group keeps the (internal) shape label as before; the name is additive.
    assert all("shape" in g and "component" in g for g in groups)


def test_rules_applied_names_every_rule_as_passed_when_nothing_fires():
    outcome = _composite(*_published()).validate_graph(_data(**NONE_FIRE), "ns", "v1")
    assert outcome.warnings == []
    entries, total = rules_applied(outcome)
    assert total == 3 and {e["result"] for e in entries} == {"passed"}


def test_rules_applied_marks_only_the_rule_that_fired_as_violated():
    outcome = _composite(*_published()).validate_graph(_data(**{**NONE_FIRE, "bad_use": True}), "ns", "v1")
    results = {e["name"]: e["result"] for e in rules_applied(outcome)[0]}
    assert results == {
        "Claim request must state charge category": "passed",
        "Permitted use must match trust tuition permission": "violated",
        "Trust cannot both exclude and permit tuition": "passed",
    }


def test_a_property_level_check_is_attributed_to_its_rule():
    outcome = _composite(*_published()).validate_graph(_data(**{**NONE_FIRE, "excluded": True}), "ns", "v1")
    assert {w.rule for w in outcome.warnings} == {"Trust cannot both exclude and permit tuition"}


def test_a_publish_without_marks_reports_exactly_as_before():
    outcome = _composite(*_published(marked=False)).validate_graph(_data(**ALL_FIRE), "ns", "v1")
    assert outcome.warnings and all(w.rule == "" for w in outcome.warnings)
    assert all("rule" not in w.to_dict() for w in outcome.warnings)
    assert rules_applied(outcome) == ([], 0)
    assert all("rule" not in g for g in group_violations(outcome.warnings))


def test_the_listing_is_capped_with_the_true_total():
    from coa_common.shacl.rule_identity import RuleRef
    from coa_common.shacl.runtime_validator import ValidationOutcome

    refs = [RuleRef(f"r{i:03d}", f"Rule {i:03d}") for i in range(MAX_RULES_APPLIED + 7)]
    entries, total = rules_applied(ValidationOutcome(rules_evaluated=refs))
    assert len(entries) == MAX_RULES_APPLIED and total == MAX_RULES_APPLIED + 7
    assert entries[0]["name"] == "Rule 000"


# ── result rows: a rule whose column was not returned ──────────────────────


class _RowMapper:
    """Reverse-maps no real R2RML: columns are properties named by the test."""

    def __init__(self, props: dict[str, str]):
        self._props = props

    def resolves_to_constrained(self, column, namespace, version, constrained):
        return self._props.get(column) in constrained

    def projected_property_uris(self, columns, namespace, version):
        return frozenset(self._props[c] for c in columns if c in self._props)

    def build_graph(self, rows, columns, namespace, ontology_version, only_columns=None):
        g = Graph()
        for i, row in enumerate(rows):
            s = URIRef(f"urn:row:{i}")
            g.add((s, RDF.type, URIRef(T + "Request")))
            for c in columns:
                uri = self._props.get(c)
                if uri and row.get(c) is not None and (only_columns is None or uri in only_columns):
                    g.add((s, URIRef(uri), Literal(row[c])))
        return g


def test_a_value_rule_whose_column_was_not_returned_is_not_checked_on_the_rows():
    amount_rule = _marked(
        PREFIX + "t:AmountShape a sh:NodeShape ; sh:targetClass t:Request ;"
        " sh:property [ sh:path t:amount ; sh:minCount 1 ] .",
        "r4",
        "Request must state an amount",
    )
    constraints = _merge(_published()[0], amount_rule)
    mapper = _RowMapper({"category": T + "chargeCategory", "amount": T + "amount"})
    validator = RuntimeShaclValidator(_Source(constraints, _parse_and_index), mapper, name="shacl_constraints")  # type: ignore[arg-type]

    category_only = validator.validate([{"category": "x"}], ["category"], "ns", "v1")
    results = {e["name"]: e["result"] for e in rules_applied(category_only)[0]}
    assert results == {
        "Claim request must state charge category": "passed",
        "Request must state an amount": "not_checked",
    }

    both = validator.validate([{"category": "x", "amount": 5}], ["category", "amount"], "ns", "v1")
    assert {e["result"] for e in rules_applied(both)[0]} == {"passed"}

    missing = validator.validate([{"category": None, "amount": 5}], ["category", "amount"], "ns", "v1")
    assert {e["name"]: e["result"] for e in rules_applied(missing)[0]}["Claim request must state charge category"] == (
        "violated"
    )


def test_a_cross_field_rule_none_of_whose_columns_came_back_is_listed_as_not_checked():
    """The rules plugin skips when no rule could run; the rule is still named beside the ones that did."""
    from types import SimpleNamespace

    query = f"SELECT $this WHERE {{ $this <{T}amount> ?a . $this <{T}region> ?r }}"
    cross = _marked(
        PREFIX
        + "t:ConsistencyShape a sh:NodeShape ; sh:targetClass t:Request ;"
        + f" sh:sparql [ sh:message 'x' ; sh:select '{query}' ] .",
        "r5",
        "Amount must fit the region",
    )

    class _Mapper(_RowMapper):
        def _reverse_map(self, namespace, version):
            return {c: SimpleNamespace(property_uri=p) for c, p in self._props.items()}

    mapper = _Mapper({"category": T + "chargeCategory", "amount": T + "amount", "region": T + "region"})
    composite = CompositeValidator(
        [
            RuntimeShaclValidator(_Source(_published()[0], _parse_and_index), mapper, name="shacl_constraints"),  # type: ignore[arg-type]
            RuntimeShaclValidator(
                _Source(cross, parse_rule_shapes),
                mapper,  # type: ignore[arg-type]
                name="shacl_rules",
                advanced=True,
            ),
        ]
    )
    outcome = composite.validate([{"category": "x"}], ["category"], "ns", "v1")
    assert not outcome.skipped
    results = {e["name"]: e["result"] for e in rules_applied(outcome)[0]}
    assert results == {
        "Claim request must state charge category": "passed",
        "Amount must fit the region": "not_checked",
    }


def test_every_check_of_a_rule_with_several_checks_reports_the_rules_name():
    both = _marked(
        PREFIX
        + "t:TwoChecksShape a sh:NodeShape ; sh:targetClass t:Request ;"
        + f" sh:sparql [ sh:message 'a' ; sh:select '{_FIRES_ON_BAD_USE}' ] ;"
        + " sh:sparql [ sh:message 'b' ; sh:select 'SELECT $this WHERE { FILTER(false) }' ] .",
        "r6",
        "A rule with two checks",
    )
    composite = _composite("", both)
    outcome = composite.validate_graph(_data(**{**NONE_FIRE, "bad_use": True}), "ns", "v1")
    assert {w.rule for w in outcome.warnings} == {"A rule with two checks"}
    assert [e["result"] for e in rules_applied(outcome)[0]] == ["violated"]


def test_a_rule_whose_shape_raised_is_not_reported_as_passed(monkeypatch):
    real = RuntimeShaclValidator._pyshacl

    def flaky(self, data_graph, shapes_graph):
        if Literal("r2") in set(shapes_graph.objects(None, RULE_ID)):
            raise RuntimeError("the second rule's shape cannot run")
        return real(self, data_graph, shapes_graph)

    monkeypatch.setattr(RuntimeShaclValidator, "_pyshacl", flaky)
    outcome = _composite(*_published()).validate_graph(_data(**NONE_FIRE), "ns", "v1")
    assert outcome.skip_reason is not None  # partial: one shape could not run
    assert {e["name"]: e["result"] for e in rules_applied(outcome)[0]} == {
        "Claim request must state charge category": "passed",
        "Permitted use must match trust tuition permission": "passed",
        "Trust cannot both exclude and permit tuition": "not_checked",
    }


def test_merge_outcomes_keeps_a_rule_one_plugin_ran_and_another_could_not():
    from coa_common.shacl import merge_outcomes
    from coa_common.shacl.rule_identity import RuleRef
    from coa_common.shacl.runtime_validator import ConformanceWarning, SkipReason, ValidationOutcome

    shared, only_skipped = RuleRef("a", "Ran in one plugin"), RuleRef("b", "Never ran")
    ran = ValidationOutcome(
        warnings=[ConformanceWarning(0, "shape", "m", rule=shared.name, rule_id=shared.rule_id)],
        rules_evaluated=[shared],
    )
    skipped = ValidationOutcome(
        skipped=True,
        skip_reason=SkipReason.NO_CONSTRAINED_COLUMN,
        rules_not_evaluated=[shared, only_skipped],
    )
    merged = merge_outcomes([("shacl_constraints", ran), ("shacl_rules", skipped)])
    assert merged.rules_evaluated == [shared]
    assert merged.rules_not_evaluated == [only_skipped]
    assert [(w.rule, w.rule_id) for w in merged.warnings] == [(shared.name, shared.rule_id)]
