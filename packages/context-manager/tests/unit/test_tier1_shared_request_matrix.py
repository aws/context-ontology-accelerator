# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The one request-level matrix (coa_common.request_conformance) through tier1's entry point.

Every case's call is bound by bind_metric_request against the matrix's catalog, converted to tier1's
MeasureCatalog. Its outcome must be the matrix's: the refusal code, or "ok" when the call binds. tier1 calls
coa_common.request_validation.validate_request itself, so the matrix is the shared validator's; this file proves
tier1 reaches it, and that tier1's own binding refuses nothing the validator passes.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_common import request_conformance as rc
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.metric_types import (
    Dataset,
    DatasetField,
    DatasetRelationship,
    MeasureAgg,
    MeasureCatalog,
    MeasureEntity,
    MetricDefinitionRead,
    MetricParameter,
    MetricRead,
    ParamType,
    Relationship,
    SegmentDefinition,
)

pytestmark = pytest.mark.unit

_KEYS = {"customers": ("customer_id",), "orders": ("order_id",)}


def _parameter(p: rc.Parameter) -> MetricParameter:
    return MetricParameter(
        p.name, ParamType(p.type), p.default, p.minimum, p.maximum, tuple(p.allowed_values), iri=p.iri
    )


def _catalog(c: rc.Catalog) -> MeasureCatalog:
    datasets = {
        n: Dataset(
            n,
            f"shop.{n}",
            _KEYS[n],
            {
                f.name: DatasetField(
                    f.name,
                    f.datatype,
                    scale=f.scale,
                    dimension=f.dimension,
                    filterable=f.filterable,
                    allowed_values=tuple(f.allowed_values),
                )
                for f in d.fields.values()
            },
        )
        for n, d in c.datasets.items()
    }
    return MeasureCatalog(
        entities={n: MeasureEntity(e.name, e.dataset, e.key, tuple(e.dimensions)) for n, e in c.entities.items()},
        datasets=datasets,
        relationships=tuple(
            DatasetRelationship(
                r.name, r.from_dataset, r.to_dataset, r.to_columns, r.to_columns, Relationship(r.cardinality)
            )
            for r in c.relationships
        ),
        segments={
            n: SegmentDefinition(
                s.name,
                s.dataset,
                s.entity,
                parameters={k: _parameter(p) for k, p in s.parameters.items()},
                presets=dict(s.presets),
            )
            for n, s in c.segments.items()
        },
        metrics={
            n: MetricDefinitionRead(
                m.name,
                m.dataset,
                MeasureAgg.SUM,
                "amount",
                allowed_dimensions=tuple(m.allowed_dimensions),
                allowed_filters=tuple(m.allowed_filters),
            )
            for n, m in c.metrics.items()
        },
        max_segments=c.max_segments,
        allow_exclusion=c.allow_exclusion,
    )


CATALOG = _catalog(rc.CATALOG)


def _outcome(call: Any) -> str:
    bound = bind_metric_request(call, CATALOG)
    return "ok" if isinstance(bound, MetricRead) else str(bound.reason)


_CASES = rc.all_cases(serves_groups=CATALOG.serves_segment_groups)  # tier1's own flag


@pytest.mark.parametrize(("call", "expected"), [pytest.param(c, e, id=n) for n, c, e in _CASES])
def test_tier1_answers_the_shared_request_matrix(call: Any, expected: str) -> None:
    assert _outcome(call) == expected


def test_the_matrix_is_the_shared_one() -> None:
    assert len(_CASES) == len({n for n, _c, _e in _CASES}) and len(_CASES) >= 98
