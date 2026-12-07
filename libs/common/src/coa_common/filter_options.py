# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One reading of an EvaluateMetrics filter on every layer.

A filter is ``{dimension, operator, values}``: ``equals`` with several values means ``IN``, ``notEquals``
``NOT IN``, and ``gt``/``gte``/``lt``/``lte`` take exactly one value. The legacy ``{field, op, value}`` form
is read as one value until every served client sends the new form.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Protocol

OPERATORS = ("equals", "notEquals", "gt", "gte", "lt", "lte")
SINGLE_VALUE = frozenset({"gt", "gte", "lt", "lte"})
MAX_VALUES = 50
_NEW = frozenset({"dimension", "operator", "values"})
_LEGACY = frozenset({"field", "op", "value"})
LegacyOps = Literal["smithy", "seam"]
_LEGACY_OPS = {
    "eq": "equals",
    "ne": "notEquals",
    "gt": "gt",
    "gte": "gte",
    "lt": "lt",
    "lte": "lte",
}  # EvaluateFilterOp


class FilterField(Protocol):
    """What a filter needs to know about a governed field."""

    @property
    def name(self) -> str:
        """The field's name."""

    @property
    def datatype(self) -> str:
        """The field's governed datatype."""

    @property
    def filterable(self) -> bool:
        """Whether a filter may name it."""

    @property
    def allowed_values(self) -> tuple[object, ...]:
        """The values a filter on it may take; () is any."""


_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "iri": (str,),
    "date": (str,),
    "dateTime": (str,),
    "dateTimeStamp": (str,),
    "integer": (int,),
    "decimal": (int, float, Decimal),
    "double": (int, float, Decimal),
    "boolean": (bool,),
}
_SEAM_OPS = {name.upper(): op for name, op in _LEGACY_OPS.items()}  # only for a seam that passes legacy_ops="seam"


_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?P<offset>Z|[+-][0-9]{2}:[0-9]{2})?"
)
_FLOAT64_MAX = Decimal("1.7976931348623157E+308")


def value_fits(datatype: str, value: object) -> bool:
    """Whether ``value`` has ``datatype``'s JSON type, no coercion: "5" is not 5, true is not 1, 2.0 no integer.

    Dates are ISO 8601 extended form; a dateTimeStamp needs an offset, a dateTime has none. Upper-case ``T``/``Z``
    only and no leap second (``23:59:60``), though RFC 3339 allows both.
    """
    if isinstance(value, bool):
        return datatype == "boolean"
    expected = _JSON_TYPES.get(datatype)
    if expected is None or not isinstance(value, expected):
        return expected is None
    return _parses(datatype, value) if isinstance(value, str) else True


def _parses(datatype: str, text: str) -> bool:
    try:
        if datatype == "date":
            return bool(_ISO_DATE.fullmatch(text)) and date.fromisoformat(text) is not None
        if datatype in ("dateTime", "dateTimeStamp"):
            form = _RFC3339.fullmatch(text)
            offset = form is not None and form.group("offset") is not None
            return form is not None and offset == (datatype == "dateTimeStamp") and _moment(text) is not None
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class Filter:
    """A filter in the one reading: its dimension, operator and values."""

    dimension: str
    operator: str
    values: tuple[object, ...]


@dataclass(frozen=True)
class Refusal:
    """The first refusal in the check order: its public code and which rule the filters broke."""

    code: str
    detail: str


class FilterError(ValueError):
    """A filter outside the reading; ``code`` is its public refusal code."""

    def __init__(self, code: str, detail: str) -> None:
        """``detail`` says which rule the filter broke."""
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def validate(filters: object, fields: Mapping[str, FilterField], *, legacy_ops: LegacyOps = "smithy") -> Refusal | None:
    """None when every filter reads against the namespace's governed ``fields``, else the first ``Refusal``.

    Legacy ops are EvaluateFilterOp's ``eq``..``lte``; a seam passing ``legacy_ops="seam"`` also gets ``EQ``..``LTE``.
    """
    if filters is None:
        return None
    if not isinstance(filters, list):
        return Refusal("invalid_shape", "filters is a list")
    try:
        read_filters(filters, fields, legacy_ops=legacy_ops)
    except FilterError as error:
        return Refusal(error.code, error.detail)
    return None


