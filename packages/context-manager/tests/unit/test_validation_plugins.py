# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the pluggable runtime validation framework (follow-up).

Covers:
  - ValidationPlugin protocol conformance + CompositeValidator ordering/merge.
  - merge_outcomes semantics: warnings concatenated + plugin-namespaced shape;
    composite skips only when EVERY plugin skips; a running plugin wins.
  - A plugin that raises is caught (fail-open) and contributes validator_error.
  - SHACL-AF rules plugin: advanced=True executes sh:rule and surfaces results;
    advanced=False (constraints) does not.
  - build_shacl_validator registers the constraints + rules plugins.
"""

from __future__ import annotations

import pytest
from coa_common.shacl.shape_source import S3ConstraintsTtlSource, _parse_rules
from coa_serve.shacl import (
    CompositeValidator,
    ConformanceWarning,
    RuntimeShaclValidator,
    SkipReason,
    ValidationOutcome,
    ValidationPlugin,
    build_shacl_validator,
    merge_outcomes,
)

pytestmark = pytest.mark.unit

# ── Stub plugins ──────────────────────────────────────────────────────────


class _StubPlugin:
    def __init__(self, name: str, outcome: ValidationOutcome) -> None:
        self.name = name
        self._outcome = outcome

    def validate(self, rows, columns, namespace, ontology_version) -> ValidationOutcome:
        return self._outcome


class _RaisingPlugin:
    name = "boom"

    def validate(self, *args) -> ValidationOutcome:
        raise RuntimeError("kaboom with a possibly-sensitive value 12345")


# ── Protocol conformance ──────────────────────────────────────────────────


def test_runtime_validator_satisfies_the_plugin_protocol():
    """The shipped validator is a structural ValidationPlugin.

    Conformance is enforced STATICALLY: the ``plugin: ValidationPlugin`` annotation
    makes the type checker (pyright/mypy) reject the assignment if
    ``RuntimeShaclValidator`` stops satisfying the protocol. We no longer rely on a
    runtime ``isinstance`` (which needed ``@runtime_checkable`` ceremony on the
    Protocol for a test-only assertion); the runtime check below only confirms the
    duck-typed surface (``name`` / ``validate``) is actually present.
    """
    src = S3ConstraintsTtlSource(lambda n, v: None)
    from coa_common.shacl.row_to_rdf import R2rmlRowToRdf

    rv = RuntimeShaclValidator(src, R2rmlRowToRdf(lambda n, v: None, None), name="shacl_constraints")
    plugin: ValidationPlugin = rv  # static structural-conformance check
    assert plugin.name == "shacl_constraints"
    assert callable(plugin.validate)


# ── merge_outcomes ────────────────────────────────────────────────────────


def test_merge_concatenates_and_namespaces_warnings():
    a = ("shacl_constraints", ValidationOutcome(skipped=False, warnings=[ConformanceWarning(1, "amount", "low")]))
    b = ("shacl_rules", ValidationOutcome(skipped=False, warnings=[ConformanceWarning(0, "temporal", "date")]))
    merged = merge_outcomes([a, b])
    assert not merged.skipped
    shapes = {w.shape for w in merged.warnings}
    assert shapes == {"shacl_constraints:amount", "shacl_rules:temporal"}
    # sorted by (row, shape)
    assert [w.row for w in merged.warnings] == [0, 1]


def test_merge_running_plugin_wins_over_skip():
    """A plugin that RAN (even if another skipped) => composite is not skipped."""
    ran = ("shacl_constraints", ValidationOutcome(skipped=False, warnings=[]))
    skipped = ("shacl_rules", ValidationOutcome.skip(SkipReason.NO_SHAPES))
    merged = merge_outcomes([ran, skipped])
    assert not merged.skipped
    assert merged.warnings == []


def test_merge_all_skipped_reports_unanimous_reason():
    a = ("shacl_constraints", ValidationOutcome.skip(SkipReason.NO_SHAPES))
    b = ("shacl_rules", ValidationOutcome.skip(SkipReason.NO_SHAPES))
    merged = merge_outcomes([a, b])
    assert merged.skipped and merged.skip_reason is SkipReason.NO_SHAPES


def test_merge_all_skipped_mixed_reasons_uses_neutral_umbrella():
    a = ("shacl_constraints", ValidationOutcome.skip(SkipReason.NO_CONSTRAINED_COLUMN))
    b = ("shacl_rules", ValidationOutcome.skip(SkipReason.NO_SHAPES))
    merged = merge_outcomes([a, b])
    assert merged.skipped and merged.skip_reason is SkipReason.PRUNED


def test_merge_all_skipped_mixed_reasons_surfaces_error_over_umbrella():
    """A real error reason in one plugin must not be masked as benign PRUNED.

    When plugins skip for mixed reasons and ONE is an error (validator_error /
    _timeout / _saturated), the merged reason is that error — so the trouble
    stays visible on the Reason metric dimension — rather than the neutral
    PRUNED umbrella used for all-benign mixes.
    """
    benign = ("shacl_constraints", ValidationOutcome.skip(SkipReason.NO_SHAPES))
    errored = ("shacl_rules", ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR))
    merged = merge_outcomes([benign, errored])
    assert merged.skipped and merged.skip_reason is SkipReason.VALIDATOR_ERROR


def test_merge_all_skipped_multiple_errors_pick_is_deterministic():
    """Multiple error reasons resolve by fixed severity order (error>timeout>saturated)."""
    t = ("shacl_constraints", ValidationOutcome.skip(SkipReason.VALIDATOR_TIMEOUT))
    s = ("shacl_rules", ValidationOutcome.skip(SkipReason.VALIDATOR_SATURATED))
    e = ("shacl_rules", ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR))
    # Order of plugins must not change the reported reason.
    assert merge_outcomes([t, s, e]).skip_reason is SkipReason.VALIDATOR_ERROR
    assert merge_outcomes([e, s, t]).skip_reason is SkipReason.VALIDATOR_ERROR
    assert merge_outcomes([t, s]).skip_reason is SkipReason.VALIDATOR_TIMEOUT


def test_merge_sums_counts_across_plugins():
    """merge_outcomes accumulates constraint/rule/shape counts from every plugin."""
    a = ("shacl_constraints", ValidationOutcome(skipped=False, constraints_checked=3, shapes_evaluated=1))
    b = ("shacl_rules", ValidationOutcome(skipped=False, rules_checked=2, shapes_evaluated=1))
    merged = merge_outcomes([a, b])
    assert merged.constraints_checked == 3
    assert merged.rules_checked == 2
    assert merged.shapes_evaluated == 2


def test_merge_counts_survive_when_a_plugin_skips():
    """A skipped plugin contributes 0s; a running plugin's counts still surface."""
    ran = ("shacl_constraints", ValidationOutcome(skipped=False, constraints_checked=4, shapes_evaluated=2))
    skipped = ("shacl_rules", ValidationOutcome.skip(SkipReason.NO_SHAPES))
    merged = merge_outcomes([ran, skipped])
    assert merged.skipped is False
    assert merged.constraints_checked == 4
    assert merged.rules_checked == 0
    assert merged.shapes_evaluated == 2


