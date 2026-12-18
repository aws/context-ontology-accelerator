# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Segments: which members, as a stored object.

A segment owns typed parameters, presets and exactly one body. It never carries a
measure, metric metadata or joins: joins are namespace relationships.
Numbers are exact decimals, stored as decimal strings.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

from coa_common.governed_model import _shape
from coa_common.governed_model._values import exact_number, stored_number
from coa_common.governed_model.bodies import (
    Body,
    SqlBody,
    body_parameters,
    decode_body,
    encode_body,
    parameter_operators,
)
from coa_common.governed_model.governance import Governance, decode_governance, encode_governance
from coa_common.governed_model.refusals import OUT_OF_BOUNDS, SCHEMA_VALIDATION, ModelError
from coa_common.governed_model.sparql_text import parse_sparql

PARAMETER_TYPES = frozenset({"number", "enum", "entity"})
COMPARISON_OPERATORS = frozenset({">", ">=", "<", "<=", "="})
TEMPLATE_OPERATOR = ">"
"""A number (score threshold) parameter is strict by default: another operator needs ``operatorOverride``."""
ABSENCE_SEMANTICS = frozenset({"no_row_or_edge"})
"""A missing row or edge is not a member; a stored 0 or null is never assumed."""


@dataclass(frozen=True)
class Parameter:
    """A typed, bounded segment parameter."""

    name: str
    type: str
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    default: Decimal | str | None = None
    allowed_values: tuple[str, ...] = ()
    entity_class: str | None = None
    operator: str | None = None
    operator_override: bool = False
    # Other words for a value, as the question may say it: alias -> the allowed value (enum) or member IRI (entity).
    value_synonyms: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SegmentMatching:
    """The words a question uses for a segment, read by the Tier 1 matcher on SQL and graph segments alike.

    ``triggers`` are the phrases that introduce the segment's value ("bought", "fans of"); ``synonyms`` are other
    names for the segment itself.
    """

    triggers: tuple[str, ...] = ()
    synonyms: tuple[str, ...] = ()


@dataclass(frozen=True)
class SegmentScope:
    """Where a segment applies: one dataset, or one entity."""

    dataset: str | None = None
    entity_id: str | None = None


@dataclass(frozen=True)
class Segment:
    """A stored segment at one revision."""

    segment_id: str
    name: str
    scope: SegmentScope
    body: Body
    parameters: tuple[Parameter, ...] = ()
    presets: dict[str, dict[str, Decimal | str]] = field(default_factory=dict)
    revision: int = 1
    governance: Governance = Governance()
    absence: str | None = None
    description: str | None = None
    matching: SegmentMatching = SegmentMatching()


def check_value(parameter: Parameter, value: Any, where: str) -> Decimal | str:
    """Admit one value for ``parameter``: in bounds, in the enum, or an IRI."""
    if parameter.type == "number":
        number = exact_number(value, where)
        low, high = parameter.minimum, parameter.maximum
        if (low is not None and number < low) or (high is not None and number > high):
            raise ModelError(OUT_OF_BOUNDS, f"{where} {number} is outside [{low}, {high}]")
        return number
    if parameter.type == "enum":
        if value not in parameter.allowed_values:
            raise ModelError(OUT_OF_BOUNDS, f"{where} {value!r} is not an allowed value")
        return str(value)
    member = _shape.iri(value, where)
    if parameter.allowed_values and member not in parameter.allowed_values:  # declared member IRIs
        raise ModelError(OUT_OF_BOUNDS, f"{where} {member!r} is not an allowed value")
    return member


def _parameter(value: Any) -> Parameter:
    doc = _shape.mapping(value, "parameters[]")
    _shape.members(
        doc,
        "parameters[]",
        ("name", "type"),
        (
            "minimum",
            "maximum",
            "default",
            "allowedValues",
            "entityClass",
            "operator",
            "operatorOverride",
            "valueSynonyms",
        ),
    )
    name = _shape.ident(doc["name"], "parameter.name")
    kind = _shape.choice(doc["type"], PARAMETER_TYPES, f"parameter {name}.type")
    bounds = {k: exact_number(doc[k], f"{name}.{k}") for k in ("minimum", "maximum") if k in doc}
    if kind != "number" and bounds:
        raise ModelError(SCHEMA_VALIDATION, f"parameter {name} declares bounds on a {kind} parameter")
    if "minimum" in bounds and "maximum" in bounds and bounds["minimum"] > bounds["maximum"]:
        raise ModelError(SCHEMA_VALIDATION, f"parameter {name} has minimum above maximum")
    member = _shape.iri if kind == "entity" else _shape.text  # an entity's allowed values are member IRIs
    allowed = tuple(member(v, f"{name}.allowedValues[]") for v in doc.get("allowedValues", []))
    if kind == "enum" and not allowed:
        raise ModelError(SCHEMA_VALIDATION, f"enum parameter {name} declares no allowedValues")
    entity_class = _shape.iri(doc.get("entityClass"), f"{name}.entityClass") if kind == "entity" else None
    operator = _shape.choice(doc["operator"], COMPARISON_OPERATORS, f"{name}.operator") if "operator" in doc else None
    override = _shape.flag(doc.get("operatorOverride", False), f"{name}.operatorOverride")
    if override and operator is None:
        raise ModelError(SCHEMA_VALIDATION, f"parameter {name} sets operatorOverride without an operator")
    declared = Parameter(
        name, kind, bounds.get("minimum"), bounds.get("maximum"), None, allowed, entity_class, operator, override
    )
    if "valueSynonyms" in doc:
        declared = replace(declared, value_synonyms=_value_synonyms(declared, doc["valueSynonyms"]))
    if "default" not in doc:
        return declared
    default = check_value(declared, doc["default"], f"parameter {name}.default")
    return replace(declared, default=default)


