# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Strict document shape checks shared by every object codec."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from coa_common.governed_model.refusals import (
    DUPLICATE_NAME,
    SCHEMA_VALIDATION,
    UNDECLARED_FIELD,
    ModelError,
)

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_QUALIFIED = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")
_TABLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,2}$")
_IRI = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:[^\s<>\"{}|\\^`]+$")


def mapping(value: Any, where: str) -> Mapping[str, Any]:
    """Return ``value`` as a JSON object, or refuse."""
    if not isinstance(value, Mapping):
        raise ModelError(SCHEMA_VALIDATION, f"{where} must be an object")
    return value


def members(doc: Mapping[str, Any], where: str, required: Collection[str], optional: Collection[str] = ()) -> None:
    """Refuse an unknown member (``undeclared_field``) or a missing required one."""
    unknown = sorted(set(doc) - set(required) - set(optional))
    if unknown:
        raise ModelError(UNDECLARED_FIELD, f"{where} does not declare {unknown}")
    missing = sorted(set(required) - set(doc))
    if missing:
        raise ModelError(SCHEMA_VALIDATION, f"{where} is missing {missing}")


_NAME_RULE = "must be a name of letters, digits and _, starting with a letter or _"
_RULES = {
    _IDENT: _NAME_RULE,
    _QUALIFIED: f"{_NAME_RULE}, optionally qualified once as schema.table",
    _TABLE: f"{_NAME_RULE}, optionally qualified as schema.table or catalog.schema.table",
    _IRI: "must be a full IRI such as https://example.test/schema/Housemate",
}
_SHOWN = 60


def _got(value: Any) -> str:
    shown = repr(value)
    return f"{shown[: _SHOWN - 2]}…{shown[-1]}" if len(shown) > _SHOWN else shown


def text(value: Any, where: str, pattern: re.Pattern[str] | None = None) -> str:
    """Return a non-empty string (optionally matching ``pattern``), or refuse naming the rule it breaks."""
    if value is None or value == "":
        raise ModelError(SCHEMA_VALIDATION, f"{where} is required")
    if not isinstance(value, str):
        raise ModelError(SCHEMA_VALIDATION, f"{where} must be text (got {_got(value)})")
    if pattern is not None and not pattern.fullmatch(value):
        rule = _RULES.get(pattern, "is not in the expected form")
        raise ModelError(SCHEMA_VALIDATION, f"{where} {rule} (got {_got(value)})")
    return value


def ident(value: Any, where: str) -> str:
    """Return a plain identifier."""
    return text(value, where, _IDENT)


def qualified(value: Any, where: str) -> str:
    """Return an identifier with at most one qualifying prefix (``schema.table``)."""
    return text(value, where, _QUALIFIED)


def table(value: Any, where: str) -> str:
    """Return a table name of 1 to 3 identifiers (``table``, ``schema.table``, ``catalog.schema.table``)."""
    return text(value, where, _TABLE)


def iri(value: Any, where: str) -> str:
    """Return an absolute IRI."""
    return text(value, where, _IRI)


def is_iri(value: Any) -> bool:
    """Whether ``value`` is an absolute IRI string."""
    return isinstance(value, str) and _IRI.fullmatch(value) is not None


def flag(value: Any, where: str) -> bool:
    """Return a JSON boolean; ``"true"`` or ``1`` is refused, never coerced."""
    if not isinstance(value, bool):
        raise ModelError(SCHEMA_VALIDATION, f"{where} must be a boolean")
    return value


def scale(value: Any, where: str) -> int:
    """Return a non-negative JSON integer; booleans and numeric strings are refused."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ModelError(SCHEMA_VALIDATION, f"{where} must be a non-negative integer")
    return int(value)


def choice(value: Any, allowed: Collection[str], where: str) -> str:
    """Return one of the ``allowed`` strings."""
    if not isinstance(value, str) or value not in allowed:
        raise ModelError(SCHEMA_VALIDATION, f"{where} must be one of {sorted(allowed)}")
    return value


def listed(value: Any, where: str, allow_empty: bool = False) -> list[Any]:
    """Return a JSON array (non-empty unless ``allow_empty``)."""
    if not isinstance(value, list) or (not value and not allow_empty):
        raise ModelError(SCHEMA_VALIDATION, f"{where} must be a {'' if allow_empty else 'non-empty '}list")
    return value


def unique(names: list[str], where: str) -> None:
    """Refuse a repeated name with ``duplicate_name``."""
    seen: set[str] = set()
    for name in names:
        if name in seen:
            raise ModelError(DUPLICATE_NAME, f"{where} repeats {name!r}")
        seen.add(name)


_LISTED = 5


def preview(value: Any) -> str:
    """``repr(value)``, cut to at most 60 characters so a refusal never repeats a large value."""
    try:
        shown = repr(value)
    except (RecursionError, ValueError):  # nested too deep, or an int of more digits than Python writes out
        return f"a {type(value).__name__}"
    return f"{shown[: _SHOWN - 2]}…{shown[-1]}" if len(shown) > _SHOWN else shown


def listing(values: Sequence[Any]) -> str:
    """``values`` as a list literal of at most five previews, then how many more there are."""
    shown = f"[{', '.join(preview(v) for v in values[:_LISTED])}]"
    return f"{shown} and {len(values) - _LISTED} more" if len(values) > _LISTED else shown


def is_table(value: Any) -> bool:
    """Whether ``value`` is a table name of 1 to 3 identifiers."""
    return isinstance(value, str) and _TABLE.fullmatch(value) is not None
