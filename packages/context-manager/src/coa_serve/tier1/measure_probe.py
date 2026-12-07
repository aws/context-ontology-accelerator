# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Registration probes for declared relationships: early warning, never a safety guarantee.

A many->one declaration can be false in the data. At registration each relationship's one
side is probed for a ``toColumns`` value held by more than one row; a failing probe demotes
the declaration to undeclared, which the compiler treats as one-to-many, and the
registration reports a warning. Data loaded after a passing probe is caught at query time by
the row and fact counts every compiled read projects.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable, Mapping, Sequence

from coa_serve.tier1.metric_types import DatasetRelationship, MeasureCatalog, Relationship

Executor = Callable[[str], Awaitable[Sequence[Mapping[str, object]]]]
PROBED = (Relationship.MANY_TO_ONE, Relationship.ONE_TO_ONE)


def probe_statement(rel: DatasetRelationship, catalog: MeasureCatalog) -> str:
    """The probe for one relationship: a row back means a ``toColumns`` value is not unique."""
    keys = ", ".join(f"t.{c}" for c in rel.to_columns)
    table = catalog.datasets[rel.to_dataset].table
    return f"SELECT {keys} FROM {table} t GROUP BY {keys} HAVING COUNT(*) > 1 LIMIT 1"


def probe_statements(catalog: MeasureCatalog) -> dict[str, str]:
    """One probe statement per declared many->one relationship."""
    return {r.name: probe_statement(r, catalog) for r in catalog.relationships if r.cardinality in PROBED}


async def register_with_probes(catalog: MeasureCatalog, execute: Executor) -> tuple[MeasureCatalog, tuple[str, ...]]:
    """Run the probes; return the catalog with failing relationships demoted, and their names."""
    failing: list[str] = []
    for name, sql in probe_statements(catalog).items():
        if await execute(sql):
            failing.append(name)
    relationships = tuple(
        dataclasses.replace(r, cardinality=None) if r.name in failing else r for r in catalog.relationships
    )
    return dataclasses.replace(catalog, relationships=relationships), tuple(failing)