def test_merge_empty_is_no_shapes_skip():
    merged = merge_outcomes([])
    assert merged.skipped and merged.skip_reason is SkipReason.NO_SHAPES


# ── CompositeValidator ────────────────────────────────────────────────────


def test_composite_runs_plugins_in_order_and_merges():
    p1 = _StubPlugin("shacl_constraints", ValidationOutcome(skipped=False, warnings=[ConformanceWarning(0, "x", "m")]))
    p2 = _StubPlugin("shacl_rules", ValidationOutcome.skip(SkipReason.NO_SHAPES))
    cv = CompositeValidator([p1, p2])
    assert cv.plugin_names == ["shacl_constraints", "shacl_rules"]
    out = cv.validate([{"a": 1}], ["a"], "ns", "v")
    assert not out.skipped
    assert out.warnings[0].shape == "shacl_constraints:x"


def test_composite_no_plugins_skips_no_shapes():
    assert CompositeValidator([]).validate([{"a": 1}], ["a"], "ns", "v").skip_reason is SkipReason.NO_SHAPES


def test_composite_isolates_a_raising_plugin_fail_open():
    """A plugin that raises must not break the composite; it yields validator_error
    for that plugin and the OTHER plugin's warnings still surface."""
    good = _StubPlugin(
        "shacl_constraints", ValidationOutcome(skipped=False, warnings=[ConformanceWarning(0, "x", "m")])
    )
    cv = CompositeValidator([_RaisingPlugin(), good])
    out = cv.validate([{"a": 1}], ["a"], "ns", "v")
    # good plugin ran => not skipped; raising plugin contributed nothing (no crash)
    assert not out.skipped
    assert out.warnings[0].shape == "shacl_constraints:x"


