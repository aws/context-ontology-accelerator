# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The fragment contract shared by the write side (metric-service) and read side: storage, JSON, validation.

Enums travel UPPER on the Smithy wire and are stored lower-case; this module is the lower-case storage form.
Stored JSON decodes with exact decimals; a bound a Smithy Double cannot carry exactly is refused, not rounded.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from coa_common.definition_refusal import Located, pointer
from coa_common.governed_model.aggregates import TABLE

Refusal = tuple[str, str]
"""A definition-stage refusal: (stable code, message)."""
OUT_OF_BOUNDS = "out_of_bounds"
SCHEMA_VALIDATION = "schema_validation"
PARAMETER_TYPES = ("NUMBER", "ENUM", "TIME_WINDOW", "ENTITY")
ParameterType = Literal["number", "enum", "time_window", "entity"]
Aggregation = str
FilterOperator = Literal["eq", "ne", "gt", "lt", "gte", "lte"]
JoinRelationship = Literal["one_to_one", "many_to_one", "one_to_many"]
STORED_PARAMETER_TYPES: tuple[ParameterType, ...] = ("number", "enum", "time_window", "entity")
BASE_AGGREGATIONS: tuple[Aggregation, ...] = ("count", "sum", "avg", "min", "max")
AGGREGATIONS: tuple[Aggregation, ...] = (
    *BASE_AGGREGATIONS,
    *(name.lower() for name, row in TABLE.items() if row.one_column and name.lower() not in BASE_AGGREGATIONS),
)
# A fragment's count is of distinct members (the member key); every other aggregation is the table row of its name.
TARGET_AGGREGATES: dict[Aggregation, str] = {a: a.upper() for a in AGGREGATIONS} | {"count": "COUNT_DISTINCT"}
FILTER_OPERATORS: tuple[FilterOperator, ...] = ("eq", "ne", "gt", "lt", "gte", "lte")
JOIN_RELATIONSHIPS: tuple[JoinRelationship, ...] = ("one_to_one", "many_to_one", "one_to_many")
# Refused when a definition is written, not when a stored one is read: a previous release could store a TIME_WINDOW
# parameter, and that record must still load to be listed, exported as a named loss and refused at evaluation.
_WRITE_ONLY_RULES = frozenset({"fragment.parameter.time-window"})


@dataclass
class MetricParameter:
    """A typed, bounded parameter a caller fills at request time."""

    name: str
    type: ParameterType  # TIME_WINDOW is recognized but refused: use timeRange on a declared time dimension.
    default: Any = None
    minimum: float | None = None
    maximum: float | None = None
    allowed_values: list[str] = field(default_factory=list)
    entity_class: str = ""  # for ENTITY params: the A-Box class whose values fill it
    omit_when_negated: bool = False  # a bare denial drops this cutoff (affinity thresholds)


@dataclass
class JoinOn:
    """One equality in a join condition: ``left`` column = ``right`` column."""

    left: str
    right: str


@dataclass
class Join:
    """An aliased join; ``relationship`` defaults to ``one_to_many``, so an undeclared join is unsafe for SUM/AVG."""

    table: str
    alias: str
    on: list[JoinOn] = field(default_factory=list)
    relationship: JoinRelationship = "one_to_many"


@dataclass
class Filter:
    """A typed predicate: ``column`` ``op`` a bound param or a literal (no raw SQL)."""

    column: str
    op: FilterOperator
    param: str | None = None
    value: Any = None


@dataclass
class MetricMeasure:
    """A typed aggregation over the member body."""

    name: str
    agg: Aggregation
    joins: list[Join] = field(default_factory=list)
    column: str = ""
    parameters: list[MetricParameter] = field(default_factory=list)
    filters: list[Filter] = field(default_factory=list)  # scope the aggregate (agg(CASE WHEN ... THEN x END))


