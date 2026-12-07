# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tolerant reads for clients: discriminator enums and unions are open.

A response written by a newer server may carry an enum value, identity kind or body
language this reader does not know. The reader surfaces it as an ``UnknownVariant`` and
keeps going. Writes stay strict: the server refuses anything it does not implement.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from coa_common.governed_model.bodies import BODY_CODECS, decode_body
from coa_common.governed_model.entities import decode_identity


@dataclass(frozen=True)
class UnknownVariant:
    """A value or union member this reader does not know, kept as received."""

    tag: str
    raw: Any


def read_enum(value: str, known: Collection[str]) -> str | UnknownVariant:
    """Return a known enum value, or an UnknownVariant of it."""
    return value if value in known else UnknownVariant(value, value)


def read_identity(value: dict[str, Any]) -> Any:
    """Decode a known identity kind, or surface an unknown one."""
    kind = value.get("kind")
    if kind not in ("SQL_KEY", "RDF_IRI"):
        return UnknownVariant(str(kind), value)
    return decode_identity(value)


def read_body(value: dict[str, Any]) -> Any:
    """Decode a known body language, or surface an unknown one."""
    if len(value) == 1:
        ((language, member),) = value.items()
        if language not in BODY_CODECS:
            return UnknownVariant(language, member)
    return decode_body(value)