def read_filter(
    entry: object, fields: Mapping[str, FilterField] | None = None, *, legacy_ops: LegacyOps = "smithy"
) -> Filter:
    """The filter ``entry`` reads as, in either wire form, or ``FilterError``; see ``read_filters``."""
    return read_filters([entry], fields, legacy_ops=legacy_ops)[0]


def read_filters(
    entries: Sequence[object], fields: Mapping[str, FilterField] | None = None, *, legacy_ops: LegacyOps = "smithy"
) -> tuple[Filter, ...]:
    """Every filter, or ``FilterError``: shape, field, operator, value type, allowed values, each across all filters.

    A step's refusal for any filter wins over every later step, so the first refusal is order-independent.
    """
    shaped = [_shape_entry(entry) for entry in entries]
    found = [_field(dimension, fields) for _, dimension, _, _ in shaped]
    operators = [_operator(raw, legacy, legacy_ops) for legacy, _, raw, _ in shaped]
    for operator, (_, _, _, values) in zip(operators, shaped, strict=True):
        _one_value(operator, values)
    for _, _, _, values in shaped:
        _capped(values)
    for (_, _, _, values), field, operator in zip(shaped, found, operators, strict=True):
        _operator_fits(operator, field)
        for value in values:
            _type(value, field)
    for (_, _, _, values), field in zip(shaped, found, strict=True):
        for value in values:
            _allowed(value, field)
    return tuple(Filter(d, op, values) for (_, d, _, values), op in zip(shaped, operators, strict=True))


def _operator_fits(operator: str, field: FilterField | None) -> None:
    """A boolean is compared only by equals and notEquals."""
    if field is not None and field.datatype == "boolean" and operator in SINGLE_VALUE:
        raise FilterError("invalid_type", f"{field.name} is a boolean: equals or notEquals only")


def _shape_entry(entry: object) -> tuple[bool, str, object, tuple[object, ...]]:
    """(legacy form?, dimension, raw operator, values)."""
    if not isinstance(entry, dict):
        raise FilterError("invalid_shape", "a filter is an object")
    keys = set(entry)
    if keys & _NEW and keys & _LEGACY:
        raise FilterError(
            "invalid_shape", "a filter uses {dimension, operator, values} or {field, op, value}, not both"
        )
    legacy = bool(keys & _LEGACY)
    _members(keys, _LEGACY if legacy else _NEW)
    return (legacy, *_shape_of(entry, legacy))


def _one_value(operator: str, values: tuple[object, ...]) -> None:
    if operator in SINGLE_VALUE and len(values) != 1:
        raise FilterError("invalid_shape", f"{operator} takes exactly one value")


def _capped(values: tuple[object, ...]) -> None:
    if len(values) > MAX_VALUES:
        raise FilterError("unsupported_composition", f"a filter takes at most {MAX_VALUES} values")


def _members(keys: set[str], expected: frozenset[str]) -> None:
    if keys - expected:
        raise FilterError("undeclared_field", f"a filter has no member {sorted(keys - expected)[0]!r}")
    if expected - keys:
        raise FilterError("invalid_shape", f"a filter needs {sorted(expected - keys)}")


def _shape_of(entry: dict[str, object], legacy: bool) -> tuple[str, object, tuple[object, ...]]:
    if legacy:
        values: tuple[object, ...] = (_shaped(entry["value"]),)
    else:
        raw = entry["values"]
        if not isinstance(raw, list) or not raw:
            raise FilterError("invalid_shape", "values is a non-empty list")
        values = tuple(_shaped(v) for v in raw)
    dimension = entry["field" if legacy else "dimension"]
    if not isinstance(dimension, str) or not dimension:
        raise FilterError("invalid_shape", "dimension is a dataset.field name")
    operator = entry["op" if legacy else "operator"]
    if isinstance(operator, (list, dict)):
        raise FilterError("invalid_shape", "operator is a single name")
    return dimension, operator, values