@dataclass
class FragmentSpec:
    """A fragment metric's member body plus inputs (absent on expression metrics), stored as one JSON literal."""

    member_key: str
    joins: list[Join] = field(default_factory=list)
    filters: list[Filter] = field(default_factory=list)
    parameters: list[MetricParameter] = field(default_factory=list)
    presets: dict[str, dict[str, Any]] = field(default_factory=dict)  # phrase -> {param: value}
    dimensions: dict[str, str] = field(default_factory=dict)  # name -> column
    dimension_joins: dict[str, Join] = field(default_factory=dict)  # dim name -> join reaching it
    subject: list[str] = field(default_factory=list)  # member subject nouns ("subscribers")
    numeric: list[str] = field(default_factory=list)  # dimension names that accept ranges
    measures: list[MetricMeasure] = field(default_factory=list)

    def to_json(self) -> str:
        """Serialize to a compact JSON string for a single RDF literal."""
        return json.dumps(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        """The storage dict (snake_case, lower-case enums); an absent default is omitted so null never means absence."""
        d = asdict(self)
        for params in [d["parameters"], *(m["parameters"] for m in d["measures"])]:
            for p in params:
                if p["default"] is None:
                    del p["default"]
        return d

    @classmethod
    def from_json(cls, raw: str) -> FragmentSpec:
        """Rebuild from the JSON literal, reconstructing nested dataclasses."""
        return cls.from_dict(json.loads(raw, parse_float=Decimal))

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> FragmentSpec:
        """Rebuild from the storage dict. Raises ValueError on a malformed record."""
        try:
            d = _identifiers_trimmed(_exact_storage_numbers(d))
            spec = cls(
                member_key=d.get("member_key", ""),
                joins=[_join(j) for j in d.get("joins", [])],
                filters=[_filter(f) for f in d.get("filters", [])],
                parameters=[_parameter(p) for p in d.get("parameters", [])],
                presets=d.get("presets", {}),
                dimensions=d.get("dimensions", {}),
                dimension_joins={name: _join(j) for name, j in d.get("dimension_joins", {}).items()},
                subject=d.get("subject", []),
                numeric=d.get("numeric", []),
                measures=[
                    MetricMeasure(
                        name=m["name"],
                        agg=storage_enum(m["agg"], AGGREGATIONS, "aggregation"),
                        joins=[_join(j) for j in m.get("joins", [])],
                        column=m.get("column", ""),
                        parameters=[_parameter(p) for p in m.get("parameters", [])],
                        filters=[_filter(f) for f in m.get("filters", [])],
                    )
                    for m in d.get("measures", [])
                ],
            )
            errors = _readback_errors(_validation_body(spec))
            if errors:
                raise ValueError("malformed fragment: " + "; ".join(errors))
            return spec
        except (KeyError, TypeError, AttributeError) as exc:
            # One error type for every malformed shape, so callers catch only ValueError.
            raise ValueError(f"malformed fragment: {type(exc).__name__}: {exc}") from exc


def _trimmed_keys(item: Any, *keys: str) -> Any:
    """``item`` with one trailing newline dropped from each present string ``keys`` value."""
    if not isinstance(item, dict):
        return item
    return {k: v.removesuffix("\n") if k in keys and isinstance(v, str) else v for k, v in item.items()}


def _join_trimmed(j: Any) -> Any:
    j = _trimmed_keys(j, "table", "alias")
    if isinstance(j, dict) and isinstance(j.get("on"), list):
        j = {**j, "on": [_trimmed_keys(o, "left", "right") for o in j["on"]]}
    return j


def _trim_joins_and_filters(item: dict[str, Any]) -> None:
    if isinstance(item.get("joins"), list):
        item["joins"] = [_join_trimmed(j) for j in item["joins"]]
    if isinstance(item.get("filters"), list):
        item["filters"] = [_trimmed_keys(f, "column", "param") for f in item["filters"]]


def _identifiers_trimmed(d: dict[str, Any]) -> dict[str, Any]:
    """Trim one newline from stored SQL identifiers accepted by the earlier end-of-line check."""
    out = _trimmed_keys(d, "member_key")
    _trim_joins_and_filters(out)
    if isinstance(out.get("measures"), list):
        out["measures"] = [_trimmed_keys(m, "name", "column") for m in out["measures"]]
        for measure in out["measures"]:
            if isinstance(measure, dict):
                _trim_joins_and_filters(measure)
    if isinstance(out.get("dimensions"), dict):
        out["dimensions"] = {k: v.removesuffix("\n") if isinstance(v, str) else v for k, v in out["dimensions"].items()}
    if isinstance(out.get("dimension_joins"), dict):
        out["dimension_joins"] = {k: _join_trimmed(v) for k, v in out["dimension_joins"].items()}
    return out


def _readback_errors(body: dict[str, Any]) -> list[str]:
    """The structural problems of a stored fragment, less the write-only rules an earlier release could store."""
    return [r.message for r in located_refusals(body) if r.rule not in _WRITE_ONLY_RULES]


def _validation_parameters(parameters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = {"default": "defaultValue", "allowed_values": "allowedValues", "entity_class": "entityClass"}
    return [{keys.get(k, k): v for k, v in p.items()} for p in parameters]


def _validation_body(spec: FragmentSpec) -> dict[str, Any]:
    """The stored spec in the shape of the structural rules; authored map keys and exact values stay intact."""
    body = spec.to_dict()
    body["memberKey"] = body.pop("member_key")
    body["dimensionJoins"] = body.pop("dimension_joins")
    body["parameters"] = _validation_parameters(body["parameters"])
    for measure in body["measures"]:
        measure["parameters"] = _validation_parameters(measure["parameters"])
    return body


def _listed(value: Any) -> list[Any]:
    """``value`` if it is a list, else an empty list (shape errors are reported elsewhere)."""
    return value if isinstance(value, list) else []


def carried_number(value: Any, where: str) -> Any:
    """A number as the float a Smithy Double carries; refuse one a Double would round.

    Exactly decoded numbers arrive as ``Decimal``. Non-finite values are refused too.
    """
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{where} must be finite.")
    if not isinstance(value, Decimal):
        return value
    if not value.is_finite():
        raise ValueError(f"{where} must be finite.")
    carried = float(value)
    if Decimal(repr(carried)) != value:
        raise ValueError(f"{where} {value} cannot be carried exactly by a Double; refused rather than rounded.")
    return carried


def exact_value(value: Any) -> Any:
    """An exactly decoded fractional number as its exact decimal string; anything else unchanged."""
    return format(value, "f") if isinstance(value, Decimal) and value.is_finite() else value


def _exact_parameter(p: Any) -> Any:
    if not isinstance(p, dict):
        return p
    p = dict(p)
    if "default" in p:
        p["default"] = exact_value(p["default"])
    if isinstance(p.get("allowed_values"), list):
        p["allowed_values"] = [exact_value(v) for v in p["allowed_values"]]
    for bound in ("minimum", "maximum"):
        if bound in p:
            p[bound] = carried_number(p[bound], f"parameter {p.get('name')!r} {bound}")
    return p


def _exact_filters(filters: Any) -> Any:
    if not isinstance(filters, list):
        return filters
    return [
        {**f, "value": carried_number(f["value"], f"filter value on {f.get('column')!r}")}
        if isinstance(f, dict) and "value" in f
        else f
        for f in filters
    ]


def _exact_measure(m: Any) -> Any:
    if not isinstance(m, dict):
        return m
    m = dict(m)
    if isinstance(m.get("parameters"), list):
        m["parameters"] = [_exact_parameter(p) for p in m["parameters"]]
    if "filters" in m:
        m["filters"] = _exact_filters(m["filters"])
    return m


def _exact_storage_numbers(d: Any) -> Any:
    """Apply the exact-number rules to a storage dict; bad shapes pass through for the constructors to report."""
    if not isinstance(d, dict):
        return d
    d = dict(d)
    if isinstance(d.get("parameters"), list):
        d["parameters"] = [_exact_parameter(p) for p in d["parameters"]]
    if isinstance(d.get("presets"), dict):
        d["presets"] = {
            name: {k: exact_value(v) for k, v in b.items()} if isinstance(b, dict) else b
            for name, b in d["presets"].items()
        }
    if "filters" in d:
        d["filters"] = _exact_filters(d["filters"])
    if isinstance(d.get("measures"), list):
        d["measures"] = [_exact_measure(m) for m in d["measures"]]
    return d


def without_null_defaults(fragment: dict[str, Any]) -> dict[str, Any]:
    """The storage-form ``fragment`` with each parameter's null ``default`` dropped, the fragment's and each measure's.

    Older OSI exports wrote ``default: null`` for "no default"; the API's ``defaultValue: null`` is still refused.
    """

    def kept(parameters: Any) -> Any:
        if not isinstance(parameters, list):
            return parameters
        return [
            {k: v for k, v in p.items() if not (k == "default" and v is None)} if isinstance(p, dict) else p
            for p in parameters
        ]

    out = {**fragment, "parameters": kept(fragment["parameters"])} if "parameters" in fragment else dict(fragment)
    if isinstance(fragment.get("measures"), list):
        out["measures"] = [
            {**m, "parameters": kept(m["parameters"])} if isinstance(m, dict) and "parameters" in m else m
            for m in fragment["measures"]
        ]
    return out


def wire_number_errors(fragment: Any) -> list[str]:
    """Bounds in an exactly decoded wire fragment (camelCase) that a Double cannot carry."""
    return [r.message for r in located_exact_numbers(fragment) if r.rule == "fragment.parameter.exact-number"]


def storage_enum[T: str](value: Any, choices: tuple[T, ...], field_name: str) -> T:
    """Return the typed lower-case value for a fragment field, or reject an unknown value."""
    for choice in choices:
        if value == choice:
            return choice
    raise ValueError(f"malformed fragment: unknown {field_name} {value!r}.")


def _parameter(p: dict[str, Any]) -> MetricParameter:
    ptype = storage_enum(p["type"], STORED_PARAMETER_TYPES, f"type of parameter {p.get('name')!r}:")
    return MetricParameter(**{**p, "type": ptype})


def _filter(f: dict[str, Any]) -> Filter:
    return Filter(**{**f, "op": storage_enum(f["op"], FILTER_OPERATORS, "filter operator")})


def _join(j: dict[str, Any]) -> Join:
    return Join(
        table=j["table"],
        alias=j["alias"],
        on=[JoinOn(**o) for o in j.get("on", [])],
        relationship=storage_enum(j.get("relationship", "one_to_many"), JOIN_RELATIONSHIPS, "join relationship"),
    )


def body_shape_error(has_expression: bool, has_fragment: bool) -> str | None:
    """The error for a metric body that isn't exactly one of expression or fragment, else None."""
    if has_expression and has_fragment:
        return "A metric cannot have both an expression and a fragment."
    if not has_expression and not has_fragment:
        return "A metric must have either an expression or a fragment."
    return None


# ── Structural validation (lookup-free; the single source of fragment rules) ──

_PLAIN_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DOTTED_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")


PLAIN_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
"""A number as the compilers read one: ASCII digits, an optional point and exponent, nothing around it."""


def unread_numbers(spec: FragmentSpec) -> list[tuple[str, str, str]]:
    """``(parameter, place, value)`` for each NUMBER value read as a number here that the compilers can't read.

    Such text ('1_000', ' 5', a fullwidth '５') is stored as written and sets nothing.
    """
    parameters = [*spec.parameters, *(p for m in spec.measures for p in m.parameters)]
    numbers = {p.name for p in parameters if str(p.type).lower() == "number"}
    places = [
        (p.name, place, value)
        for p in parameters
        if p.name in numbers
        for place, value in (("default", p.default), ("minimum", p.minimum), ("maximum", p.maximum))
    ]
    places += [
        (name, f"preset {phrase!r}", value)
        for phrase, bindings in spec.presets.items()
        if isinstance(bindings, dict)
        for name, value in bindings.items()
        if name in numbers
    ]
    return [
        (name, place, value)
        for name, place, value in places
        if isinstance(value, str) and _as_number(value) is not None and not PLAIN_NUMBER.fullmatch(value)
    ]


def ignored_bounds(spec: FragmentSpec) -> list[tuple[str, str, Any]]:
    """``(parameter, bound, value)`` for each NUMBER parameter bound that is not a number (stored, never read)."""
    parameters = [*spec.parameters, *(p for m in spec.measures for p in m.parameters)]
    return [
        (p.name, bound, value)
        for p in parameters
        if str(p.type).lower() == "number"
        for bound, value in (("minimum", p.minimum), ("maximum", p.maximum))
        if value is not None and _as_number(value) is None
    ]


def _as_number(value: Any) -> Decimal | None:
    """Coerce a string/number to an exact finite Decimal, or None if it isn't one."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return num if num.is_finite() else None


def _enum(value: Any) -> str:
    """Upper-case enum value from a string or an Enum member (whose ``str()`` is ``"ParamType.NUMBER"``)."""
    return str(getattr(value, "value", value) or "").upper()


def _plain_errors(val: Any, where: str, at: str) -> list[Located]:
    """A bare SQL identifier (table, alias, output name), else one error."""
    if not val or not _PLAIN_IDENT.fullmatch(str(val)):
        return [_identifier(at, f"{where} {val!r} is not a valid SQL identifier.")]
    return []


def _dotted_errors(val: Any, where: str, at: str) -> list[Located]:
    """A column reference (``col`` or ``alias.col``), else one error."""
    if not val or not _DOTTED_IDENT.fullmatch(str(val)):
        return [_identifier(at, f"{where} {val!r} is not a valid column reference.")]
    return []


def _identifier(at: str, message: str) -> Located:
    return Located(SCHEMA_VALIDATION, at, "fragment.identifier", message)


def _join_errors(joins: list[dict[str, Any]], where: str, at: str) -> list[Located]:
    """Each join of a ``joins`` list (at its index) names a safe table and alias and a safe ``on`` condition."""
    return [e for i, j in enumerate(joins) for e in _one_join_errors(j, where, pointer(at, i))]


def _one_join_errors(j: dict[str, Any], where: str, here: str) -> list[Located]:
    errs: list[Located] = []
    errs += _plain_errors(j.get("table"), f"{where} join table", pointer(here, "table"))
    errs += _plain_errors(j.get("alias"), f"{where} join alias", pointer(here, "alias"))
    if not j.get("on"):
        message = f"{where} join on {j.get('table')!r} declares no 'on' condition."
        errs.append(Located(SCHEMA_VALIDATION, pointer(here, "on"), "fragment.join.on", message))
    for k, o in enumerate(j.get("on") or []):
        errs += _dotted_errors(o.get("left"), f"{where} join 'on' left", pointer(here, "on", k, "left"))
        errs += _dotted_errors(o.get("right"), f"{where} join 'on' right", pointer(here, "on", k, "right"))
    return errs


def _filter_column_errors(filters: list[dict[str, Any]], where: str, at: str) -> list[Located]:
    """Each filter's column is a safe column reference."""
    return [
        e
        for i, f in enumerate(filters)
        for e in _dotted_errors(f.get("column"), f"{where} filter column", pointer(at, i, "column"))
    ]


def _measure_identifier_errors(m: dict[str, Any], at: str) -> list[Located]:
    """A measure's name, column, joins and filter columns."""
    mname = m.get("name")
    errs = _plain_errors(mname, "measure name", pointer(at, "name"))  # rendered as the output alias `AS <name>`
    if m.get("column"):
        errs += _dotted_errors(m.get("column"), f"measure {mname!r} column", pointer(at, "column"))
    errs += _join_errors(m.get("joins") or [], f"measure {mname!r}", pointer(at, "joins"))
    errs += _filter_column_errors(m.get("filters") or [], f"measure {mname!r}", pointer(at, "filters"))
    return errs


def _identifier_errors(fragment: dict[str, Any], at: str) -> list[Located]:
    """Every identifier that goes into SQL unquoted must be present and SQL-safe."""
    errs = _dotted_errors(fragment.get("memberKey"), "memberKey", pointer(at, "memberKey"))
    for name, col in (fragment.get("dimensions") or {}).items():
        errs += _dotted_errors(col, f"dimension {name!r} column", pointer(at, "dimensions", name))
    for name, j in (fragment.get("dimensionJoins") or {}).items():
        errs += _one_join_errors(j, f"dimension {name!r}", pointer(at, "dimensionJoins", name))
    errs += _join_errors(fragment.get("joins") or [], "fragment", pointer(at, "joins"))
    errs += _filter_column_errors(fragment.get("filters") or [], "fragment", pointer(at, "filters"))
    for i, m in enumerate(fragment.get("measures") or []):
        errs += _measure_identifier_errors(m, pointer(at, "measures", i))
    return errs


def _value_errors(name: str, p: dict[str, Any], value: Any, what: str) -> list[Refusal]:
    """A declared value (a default or a preset value) checked against its parameter."""
    ptype = _enum(p.get("type"))
    if ptype == "NUMBER":
        lo, hi, num = _as_number(p.get("minimum")), _as_number(p.get("maximum")), _as_number(value)
        if num is None:
            return [(SCHEMA_VALIDATION, f"parameter {name!r} {what} {value!r} is not a number.")]
        if (lo is not None and num < lo) or (hi is not None and num > hi):
            return [(OUT_OF_BOUNDS, f"parameter {name!r} {what} {num} is outside [{lo}, {hi}].")]
    elif ptype in ("ENUM", "ENTITY") and not isinstance(value, str):
        return [(SCHEMA_VALIDATION, f"parameter {name!r} {what} {value!r} is not a string.")]
    elif ptype == "ENUM" and p.get("allowedValues") and value not in p["allowedValues"]:
        return [(SCHEMA_VALIDATION, f"parameter {name!r} {what} {value!r} is not an allowed value.")]
    return []


def _by_name(items: list[Any]) -> dict[str, tuple[int, dict[str, Any]]]:
    """Name to (index, declaration); a later declaration of a name wins, as a dict built in order would."""
    return {p.get("name", ""): (i, p) for i, p in enumerate(items) if isinstance(p, dict)}


def _parameter_errors(params: dict[str, tuple[int, dict[str, Any]]], where: str, at: str) -> list[Located]:
    """Numeric bounds/defaults sane, enums declare their allowed values."""
    errs: list[Located] = []
    for name, (i, p) in params.items():
        here = pointer(at, i)
        ptype = _enum(p.get("type"))
        if ptype not in PARAMETER_TYPES or ptype == "TIME_WINDOW":
            errs.append(_parameter_type(name, p, where, here))
            continue
        lo, hi = _as_number(p.get("minimum")), _as_number(p.get("maximum"))
        if ptype == "NUMBER" and lo is not None and hi is not None and lo > hi:
            message = f"{where}parameter {name!r} has minimum {lo} greater than maximum {hi}."
            errs.append(
                Located(SCHEMA_VALIDATION, pointer(here, "minimum"), "fragment.parameter.bounds-ordered", message)
            )
        if ptype == "ENUM" and not p.get("allowedValues"):
            message = f"{where}enum parameter {name!r} declares no allowedValues."
            errs.append(
                Located(SCHEMA_VALIDATION, pointer(here, "allowedValues"), "fragment.parameter.enum-values", message)
            )
        if p.get("defaultValue") is not None:
            at_default = pointer(here, "defaultValue")
            errs += [
                Located(code, at_default, "fragment.parameter.default", where + e)
                for code, e in _value_errors(name, p, p["defaultValue"], "default")
            ]
    return errs


def _parameter_type(name: str, p: dict[str, Any], where: str, here: str) -> Located:
    if _enum(p.get("type")) == "TIME_WINDOW":
        message = f"{where}parameter {name!r} is a TIME_WINDOW; use timeRange on a declared time dimension."
        return Located(SCHEMA_VALIDATION, pointer(here, "type"), "fragment.parameter.time-window", message)
    message = f"{where}parameter {name!r} has unknown type {p.get('type')!r}."
    return Located(SCHEMA_VALIDATION, pointer(here, "type"), "fragment.parameter.type", message)


def _preset_errors(presets: Any, params: dict[str, Any], measure_params: dict[str, Any], at: str) -> list[Located]:
    """Preset keys are declared parameters, and their values are valid for them."""
    errs: list[Located] = []
    for phrase, bindings in (presets or {}).items():
        here = pointer(at, phrase)
        if not isinstance(bindings, dict):
            message = f"Preset {phrase!r} bindings must be an object of parameter values."
            errs.append(Located(SCHEMA_VALIDATION, here, "fragment.preset.bindings", message))
            continue
        for key, value in bindings.items():
            errs += _preset_value_errors(
                phrase, key, value, params.get(key) or measure_params.get(key), pointer(here, key)
            )
    return errs


def _preset_value_errors(phrase: Any, key: Any, value: Any, declared: Any, at: str) -> list[Located]:
    if declared is None:
        message = f"Preset {phrase!r} binds undeclared parameter {key!r}."
        return [Located(SCHEMA_VALIDATION, at, "fragment.preset.param-declared", message)]
    if value is None:
        message = f"Preset {phrase!r} value for {key!r} is null; omit it instead (schema_validation)."
        return [Located(SCHEMA_VALIDATION, at, "fragment.preset.null-value", message)]
    return [
        Located(code, at, "fragment.preset.value", f"Preset {phrase!r} " + e)
        for code, e in _value_errors(key, declared, value, "value")
    ]


def _filter_errors(filters: list[dict[str, Any]], params: dict[str, Any], where: str, at: str) -> list[Located]:
    """Each filter sets exactly one of param/value, and a named param is declared."""
    errs: list[Located] = []
    for i, f in enumerate(filters):
        col = f.get("column", "?")
        has_param, has_value = f.get("param") is not None, f.get("value") is not None
        if has_param == has_value:
            message = f"{where}filter on {col!r} must set exactly one of 'param' or 'value'."
            errs.append(Located(SCHEMA_VALIDATION, pointer(at, i), "fragment.filter.param-or-value", message))
        elif has_param and f["param"] not in params:
            message = f"{where}filter on {col!r} references undeclared parameter {f['param']!r}."
            errs.append(Located(SCHEMA_VALIDATION, pointer(at, i, "param"), "fragment.filter.param-declared", message))
    return errs


def _duplicates(names: list[Any], what: str, at: str, rule: str) -> list[Located]:
    seen: dict[Any, int] = {}
    second: dict[Any, int] = {}
    for i, n in enumerate(names):
        if n in seen:
            second.setdefault(n, i)
        else:
            seen[n] = i
    return [
        Located(
            SCHEMA_VALIDATION,
            pointer(at, second[n], "name" if what != "join alias" else "alias"),
            rule,
            f"Duplicate {what} {n!r}.",
        )
        for n in sorted(second, key=str)
    ]


def _parameter_paths(fragment: Any, at: str) -> list[tuple[str, dict[str, Any]]]:
    """Each parameter declaration in a fragment dict with its pointer: the fragment's, then each measure's."""
    if not isinstance(fragment, dict):
        return []
    found = [(pointer(at, "parameters", i), p) for i, p in enumerate(_listed(fragment.get("parameters")))]
    for j, m in enumerate(_listed(fragment.get("measures"))):
        if isinstance(m, dict):
            found += [
                (pointer(at, "measures", j, "parameters", i), p) for i, p in enumerate(_listed(m.get("parameters")))
            ]
    return [(here, p) for here, p in found if isinstance(p, dict)]


def _null_defaults(fragment: Any, at: str, key: str = "defaultValue") -> list[Located]:
    return [
        Located(
            SCHEMA_VALIDATION,
            pointer(here, key),
            "fragment.parameter.null-default",
            f"Parameter {p.get('name')!r} default is null; omit it instead (schema_validation).",
        )
        for here, p in _parameter_paths(fragment, at)
        if key in p and p[key] is None
    ]


def located_exact_numbers(fragment: Any, at: str = "/fragment") -> list[Located]:
    """Unrepresentable bounds and null defaults of a wire fragment, with their locations."""
    errs: list[Located] = []
    for here, p in _parameter_paths(fragment, at):
        for bound in ("minimum", "maximum"):
            try:
                carried_number(p.get(bound), f"Parameter {p.get('name')!r} {bound}")
            except ValueError as exc:
                errs.append(
                    Located(SCHEMA_VALIDATION, pointer(here, bound), "fragment.parameter.exact-number", str(exc))
                )
    return errs + _null_defaults(fragment, at)


def structural_errors(fragment: dict[str, Any]) -> list[str]:
    """All structural problems with a fragment body (empty list = valid).

    Lookup-free (no data-source/ontology checks). Fragment AND measure level: filters set
    exactly one of param/value and reference a declared param; numeric bounds/defaults and
    enum allowed values are sane; additive measures name a column; preset keys are declared
    params (fragment or measure); names are unique; every SQL identifier is present and
    SQL-safe. Expects the camelCase fragment dict; enum fields may be strings or Enum
    members. The write path 400s on any; the validator wraps them.
    """
    return [r.message for r in located_refusals(fragment)]


def structural_refusals(fragment: dict[str, Any]) -> list[Refusal]:
    """The same problems as :func:`structural_errors`, each as ``(code, message)``.

    ``code`` is ``out_of_bounds`` for a default or preset value outside its bounds, else ``schema_validation``.
    """
    return [(r.code, r.message) for r in located_refusals(fragment)]


def located_refusals(fragment: dict[str, Any], at: str = "/fragment") -> list[Located]:
    """The same problems, in order, each with its JSON pointer (under ``at``, the fragment's place) and rule id."""
    parameters = fragment.get("parameters") or []
    params = _by_name(parameters)
    errs = _null_defaults(fragment, at)
    errs += _duplicates(
        [p.get("name") for p in parameters], "parameter", pointer(at, "parameters"), "fragment.parameter.unique"
    )
    errs += _filter_errors(fragment.get("filters") or [], params, "Fragment ", pointer(at, "filters"))
    errs += _parameter_errors(params, "Fragment ", pointer(at, "parameters"))
    measure_params: dict[str, dict[str, Any]] = {}
    measures = fragment.get("measures") or []
    errs += _duplicates(
        [m.get("name") for m in measures], "measure", pointer(at, "measures"), "fragment.measure.unique"
    )
    for j, m in enumerate(measures):
        mparams = _by_name(m.get("parameters") or [])
        measure_params.update({name: p for name, (_, p) in mparams.items()})
        errs += _measure_refusals(m, mparams, pointer(at, "measures", j))
    aliases = [j.get("alias") for j in fragment.get("joins") or []]
    errs += _duplicates(aliases, "join alias", pointer(at, "joins"), "fragment.join.unique-alias")
    plain = {name: p for name, (_, p) in params.items()}
    errs += _preset_errors(fragment.get("presets"), plain, measure_params, pointer(at, "presets"))
    return errs + _identifier_errors(fragment, at)


def _measure_refusals(m: dict[str, Any], mparams: dict[str, tuple[int, dict[str, Any]]], at: str) -> list[Located]:
    mname = m.get("name", "?")
    errs: list[Located] = []
    agg = _enum(m.get("agg"))
    target = TARGET_AGGREGATES.get(agg.lower())
    if target is not None and not TABLE[target].served_everywhere:
        errs.append(
            Located(SCHEMA_VALIDATION, pointer(at, "agg"), "fragment.measure.served", f"{agg} is not served yet")
        )
    if target is not None and agg != "COUNT" and not m.get("column"):
        message = f"Measure {mname!r} ({agg}) needs a column."
        errs.append(Located(SCHEMA_VALIDATION, pointer(at, "column"), "fragment.measure.column", message))
    errs += _filter_errors(m.get("filters") or [], mparams, f"Measure {mname!r} ", pointer(at, "filters"))
    errs += _parameter_errors(mparams, f"Measure {mname!r} ", pointer(at, "parameters"))
    return errs