def _check_operators(parameters: tuple[Parameter, ...], body: Body) -> None:
    """A declared operator is exactly what the body compares the parameter with; non-strict needs an override."""
    compared = parameter_operators(body)
    for p in parameters:
        if p.operator is None:
            continue
        if compared.get(p.name, set()) != {p.operator}:
            found = sorted(compared.get(p.name, set())) or "nothing"
            raise ModelError(
                SCHEMA_VALIDATION, f"parameter {p.name} declares {p.operator} but the body compares {found}"
            )
        if p.type == "number" and p.operator != TEMPLATE_OPERATOR and not p.operator_override:
            raise ModelError(
                SCHEMA_VALIDATION,
                f"parameter {p.name} declares {p.operator}, not the template's strict {TEMPLATE_OPERATOR};"
                " set operatorOverride: true",
            )


def missing_semantics(segment: Segment) -> list[str]:
    """What a segment must still declare to register where semantics are required."""
    compared = parameter_operators(segment.body)
    missing = [f"parameter {p.name}.operator" for p in segment.parameters if p.name in compared and p.operator is None]
    return missing + ([] if segment.absence else ["absence"])


def _scope(value: Any) -> SegmentScope:
    doc = _shape.mapping(value, "segment.scope")
    _shape.members(doc, "segment.scope", (), ("dataset", "entityId"))
    if len(doc) != 1:
        raise ModelError(SCHEMA_VALIDATION, "segment.scope needs exactly one of dataset or entityId")
    if "dataset" in doc:
        return SegmentScope(dataset=_shape.ident(doc["dataset"], "segment.scope.dataset"))
    return SegmentScope(entity_id=_shape.text(doc["entityId"], "segment.scope.entityId"))


def _presets(value: Any, parameters: tuple[Parameter, ...]) -> dict[str, dict[str, Decimal | str]]:
    by_name = {p.name: p for p in parameters}
    presets: dict[str, dict[str, Decimal | str]] = {}
    for phrase, bindings in _shape.mapping(value, "segment.presets").items():
        bound: dict[str, Decimal | str] = {}
        for name, raw in _shape.mapping(bindings, f"preset {phrase}").items():
            if name not in by_name:
                raise ModelError(SCHEMA_VALIDATION, f"preset {phrase!r} binds undeclared parameter {name!r}")
            bound[name] = check_value(by_name[name], raw, f"preset {phrase}.{name}")
        presets[_shape.text(phrase, "preset phrase")] = bound
    return presets


def _authored(value: Any, parameters: set[str]) -> Any:
    """A body authored as text becomes the typed tree; it is never stored as text.

    ``{"sqlText": t}`` is ``{"sql": {"predicate": t}}``, and a string ``sparql`` is its text for ``?member``.
    Both then parse with the finite grammars, so a subquery or sub-SELECT is ``unsupported_syntax``.
    """
    if isinstance(value, dict) and len(value) == 1 and "sqlText" in value:
        return {"sql": {"predicate": _shape.text(value["sqlText"], "body.sqlText")}}
    member = value.get("sparql") if isinstance(value, dict) and len(value) == 1 else None
    if isinstance(member, str):
        member = {"languageVersion": "1.1", "memberVariable": "member", "text": member}
    if not isinstance(member, dict) or "text" not in member:
        return value
    _shape.members(member, "body.sparql", ("languageVersion", "memberVariable", "text"))
    tree = parse_sparql(_shape.text(member["text"], "body.sparql.text"), str(member["memberVariable"]), parameters)
    return {"sparql": {**tree, "languageVersion": member["languageVersion"]}}


