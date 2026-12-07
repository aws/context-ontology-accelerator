# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve-side runtime SHACL validation.

A-Box (instance) validation of Tier-1 / Tier-2 result rows against published
SHACL shapes at query time. Non-blocking by default: rows are
never dropped; each violation becomes a ``ConformanceWarning`` attached to a
``shacl_validate`` trace step. An opt-in per-request blocking mode
(``ServiceConfig.shacl_blocking`` / ``options.shaclBlocking``, default off)
withholds violating rows and records a ``shacl_blocking`` trace step.

Public surface (kept behind protocols so every consequential choice stays a
two-way door):

- ``ShapeSource`` / ``S3ConstraintsTtlSource`` -- load + pre-parse published
  shapes, version-keyed, with the pruning index.
- ``RowToRdf`` / ``R2rmlRowToRdf``             -- reverse map result rows -> Graph.
- ``RuntimeShaclValidator``                    -- early-exit + pyshacl ->
  ``ValidationOutcome`` (skipped flag + list[ConformanceWarning]).
"""

from __future__ import annotations

from coa_common.shacl import (
    ERROR_SKIP_REASONS,
    MAX_SERIALIZED_WARNINGS,
    MAX_UNVALIDATED_COLUMNS,
    ColumnMapping,
    CompositeValidator,
    ConformanceWarning,
    ParsedShapes,
    R2rmlRowToRdf,
    RowToRdf,
    RuntimeShaclValidator,
    S3ConstraintsTtlSource,
    ShapeSource,
    SkipReason,
    Tier3GraphToRdf,
    ValidationOutcome,
    ValidationPlugin,
    group_violations,
    merge_outcomes,
    parse_r2rml_reverse_map,
)

from .artifact_reader import S3TurtleArtifactReader
from .build import build_shacl_validator
from .metrics import EmfShaclMetrics, ShaclMetrics

__all__ = [
    "ERROR_SKIP_REASONS",
    "MAX_SERIALIZED_WARNINGS",
    "MAX_UNVALIDATED_COLUMNS",
    "ColumnMapping",
    "CompositeValidator",
    "ConformanceWarning",
    "EmfShaclMetrics",
    "ParsedShapes",
    "R2rmlRowToRdf",
    "RowToRdf",
    "RuntimeShaclValidator",
    "S3ConstraintsTtlSource",
    "S3TurtleArtifactReader",
    "ShaclMetrics",
    "ShapeSource",
    "SkipReason",
    "Tier3GraphToRdf",
    "ValidationOutcome",
    "ValidationPlugin",
    "build_shacl_validator",
    "group_violations",
    "merge_outcomes",
    "parse_r2rml_reverse_map",
]
