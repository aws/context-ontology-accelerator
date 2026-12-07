# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The local engine's numeric comparisons follow SPARQL 1.1 type promotion, as Neptune's do.

RDFLib compares numbers of different types exactly in Python. SPARQL 1.1 (XPath ``op:numeric-*``) promotes the
lower type first: an integer or decimal compared with a double becomes a double, and one compared with a float
becomes a float, as does a float compared with a double. So a stored double 0.8 equals a decimal threshold 0.8, and
an integer 2^53 + 1 equals the double 2^53. ``install`` wraps RDFLib's literal comparisons, once per process, to
promote that way; a comparison of two literals of one type, or of a non-number, is RDFLib's own.
"""

from __future__ import annotations

import math
import struct
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from rdflib.namespace import XSD
from rdflib.term import Literal

_COMPARISONS = ("__gt__", "__lt__", "__ge__", "__le__", "eq", "neq")
_installed = False


def _double(value: Any) -> float:
    """``value`` as an xsd:double holds it: past the double range, an integer is +INF or -INF."""
    try:
        return float(value)
    except OverflowError:
        return math.inf if value > 0 else -math.inf


def _single(value: Any) -> float:
    """``value`` rounded to a 32-bit float, as an xsd:float holds it: past the float range, +INF or -INF."""
    double = _double(value)
    try:  # IEEE packing rounds to nearest and raises only for a finite value that rounds past the float range
        packed = struct.pack(">f", double)
    except OverflowError:
        return math.copysign(math.inf, double)
    return float(struct.unpack(">f", packed)[0])


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def _promoted(left: Any, right: Any) -> tuple[Any, Any]:
    """The pair promoted to the higher of double and float when either side is one; else as given."""
    if not (isinstance(left, Literal) and isinstance(right, Literal)):
        return left, right
    a, b = left.toPython(), right.toPython()
    if not (_is_number(a) and _is_number(b)) or left.datatype == right.datatype:
        return left, right
    if XSD.double in (left.datatype, right.datatype):  # an xsd:float side keeps its 32-bit value
        a, b = (_single(v) if lit.datatype == XSD.float else _double(v) for lit, v in ((left, a), (right, b)))
        return Literal(a, datatype=XSD.double), Literal(b, datatype=XSD.double)
    if XSD.float in (left.datatype, right.datatype):
        return Literal(_single(a), datatype=XSD.float), Literal(_single(b), datatype=XSD.float)
    return left, right


def _promoting(compare: Callable[[Any, Any], Any]) -> Callable[[Any, Any], Any]:
    def promoted(self: Any, other: Any) -> Any:
        return compare(*_promoted(self, other))

    return promoted


def install() -> None:
    """Make RDFLib's literal comparisons promote numbers of different types as SPARQL 1.1 does (idempotent)."""
    global _installed
    if _installed:
        return
    for name in _COMPARISONS:
        setattr(Literal, name, _promoting(getattr(Literal, name)))
    _installed = True
