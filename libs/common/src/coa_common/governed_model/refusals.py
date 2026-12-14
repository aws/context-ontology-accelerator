# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Typed write-time refusals for the governed model.

The first six codes are stable vocabulary (graph-scope and segment validation). The
rest are proposals for the target model (unsealed, their public names wait on a decision).
Every name is language-neutral.
"""

from __future__ import annotations

from collections.abc import Sequence

SCHEMA_VALIDATION = "schema_validation"
UNDECLARED_FIELD = "undeclared_field"
UNSUPPORTED_SYNTAX = "unsupported_syntax"
INVALID_DATASET = "invalid_dataset"
OUT_OF_BOUNDS = "out_of_bounds"
INVALID_TYPE = "invalid_type"
UNBOUND_PARAMETER = "unbound_parameter"

UNKNOWN_REFERENCE = "unknown_reference"
DUPLICATE_NAME = "duplicate_name"
UNSUPPORTED_KIND = "unsupported_kind"
CONFLICTING_ENTITY = "conflicting_entity"
CROSS_SOURCE = "cross_source"
UNREACHABLE_DIMENSION = "unreachable_dimension"
REVISION_CONFLICT = "revision_conflict"
IN_USE = "in_use"
UNSUPPORTED_CAPABILITY = "unsupported_capability"
CORRUPT_RECORD = "corrupt_record"
ALIAS_CONFLICT = "alias_conflict"
REGISTRATION_PROBE_FAILED = "registration_probe_failed"
BACKFILL_PENDING = "backfill_pending"
AMBIGUOUS_TERM = "ambiguous_term"
DUPLICATE_DEFINITION = "duplicate_definition"


class ModelError(ValueError):
    """A write or read refused with a typed code before anything is stored."""

    def __init__(self, code: str, message: str, dependents: Sequence[str] = ()) -> None:
        """Carry the code, a message, and (for ``in_use``) the dependent object ids."""
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.dependents = tuple(dependents)