def decode_segment(value: Any, segment_id: str, revision: int = 1) -> Segment:
    """Admit a segment document (lookup-free checks only), or raise ``ModelError``."""
    doc = _shape.mapping(value, "segment")
    _shape.members(
        doc,
        "segment",
        ("name", "scope", "body"),
        ("parameters", "presets", "governance", "absence", "description", "matching"),
    )
    parameters = tuple(_parameter(p) for p in _shape.listed(doc.get("parameters", []), "parameters", True))
    _shape.unique([p.name for p in parameters], "segment.parameters")
    body = decode_body(_authored(doc["body"], {p.name for p in parameters}))
    if isinstance(body, SqlBody) and not body.conditions:
        raise ModelError(
            SCHEMA_VALIDATION, "a segment needs at least one comparison; an empty predicate selects every row"
        )
    undeclared = sorted(body_parameters(body) - {p.name for p in parameters})
    if undeclared:
        raise ModelError(SCHEMA_VALIDATION, f"the body references undeclared parameters {undeclared}")
    _check_operators(parameters, body)
    absence = _shape.choice(doc["absence"], ABSENCE_SEMANTICS, "segment.absence") if "absence" in doc else None
    description = _description(doc["description"]) if "description" in doc else None
    return Segment(
        segment_id=segment_id,
        name=_shape.ident(doc["name"], "segment.name"),
        scope=_scope(doc["scope"]),
        body=body,
        parameters=parameters,
        presets=_presets(doc.get("presets", {}), parameters),
        revision=revision,
        governance=decode_governance(doc.get("governance", {}), "segment.governance"),
        absence=absence,
        description=description,
        matching=_matching(doc.get("matching", {})),
    )


MATCHING_WORDS_MAX = 64
"""At most this many triggers, synonyms or value synonyms per segment or parameter."""


def _words(value: Any, where: str) -> tuple[str, ...]:
    """Non-blank phrases, each unique ignoring case and surrounding space, at most ``MATCHING_WORDS_MAX``."""
    words = tuple(_shape.text(v, f"{where}[]").strip() for v in _shape.listed(value, where, allow_empty=True))
    if any(not w for w in words):
        raise ModelError(SCHEMA_VALIDATION, f"{where} must not contain a blank phrase")
    if len(words) > MATCHING_WORDS_MAX:
        raise ModelError(SCHEMA_VALIDATION, f"{where} has more than {MATCHING_WORDS_MAX} phrases")
    _shape.unique([w.casefold() for w in words], where)
    return words


def _matching(value: Any) -> SegmentMatching:
    doc = _shape.mapping(value, "segment.matching")
    _shape.members(doc, "segment.matching", (), ("triggers", "synonyms"))
    return SegmentMatching(
        triggers=_words(doc.get("triggers", []), "segment.matching.triggers"),
        synonyms=_words(doc.get("synonyms", []), "segment.matching.synonyms"),
    )


def _value_synonyms(parameter: Parameter, value: Any) -> dict[str, str]:
    """``alias -> value`` for an enum or entity parameter; each value must be one the parameter accepts."""
    where = f"parameter {parameter.name}.valueSynonyms"
    if parameter.type == "number":
        raise ModelError(SCHEMA_VALIDATION, f"{where} applies to enum and entity parameters only")
    doc = _shape.mapping(value, where)
    aliases = _words(list(doc), where)
    out: dict[str, str] = {}
    for alias, raw in zip(aliases, doc.values(), strict=True):
        out[alias] = str(check_value(parameter, raw, f"{where}[{alias!r}]"))
    return out


DESCRIPTION_MAX = 2048
"""A segment description's length bound, the platform's asset-description bound."""


def _description(value: Any) -> str:
    """User-authored text, read as data and never evaluated: a non-blank string of at most ``DESCRIPTION_MAX``."""
    text = _shape.text(value, "segment.description")
    if not text.strip():
        raise ModelError(SCHEMA_VALIDATION, "segment.description must not be blank")
    if len(text) > DESCRIPTION_MAX:
        raise ModelError(SCHEMA_VALIDATION, f"segment.description is longer than {DESCRIPTION_MAX} characters")
    return text


def _stored(value: Decimal | str | None) -> Any:
    return stored_number(value) if isinstance(value, Decimal) else value


def _encode_parameter(p: Parameter) -> dict[str, Any]:
    out: dict[str, Any] = {"name": p.name, "type": p.type}
    optional = {"minimum": p.minimum, "maximum": p.maximum, "default": p.default, "entityClass": p.entity_class}
    out.update({k: _stored(v) for k, v in optional.items() if v is not None})
    if p.allowed_values:
        out["allowedValues"] = list(p.allowed_values)
    if p.operator is not None:
        out["operator"] = p.operator
    if p.operator_override:
        out["operatorOverride"] = True
    if p.value_synonyms:
        out["valueSynonyms"] = dict(p.value_synonyms)
    return out


def encode_segment(segment: Segment) -> dict[str, Any]:
    """The canonical stored document (id and revision live on the envelope)."""
    scope = {"dataset": segment.scope.dataset} if segment.scope.dataset else {"entityId": segment.scope.entity_id}
    out = {
        "name": segment.name,
        "scope": scope,
        "parameters": [_encode_parameter(p) for p in segment.parameters],
        "presets": {k: {n: _stored(v) for n, v in b.items()} for k, b in segment.presets.items()},
        "body": encode_body(segment.body),
    }
    if segment.absence is not None:
        out["absence"] = segment.absence
    if segment.description is not None:
        out["description"] = segment.description
    matching = {
        k: list(v) for k, v in (("triggers", segment.matching.triggers), ("synonyms", segment.matching.synonyms)) if v
    }
    if matching:
        out["matching"] = matching
    governance = encode_governance(segment.governance)
    return {**out, "governance": governance} if governance else out
