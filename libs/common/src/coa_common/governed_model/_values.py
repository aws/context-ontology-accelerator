# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exact numbers: admitted as finite decimals and stored as decimal strings, never rounded."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from coa_common.governed_model.refusals import SCHEMA_VALIDATION, ModelError

_NUMBER = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")


def exact_number(value: Any, where: str) -> Decimal:
    """Return ``value`` as a finite Decimal; booleans, NaN and infinities are refused."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ModelError(SCHEMA_VALIDATION, f"{where} must be a number")
    if isinstance(value, str) and not _NUMBER.fullmatch(value):
        raise ModelError(SCHEMA_VALIDATION, f"{where} must be a finite decimal number")
    try:
        number = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
    except InvalidOperation as exc:
        raise ModelError(SCHEMA_VALIDATION, f"{where} must be a finite decimal number") from exc
    if not number.is_finite():
        raise ModelError(SCHEMA_VALIDATION, f"{where} must be finite")
    return number


def stored_number(number: Decimal) -> str:
    """The stored lexical form: a decimal string that a JSON reader cannot round."""
    return str(number)
