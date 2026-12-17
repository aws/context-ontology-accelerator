# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A governed dataset's table is one its source's catalog has: the metric create gate, run on import and validate.

A dataset names its table by hand, and a mistyped or dropped one used to fail only when a question reached it. Each
dataset's ``source.table`` is checked by ``source_status.check_source_table_exists``, the gate the create and update
routes of the older metric store run on a metric's ``sourceTable``, with the same lookup (the source's steward-approved
catalog) and the same rule, words and outcomes:

- refused ``invalid_dataset`` (400) when the absence is **proven**: the catalog was read, lists at least one table for
  the source, and no unambiguous approved table resolves for the name (a missing table, one not yet approved, or a
  bare name that matches several);
- accepted, with nothing to prove, when the namespace has no catalog lookup or the catalog lists no table for the
  source (a source whose assets are not yet approved);
- ``SourceValidationUnavailableError`` (503) when the catalog is configured but cannot be read.

The import runs these after its own shape checks, inside the same write, so a refusal rolls the write back and the
order is the one a validation answers in.

Only the ``source.table`` of a dataset on the source the request names is checked (a dataset on another source is
refused by the catalog, which is the better message), once per distinct table.
Tables a SQL statement measure joins are inside its text.
"""

from __future__ import annotations

from typing import Any

import structlog
from coa_common.governed_model import _shape
from coa_common.governed_model.refusals import INVALID_DATASET, ModelError

from coa_metrics.lookups import LOOKUP_NOT_PROVIDED, LookupArgument
from coa_metrics.source_status import (
    build_validation_lookup,
    check_registered_source_approved,
    check_source_table_exists,
)

logger = structlog.get_logger(__name__)


def _declared_tables(documents: list[dict[str, Any]], only_source: str | None) -> list[tuple[str, str, str]]:
    """``(dataset name, source id, table)`` of each dataset on ``only_source`` naming a table, once per table."""
    found: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in documents:
        document = item.get("document")
        if item.get("kind") != "dataset" or not isinstance(document, dict):
            continue
        source = document.get("source")
        if not isinstance(source, dict):
            continue
        source_id, table = source.get("dataSourceId"), source.get("table")
        if only_source is not None and source_id != only_source:
            continue
        if isinstance(table, str) and not _well_formed(table):
            continue  # the import's shape check says what is wrong with it
        if isinstance(source_id, str) and isinstance(table, str) and table and "graphClass" not in source:
            if (source_id, table.lower()) in seen:
                continue
            seen.add((source_id, table.lower()))
            found.append((str(document.get("name") or item.get("key")), source_id, table))
    return found


def _well_formed(table: str) -> bool:
    try:
        _shape.table(table, "dataset.source.table")
    except ModelError:
        return False
    return True


def table_refusal(
    namespace: str,
    documents: list[dict[str, Any]],
    source_id: str | None = None,
    lookup: LookupArgument = LOOKUP_NOT_PROVIDED,
) -> ModelError | None:
    """The refusal for the first dataset whose table the source's catalog provably lacks, else None.

    ``source_id`` is the source the request names: a dataset on another one is left to the catalog's own refusal.

    Raises:
        SourceValidationUnavailableError: The catalog is configured but cannot be read (a 503), as on create.
    """
    declared = _declared_tables(documents, source_id)
    if not declared:
        return None
    lookup = build_validation_lookup(namespace) if lookup is LOOKUP_NOT_PROVIDED else lookup
    for dataset, owner, table in declared:
        rejection = check_source_table_exists(namespace, owner, table, data_source_lookup=lookup)
        if rejection is not None:
            return ModelError(INVALID_DATASET, f"dataset {dataset!r}: {rejection}")
    return None


def source_refusal(namespace: str, items: dict[str, dict[str, Any]]) -> ModelError | None:
    """The refusal for a registered source the metric create gate would refuse: not approved (a graph source included).

    ``items`` are the registry rows the request names (``interchange._registered_items(..., approved=False)``).
    """
    for source_id, item in sorted(items.items()):
        rejection = check_registered_source_approved(namespace, source_id, item)
        if rejection is not None:
            return ModelError(INVALID_DATASET, rejection)
    return None


def write_refusal(
    namespace: str, items: dict[str, dict[str, Any]], documents: list[dict[str, Any]], source_id: str | None
) -> ModelError | None:
    """The refusal of a governed write by the checks the metric create gate runs: its sources, then its tables."""
    return source_refusal(namespace, items) or table_refusal(namespace, documents, source_id)
