# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Inference must emit COMPILABLE rule params, or honestly downgrade.

Found on the deployed environment: induction inferred a cross-field check as
``{"constraint_type": "custom", "params": {}}`` with the description
"resolved_date must be after or equal to filed_date". ``compile_rules_to_shacl``
deliberately refuses to fabricate SPARQL from free text, so that constraint was
never enforced — yet the panel presented it identically to enforced ones.

Root cause was the PROMPT, not the compiler: ``_INFER_SYSTEM`` listed
``temporal`` as a focus type while its only date-ordering *example* was labelled
``custom`` with empty params, and never mentioned ``operator``/``other_property``
at all. The model copied the example.

These tests pin both halves of the fix:
  * the prompt teaches the exact param keys + operator vocabulary the compiler
    reads (parsed from ``_RULE_SPARQL_OP``, so it cannot drift);
  * ingest validates what actually came back, downgrading an under-specified
    rule to advisory instead of letting it masquerade as enforceable.
"""

from __future__ import annotations

import pytest
from coa_ontology.validation.shapes.config import (
    _RULE_SPARQL_OP,
    ConstraintConfig,
    ConstraintSource,
    ConstraintType,
    compile_rules_to_shacl,
)
from coa_ontology.validation.shapes.nl_generator import (
    _INFER_SYSTEM,
    _normalize_inferred_constraint,
)

pytestmark = pytest.mark.unit

PREFIX = "https://ex.org/kg#"


def _raw(ctype: str, params: dict | None, name: str = "filedDate") -> dict:
    return {
        "property_path": f"{PREFIX}claims_{name}",
        "property_name": name,
        "constraint_type": ctype,
        "params": params,
        "description": "resolved_date must be after or equal to filed_date",
    }


# ── the prompt half ───────────────────────────────────────────────────────


def test_prompt_documents_every_operator_the_compiler_accepts() -> None:
    """A steward-facing operator the prompt omits is one the LLM will never emit."""
    assert _RULE_SPARQL_OP, "operator table is empty -- test would be vacuous"
    for op in _RULE_SPARQL_OP:
        assert op in _INFER_SYSTEM, f"prompt never mentions operator {op!r}"


def test_prompt_documents_the_required_param_keys() -> None:
    assert "other_property" in _INFER_SYSTEM
    assert "operator" in _INFER_SYSTEM


def test_prompt_example_for_date_ordering_is_not_custom() -> None:
    """The regression: the worked example taught the model the wrong type.

    The date-ordering example must be `temporal` with structured params. If it
    reverts to `custom`/empty params the model copies that and every cross-field
    constraint silently stops being enforceable.
    """
    marker = '"description": "effective date must be before expiration date"'
    assert marker in _INFER_SYSTEM
    example = _INFER_SYSTEM[_INFER_SYSTEM.index("policy_effectiveDate") : _INFER_SYSTEM.index(marker)]
    assert '"temporal"' in example
    assert '"operator"' in example
    assert '"other_property"' in example
    assert '"params": {}' not in example


# ── the ingest half ───────────────────────────────────────────────────────


@pytest.mark.parametrize("ctype", ["temporal", "cross_field"])
def test_underspecified_rule_downgrades_to_advisory(ctype: str) -> None:
    out = _normalize_inferred_constraint(_raw(ctype, {}))
    assert out.constraint_type == ConstraintType.CUSTOM
    # The description is the only useful part of an under-specified rule; keep it.
    assert "resolved_date" in out.description
    assert out.enabled is True


@pytest.mark.parametrize(
    "params",
    [
        {"operator": "lessThan"},  # no other_property
        {"other_property": f"{PREFIX}claims_resolvedDate"},  # no operator
        {"operator": "notAnOperator", "other_property": f"{PREFIX}claims_resolvedDate"},
        {"operator": "lessThan", "other_property": "not-an-iri"},
    ],
)
def test_partial_or_invalid_params_downgrade(params: dict) -> None:
    out = _normalize_inferred_constraint(_raw("temporal", params))
    assert out.constraint_type == ConstraintType.CUSTOM


@pytest.mark.parametrize("ctype", ["temporal", "cross_field"])
def test_wellformed_rule_survives_and_is_gated_by_review_not_enabled(ctype: str) -> None:
    """A compilable rule survives; review (Pending → Active) is the opt-in, so
    ``enabled`` stays True and approving alone enforces it."""
    out = _normalize_inferred_constraint(
        _raw(ctype, {"operator": "lessThanOrEquals", "other_property": f"{PREFIX}claims_resolvedDate"})
    )
    assert out.constraint_type == ctype
    assert out.enabled is True
    assert out.source == ConstraintSource.LLM_INFERRED


def test_value_constraints_stay_enabled_and_untouched() -> None:
    out = _normalize_inferred_constraint(
        {
            "property_path": f"{PREFIX}claims_claimAmount",
            "property_name": "claimAmount",
            "constraint_type": "positive",
            "params": {"min_exclusive": 0},
            "description": "amount must be positive",
        }
    )
    assert out.constraint_type == ConstraintType.POSITIVE
    assert out.enabled is True
    assert out.params == {"min_exclusive": 0}


def test_missing_type_and_null_params_do_not_crash() -> None:
    out = _normalize_inferred_constraint(
        {
            "property_path": f"{PREFIX}claims_x",
            "property_name": "x",
            "params": None,
            "description": "d",
        }
    )
    assert out.constraint_type == ConstraintType.CUSTOM
    assert out.params == {}


# ── end-to-end: normalized output actually compiles ───────────────────────


def test_normalized_rule_compiles_to_sh_sparql_once_enabled() -> None:
    """The point of the whole change: inference output now reaches the artifact."""
    pc = _normalize_inferred_constraint(
        _raw("temporal", {"operator": "lessThanOrEquals", "other_property": f"{PREFIX}claims_resolvedDate"})
    )
    pc.enabled = True  # steward opt-in
    cfg = ConstraintConfig.model_validate(
        {
            "classes": [
                {
                    "class_uri": f"{PREFIX}claims",
                    "class_name": "claims",
                    "constraints": [pc.model_dump()],
                }
            ]
        }
    )
    ttl = compile_rules_to_shacl(cfg, PREFIX)
    assert "sh:sparql" in ttl
    assert "claims_resolvedDate" in ttl
    assert "<=" in ttl


def test_downgraded_rule_compiles_to_nothing() -> None:
    """Negative control: the advisory path must stay inert."""
    pc = _normalize_inferred_constraint(_raw("temporal", {}))
    pc.enabled = True
    cfg = ConstraintConfig.model_validate(
        {
            "classes": [
                {
                    "class_uri": f"{PREFIX}claims",
                    "class_name": "claims",
                    "constraints": [pc.model_dump()],
                }
            ]
        }
    )
    assert compile_rules_to_shacl(cfg, PREFIX) == ""


# ── the prompt + ingest teach the new value-constraint types ───────


def test_prompt_documents_the_new_value_constraint_types() -> None:
    """range_min / range_max / has_value must appear in the inference prompt,
    or the LLM will never emit them and TR-1003 conditions stay un-compilable."""
    for token in ("range_min", "range_max", "has_value"):
        assert token in _INFER_SYSTEM, f"prompt never mentions value type {token!r}"
    # And the param keys the compiler reads for each.
    assert "min_inclusive" in _INFER_SYSTEM
    assert "max_inclusive" in _INFER_SYSTEM


@pytest.mark.parametrize(
    "ctype,params",
    [
        ("range_min", {"min_inclusive": 18}),
        ("range_max", {"max_inclusive": 75000}),
        ("has_value", {"value": True}),
    ],
)
def test_new_value_constraints_stay_enabled_and_untouched(ctype: str, params: dict) -> None:
    """Value constraints are decidable from one value, so (like positive)
    they land enabled with their params preserved verbatim — no steward opt-in,
    no downgrade."""
    out = _normalize_inferred_constraint(
        {
            "property_path": f"{PREFIX}req_x",
            "property_name": "x",
            "constraint_type": ctype,
            "params": params,
            "description": "d",
        }
    )
    assert out.constraint_type == ConstraintType(ctype)
    assert out.enabled is True
    assert out.params == params


# ── the prompt + ingest teach the one-hop other_subject_path ───────


def test_prompt_documents_the_cross_node_hop() -> None:
    """The cross-node hop keyword must be documented, or the LLM can only ever
    emit same-node comparisons."""
    assert "other_subject_path" in _INFER_SYSTEM


def test_cross_node_rule_with_valid_hop_survives_disabled() -> None:
    """A well-formed cross_field rule carrying a valid one-hop other_subject_path
    survives as cross_field, enforced once approved (same contract as a
    same-node rule)."""
    out = _normalize_inferred_constraint(
        {
            "property_path": f"{PREFIX}req_permittedUse",
            "property_name": "permittedUse",
            "constraint_type": "cross_field",
            "params": {
                "operator": "equals",
                "other_property": f"{PREFIX}trust_permitsTuition",
                "other_subject_path": f"{PREFIX}req_fromTrust",
            },
            "description": "permittedUse must equal the trust's permitsTuition",
        }
    )
    assert out.constraint_type == ConstraintType.CROSS_FIELD
    assert out.enabled is True
    assert out.params["other_subject_path"] == f"{PREFIX}req_fromTrust"


def test_cross_node_rule_with_malformed_hop_downgrades_to_advisory() -> None:
    """A non-IRI other_subject_path would be rejected by the compiler and leave
    the rule silently inert; ingest must downgrade it loudly to advisory so the
    steward sees why — mirroring the other_property malformed-IRI contract."""
    out = _normalize_inferred_constraint(
        {
            "property_path": f"{PREFIX}req_permittedUse",
            "property_name": "permittedUse",
            "constraint_type": "cross_field",
            "params": {
                "operator": "equals",
                "other_property": f"{PREFIX}trust_permitsTuition",
                "other_subject_path": "not-an-iri",
            },
            "description": "permittedUse must equal the trust's permitsTuition",
        }
    )
    assert out.constraint_type == ConstraintType.CUSTOM


def test_normalized_cross_node_rule_compiles_with_hop_once_enabled() -> None:
    """End-to-end: a valid cross-node rule reaches the RULES artifact as a
    one-hop sh:sparql SELECT."""
    pc = _normalize_inferred_constraint(
        {
            "property_path": f"{PREFIX}req_permittedUse",
            "property_name": "permittedUse",
            "constraint_type": "cross_field",
            "params": {
                "operator": "equals",
                "other_property": f"{PREFIX}trust_permitsTuition",
                "other_subject_path": f"{PREFIX}req_fromTrust",
            },
            "description": "permittedUse must equal the trust's permitsTuition",
        }
    )
    pc.enabled = True  # steward opt-in
    cfg = ConstraintConfig.model_validate(
        {
            "classes": [
                {
                    "class_uri": f"{PREFIX}req",
                    "class_name": "req",
                    "constraints": [pc.model_dump()],
                }
            ]
        }
    )
    ttl = compile_rules_to_shacl(cfg, PREFIX)
    assert "sh:sparql" in ttl
    assert "?other_node" in ttl
    assert "req_fromTrust" in ttl
    assert "trust_permitsTuition" in ttl
