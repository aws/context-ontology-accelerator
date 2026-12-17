# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pure runtime SHACL validator core, shared by serve (query-time) and ontology-engine.

Relocated from ``coa_serve.shacl`` so both ``coa_serve`` and ``coa_ontology`` can
import the same validator core without a cross-package dependency on serve. This
package holds ONLY the pure validator pieces:

- ``ShapeSource`` / ``S3ConstraintsTtlSource`` / ``ParsedShapes`` -- load +
  pre-parse published shapes, version-keyed, with the pruning index.
- ``RowToRdf`` / ``R2rmlRowToRdf`` / ``ColumnMapping`` -- reverse map result rows
  into an rdflib Graph.
- ``RuntimeShaclValidator`` -- early-exit + pyshacl -> ``ValidationOutcome``.
- ``Tier3GraphToRdf`` -- build an rdflib data graph of a namespace's typed A-Box
  instances for graph-sourced (Tier-3) validation.
- ``CompositeValidator`` / ``ValidationPlugin`` / ``merge_outcomes`` -- the
  pluggable validation framework.

Serve-specific assembly/metrics/trace glue (``build``, ``explain``, ``metrics``,
``artifact_reader``, ``answer_faithfulness``) stays in ``coa_serve.shacl``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

# The validator core (``runtime_validator`` -> pyshacl, ``safety`` -> google-re2) is
# imported lazily, one submodule per name on first access, so that importing only the
# lightweight SPARQL-text helpers in ``coa_common.sparql`` (all ``coa_serve.query_utils``
# needs on the EvaluateMetrics path) never pulls in pyshacl or RE2. A Lambda bundle that runs
# metric evaluation but never SHACL (e.g. the metric service) therefore does not need those
# wheels; importing this package eagerly used to force them and crashed such a bundle on import.
#
# The engine guards (no SPARQL network access, RE2 for user regexes) are installed when
# ``coa_common.shacl.safety`` itself loads, which every validator submodule imports, so they are
# in place before any rule runs regardless of which name or submodule pulled the core in.
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "CompositeValidator": ("plugins", "CompositeValidator"),
    "ValidationPlugin": ("plugins", "ValidationPlugin"),
    "merge_outcomes": ("plugins", "merge_outcomes"),
    "ColumnMapping": ("row_to_rdf", "ColumnMapping"),
    "R2rmlRowToRdf": ("row_to_rdf", "R2rmlRowToRdf"),
    "RowToRdf": ("row_to_rdf", "RowToRdf"),
    "parse_r2rml_reverse_map": ("row_to_rdf", "parse_r2rml_reverse_map"),
    "ERROR_SKIP_REASONS": ("runtime_validator", "ERROR_SKIP_REASONS"),
    "MAX_SERIALIZED_WARNINGS": ("runtime_validator", "MAX_SERIALIZED_WARNINGS"),
    "MAX_UNVALIDATED_COLUMNS": ("runtime_validator", "MAX_UNVALIDATED_COLUMNS"),
    "UNVERIFIED_SKIP_REASONS": ("runtime_validator", "UNVERIFIED_SKIP_REASONS"),
    "ConformanceWarning": ("runtime_validator", "ConformanceWarning"),
    "RuntimeShaclValidator": ("runtime_validator", "RuntimeShaclValidator"),
    "SkipReason": ("runtime_validator", "SkipReason"),
    "ValidationOutcome": ("runtime_validator", "ValidationOutcome"),
    "group_violations": ("runtime_validator", "group_violations"),
    "rules_applied": ("runtime_validator", "rules_applied"),
    "check_pattern": ("safety", "check_pattern"),
    "screen_shapes_graph": ("safety", "screen_shapes_graph"),
    "warm_sparql_parser": ("safety", "warm_sparql_parser"),
    "ParsedShapes": ("shape_source", "ParsedShapes"),
    "S3ConstraintsTtlSource": ("shape_source", "S3ConstraintsTtlSource"),
    "ShapeSource": ("shape_source", "ShapeSource"),
    "parse_constraint_shapes": ("shape_source", "_parse_and_index"),
    "parse_rule_shapes": ("shape_source", "_parse_rules"),
    "Tier3GraphToRdf": ("tier3_graph_to_rdf", "Tier3GraphToRdf"),
}


def __getattr__(name: str) -> Any:
    """Import the owning submodule on first access (PEP 562), then cache the symbol."""
    try:
        module_name, attr = _LAZY_EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    module = importlib.import_module(f"{__name__}.{module_name}")
    value = getattr(module, attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(__all__)


if TYPE_CHECKING:  # import the names statically for type checkers and IDEs only
    # ruff cannot see the computed __all__ below, so each import is marked noqa: F401.
    from coa_common.shacl.plugins import CompositeValidator, ValidationPlugin, merge_outcomes  # noqa: F401
    from coa_common.shacl.row_to_rdf import (  # noqa: F401
        ColumnMapping,
        R2rmlRowToRdf,
        RowToRdf,
        parse_r2rml_reverse_map,
    )
    from coa_common.shacl.runtime_validator import (  # noqa: F401
        ERROR_SKIP_REASONS,
        MAX_SERIALIZED_WARNINGS,
        MAX_UNVALIDATED_COLUMNS,
        UNVERIFIED_SKIP_REASONS,
        ConformanceWarning,
        RuntimeShaclValidator,
        SkipReason,
        ValidationOutcome,
        group_violations,
        rules_applied,
    )
    from coa_common.shacl.safety import check_pattern, screen_shapes_graph, warm_sparql_parser  # noqa: F401
    from coa_common.shacl.shape_source import ParsedShapes, S3ConstraintsTtlSource, ShapeSource  # noqa: F401
    from coa_common.shacl.shape_source import _parse_and_index as parse_constraint_shapes  # noqa: F401
    from coa_common.shacl.shape_source import _parse_rules as parse_rule_shapes  # noqa: F401
    from coa_common.shacl.tier3_graph_to_rdf import Tier3GraphToRdf  # noqa: F401

# Single runtime source of truth for the public surface: ``_LAZY_EXPORTS`` drives
# ``__getattr__``, ``import *`` and ``__dir__`` alike, so a name can never be in one
# without the others. The ``TYPE_CHECKING`` block above mirrors it for type checkers only.
__all__ = sorted(_LAZY_EXPORTS)
