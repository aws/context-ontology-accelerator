# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Exact parameter normalization and typed RDF serialization."""

from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from rdflib import Literal as RdfLiteral
from rdflib import URIRef
from rdflib.namespace import XSD

from coa_metric_graph.models import AdmissionError, Condition, Metric, Parameter, Scalar
from coa_metric_graph.shared_options import request_validation

MAX_DECIMAL_CHARACTERS = 1024
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_FORBIDDEN_IRI = re.compile(r'[\x00-\x20<>"{}|^`\\\x7f\ud800-\udfff]')
# SPARQL decodes \u and \U escapes before parsing, so a backslash is written as two \U0000005C escapes, and a tab
# as \t because the parser expands raw tabs.
_STRING_ESCAPES = str.maketrans({"\\": "\\U0000005C\\U0000005C", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"})


def valid_iri(value: object, *, stage: str = "definition") -> str:
    """Admit an absolute IRI that can be serialized without syntax injection."""
    if not isinstance(value, str) or not _SCHEME.match(value) or _FORBIDDEN_IRI.search(value):
        raise AdmissionError(stage, "invalid_iri", "Expected a resolved absolute IRI")
    try:
        split = urlsplit(value)
    except ValueError as error:
        raise AdmissionError(stage, "invalid_iri", "Malformed absolute IRI") from error
    if not split.scheme or not value.split(":", 1)[1] or re.search(r"%(?![0-9A-Fa-f]{2})", value):
        raise AdmissionError(stage, "invalid_iri", "Malformed absolute IRI")
    if split.scheme.lower() in {"http", "https"} and not split.netloc:
        raise AdmissionError(stage, "invalid_iri", "HTTP IRIs require an authority")
    return value


def decimal_value(value: object, *, stage: str = "binding") -> Decimal:
    """Admit finite numeric scalars while excluding bool and numeric strings."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float)):
        raise AdmissionError(stage, "invalid_type", "Expected a finite JSON number")
    if isinstance(value, float) and not math.isfinite(value):
        raise AdmissionError(stage, "invalid_type", "Expected a finite JSON number")
    if isinstance(value, int):
        allowed_digits = MAX_DECIMAL_CHARACTERS - 2 - (value < 0)
        if abs(value) >= 10**allowed_digits:
            raise AdmissionError(stage, "resource_limit", "Decimal rendering exceeds 1024 characters")
        result = Decimal(value)
    else:
        result = value if isinstance(value, Decimal) else decimal_token(str(value), stage=stage)
    if not result.is_finite():
        raise AdmissionError(stage, "invalid_type", "Expected a finite JSON number")
    decimal_text(result, stage=stage)
    return result


def decimal_token(value: str, *, stage: str = "import") -> Decimal:
    """Construct an exact token while containing Decimal exponent failures."""
    try:
        return Decimal(value)
    except (InvalidOperation, ValueError) as error:
        raise AdmissionError(stage, "resource_limit", "Numeric token exceeds decimal construction limits") from error


def decimal_text(value: Decimal, *, stage: str = "binding") -> str:
    """Render an exact xsd:decimal lexical form under a pre-expansion cap."""
    parts = value.as_tuple()
    exponent = parts.exponent
    if not isinstance(exponent, int):
        raise AdmissionError(stage, "invalid_type", "Expected a finite decimal")
    digits = len(parts.digits)
    length = digits + exponent + 2 if exponent >= 0 else max(digits, 1 - exponent) + 1
    if length + parts.sign > MAX_DECIMAL_CHARACTERS:
        raise AdmissionError(stage, "resource_limit", "Decimal rendering exceeds 1024 characters")
    rendered = format(value, "f")
    return rendered if "." in rendered else f"{rendered}.0"


def normalize(parameter: Parameter, value: object, *, stage: str = "binding") -> Scalar:
    """Apply the declared type, enum and inclusive exact decimal bounds."""
    if parameter.type == "number":
        number = decimal_value(value, stage=stage)
        if (parameter.minimum is not None and number < parameter.minimum) or (
            parameter.maximum is not None and number > parameter.maximum
        ):
            raise AdmissionError(stage, "out_of_bounds", f"{parameter.name} is outside its inclusive bounds")
        return number
    value = unicode_string(value, stage=stage)
    if parameter.type == "entity":
        return valid_iri(value, stage=stage)
    if value not in parameter.allowed_values:
        raise AdmissionError(stage, "not_in_enum", f"{parameter.name} is outside its declared enum")
    return value


def unicode_string(value: object, *, stage: str = "binding") -> str:
    """Admit exact strings, including empty strings, with Unicode scalar values."""
    if not isinstance(value, str):
        raise AdmissionError(stage, "invalid_type", "Expected an exact string")
    try:
        value.encode("utf-8")
    except UnicodeError as error:
        raise AdmissionError(stage, "invalid_type", "Strings must contain valid Unicode scalar values") from error
    return value


STATED_OPERATORS = frozenset({"eq", "gt", "gte", "lt", "lte", "between"})


def bind(metric: Metric, supplied: dict[str, object], preset_name: str | None) -> Condition:
    """Combine explicit, preset and default values without silent overwrite."""
    parameters = {parameter.name: parameter for parameter in metric.parameters}
    if set(supplied) - set(parameters):
        raise AdmissionError("binding", "undeclared_field", "A supplied parameter is not declared")
    presets = {preset.name: dict(preset.values) for preset in metric.presets}
    if preset_name is not None and preset_name not in presets:
        raise AdmissionError("binding", "unknown_preset", "The selected preset is not declared")
    preset = presets.get(preset_name or "", {})
    values: list[tuple[str, Scalar]] = []
    stated: list[tuple[str, str, tuple[Scalar, ...]]] = []
    for name, parameter in parameters.items():
        operator, raw = request_validation.stated_operator(supplied[name]) if name in supplied else (None, None)
        if operator is not None:
            if name in preset:
                raise AdmissionError("binding", "binding_conflict", f"{name} conflicts with the selected preset")
            bounds = stated_bounds(parameter, operator, raw)
            values.append((name, bounds[0]))
            stated.append((name, str(operator), bounds))
            continue
        candidates = [normalize(parameter, source[name]) for source in (supplied, preset) if name in source]
        if len(candidates) == 2 and candidates[0] != candidates[1]:
            raise AdmissionError("binding", "binding_conflict", f"{name} conflicts with the selected preset")
        if candidates:
            value = candidates[0]
        elif parameter.has_default and parameter.default is not None:
            value = parameter.default
        else:
            raise AdmissionError("binding", "unbound_parameter", f"{name} has no supplied value or default")
        values.append((name, value))
    return Condition(metric=metric, values=tuple(values), stated=tuple(stated))


def stated_bounds(parameter: Parameter, operator: object, raw: object) -> tuple[Scalar, ...]:
    """A number compared by a stated operator: one value, or for ``between`` a low and a high, each within bounds."""
    if parameter.type != "number" or operator not in STATED_OPERATORS:
        raise AdmissionError("binding", "not_in_enum", f"{parameter.name} is not compared by {operator!r}")
    given = raw if operator == "between" else [raw]
    if not isinstance(given, list) or len(given) != (2 if operator == "between" else 1):
        raise AdmissionError(
            "binding", "invalid_shape", f"{operator} takes {'two values' if operator == 'between' else 'one value'}"
        )
    return tuple(normalize(parameter, value) for value in given)


def rdf_value(parameter: Parameter, value: Scalar) -> str:
    """Serialize a governed binding as an RDF term, never as query syntax."""
    if parameter.type == "entity":
        return URIRef(valid_iri(value)).n3()
    if parameter.type == "number":
        return RdfLiteral(decimal_text(decimal_value(value)), datatype=XSD.decimal, normalize=False).n3()
    return string_literal(str(value))


def string_literal(value: str) -> str:
    """Serialize an xsd:string in the short quoted form so the engine reads back exactly the given value."""
    return f'"{value.translate(_STRING_ESCAPES)}"^^{XSD.string.n3()}'