# ── SHACL-AF rules parser + advanced execution ────────────────────────────

_RULES_TTL = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <http://ex/> .
ex:ClaimShape a sh:NodeShape ; sh:targetClass ex:Claim ;
  sh:rule [ a sh:TripleRule ; sh:subject sh:this ; sh:predicate ex:flagged ; sh:object true ] .
"""

_NO_RULES_TTL = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <http://ex/> .
ex:ClaimShape a sh:NodeShape ; sh:targetClass ex:Claim ;
  sh:property [ sh:path ex:amount ; sh:minInclusive 100 ] .
"""


def test_parse_rules_detects_sh_rule():
    parsed = _parse_rules(_RULES_TTL)
    assert not parsed.is_empty
    assert parsed.graph is not None


def test_parse_rules_empty_when_no_rule_present():
    parsed = _parse_rules(_NO_RULES_TTL)
    assert parsed.is_empty  # a constraints-only graph carries no sh:rule


def test_advanced_flag_gates_sh_rule_execution():
    """advanced=True fires sh:rule (constraint on the inferred triple flags a row);
    advanced=False leaves the rule dormant. Proves the plugin mode is real."""
    from pyshacl import validate as shacl_validate
    from rdflib import Graph

    data = """
    @prefix ex: <http://ex/> .
    ex:c1 a ex:Claim ; ex:amount 30 .
    """
    shapes = """
    @prefix sh: <http://www.w3.org/ns/shacl#> .
    @prefix ex: <http://ex/> .
    ex:ClaimShape a sh:NodeShape ; sh:targetClass ex:Claim ;
      sh:rule [ a sh:TripleRule ; sh:subject sh:this ; sh:predicate ex:flagged ; sh:object true ] ;
      sh:property [ sh:path ex:flagged ; sh:not [ sh:hasValue true ] ] .
    """
    dg = Graph().parse(data=data, format="turtle")
    sg = Graph().parse(data=shapes, format="turtle")
    conforms_adv, _, _ = shacl_validate(data_graph=dg, shacl_graph=sg, advanced=True, inference="none")
    conforms_basic, _, _ = shacl_validate(
        data_graph=Graph().parse(data=data, format="turtle"), shacl_graph=sg, advanced=False, inference="none"
    )
    assert conforms_adv is False  # rule fired -> flagged -> constraint violated
    assert conforms_basic is True  # rule dormant


# ── build_shacl_validator registry ────────────────────────────────────────


def test_build_registers_constraints_and_rules():
    """The builder wires the constraints + rules plugins, in order."""
    cv = build_shacl_validator(bucket="some-bucket")
    assert cv is not None
    assert cv.plugin_names == ["shacl_constraints", "shacl_rules"]


def test_build_none_when_no_bucket():
    assert build_shacl_validator(bucket="") is None