def _field(dimension: str, fields: Mapping[str, FilterField] | None) -> FilterField | None:
    """An unknown or non-filterable dimension is undeclared_filter, whatever its values."""
    if fields is None:
        return None
    field = fields.get(dimension)
    if field is None or not field.filterable:
        raise FilterError("undeclared_filter", f"{dimension} is not a declared filterable field")
    return field


def _operator(raw: object, legacy: bool, legacy_ops: LegacyOps) -> str:
    names = {op: op for op in OPERATORS}
    if legacy:
        names = _LEGACY_OPS if legacy_ops == "smithy" else {**_LEGACY_OPS, **_SEAM_OPS}
    if not isinstance(raw, str):
        raise FilterError("invalid_type", "operator is a string")
    if raw not in names:
        raise FilterError("not_in_enum", f"operator is one of {list(names)}")
    return names[raw]


def _shaped(value: object) -> object:
    if not isinstance(value, (str, int, float, Decimal)):  # bool is an int: its fit is the datatype check's
        raise FilterError("invalid_shape", "a filter value is a single string, number or boolean")
    return value


def _type(value: object, field: FilterField | None) -> None:
    if not _finite(value):  # NaN, Infinity; 1E+400 is a finite decimal
        raise FilterError("invalid_type", "a filter number is finite")
    if field is None:
        return
    if not value_fits(field.datatype, value):
        raise FilterError("invalid_type", f"{field.name} takes {field.datatype} values")
    _number_fits(field, value)


def _number_fits(field: FilterField, value: object) -> None:
    """A double is finite in float64; a decimal is exact within its declared precision and scale (if any)."""
    exact = _exact(value)
    if not isinstance(exact, Decimal):
        return
    if field.datatype == "double" and exact.copy_abs() > _FLOAT64_MAX:
        raise FilterError("invalid_type", f"{field.name} takes a finite double")
    scale, precision = getattr(field, "scale", None), getattr(field, "precision", None)
    fraction = _fraction_digits(value)
    if scale is not None and fraction > scale:
        raise FilterError("invalid_type", f"{field.name} takes at most {scale} digits after the point")
    if precision is not None and _whole_digits(exact) + max(fraction, scale or 0) > precision:
        raise FilterError("invalid_type", f"{field.name} takes at most {precision} digits")


def _whole_digits(exact: Decimal) -> int:
    """The digits before the point, counted on the digits as written: no context rounding."""
    _, digits, exponent = exact.as_tuple()
    significant = len(digits) - next((i for i, d in enumerate(digits) if d), len(digits))
    if not significant or not isinstance(exponent, int):  # a zero has no digits, however written
        return 0
    return max(0, significant + exponent)


def _moment(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _finite(value: object) -> bool:
    if isinstance(value, Decimal):
        return value.is_finite()  # no float conversion: no overflow, and sNaN is no exception
    return not isinstance(value, float) or math.isfinite(value)


def _fraction_digits(value: object) -> int:
    """The digits after the point of a number as written (1.500 has 1, 1E+400 none); 0 for anything else."""
    exact = _exact(value)
    if not isinstance(exact, Decimal):
        return 0
    _, digits, exponent = exact.as_tuple()
    if not isinstance(exponent, int) or exponent >= 0 or not any(digits):  # a zero has none
        return 0
    places = -exponent
    trailing = next((i for i, d in enumerate(reversed(digits)) if d), len(digits))
    return max(0, places - min(trailing, places))  # trailing zeros after the point are not digits (1.500 has 1)


def _allowed(value: object, field: FilterField | None) -> None:
    if field is not None and field.allowed_values and _exact(value) not in {_exact(v) for v in field.allowed_values}:
        raise FilterError("not_in_enum", f"{field.name} takes one of its allowed values")


def _exact(value: object) -> object:
    """A number as the decimal it is written as (a float by its shortest repr), so 100.00 is 100 and 0.1 is 0.1."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return value
    return Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
