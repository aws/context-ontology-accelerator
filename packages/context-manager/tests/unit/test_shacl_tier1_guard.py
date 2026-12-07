# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Guard: every Tier-1 answer path runs runtime SHACL validation.

A Tier-1 answer must record a ``shacl_validate`` step and, under blocking,
withhold the failing row. These tests drive ``Orchestrator.resolve`` end to end
(metric or fragment match → firewall → executor → assembly) with an in-memory validator, so a
refactor that moves Tier-1 execution without carrying the validation call fails
here instead of silently dropping enforcement.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.shacl.row_to_rdf import R2rmlRowToRdf
from coa_common.shacl.runtime_validator import RuntimeShaclValidator
from coa_common.shacl.shape_source import S3ConstraintsTtlSource
from coa_serve.clients.base import QueryResult
from coa_serve.clients.ttl_cache import TtlLruCache
from coa_serve.models import InvokeRequest
from coa_serve.orchestrator import Orchestrator
from coa_serve.tier1.metric_resolver import MetricMatch

from tests.unit.test_orchestrator_fragment import _fragment_orch

pytestmark = pytest.mark.unit

NS = "http://ex.org/ont#"

_SHAPES = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:ClaimShape a sh:NodeShape ;
  sh:targetClass ind:Claim ;
  sh:property [ sh:path ind:claims_amount ; sh:datatype xsd:decimal ; sh:minInclusive 100 ] .
"""

_R2RML = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:TM a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}claims/{{\\"id\\"}}" ; rr:class ind:Claim ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_amount ;
      rr:objectMap [ rr:column "amount" ; rr:datatype xsd:decimal ] ] .
"""

_ROWS = [{"id": 1, "amount": "150.00"}, {"id": 2, "amount": "50.00"}]


def _validator() -> RuntimeShaclValidator:
    return RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: _SHAPES),
        R2rmlRowToRdf(lambda ns, ver: _R2RML, TtlLruCache(ttl_s=900, max_size=8)),
    )


def _metric_orchestrator() -> Orchestrator:
    metric_resolver = AsyncMock()
    metric_resolver.match.return_value = MetricMatch(
        found=True,
        metric_name="claim_amounts",
        sql_template="SELECT id, amount FROM claims",
        columns=["id", "amount"],
        data_source_id="ds-claims",
    )
    query_executor = AsyncMock()
    query_executor.execute.return_value = QueryResult(
        rows=[dict(r) for r in _ROWS], columns=["id", "amount"], row_count=len(_ROWS), truncated=False
    )
    return Orchestrator(
        metric_resolver=metric_resolver,
        knowledge_retriever=MagicMock(),
        structured_query_tier=MagicMock(),
        query_executor=query_executor,
        shacl_validator=_validator(),
    )


def _fragment_orchestrator() -> Orchestrator:
    orch = _fragment_orch()
    orch._shacl_validator = _validator()
    orch._query_executor.execute.return_value = QueryResult(
        rows=[dict(r) for r in _ROWS], columns=["id", "amount"], row_count=len(_ROWS), truncated=False
    )
    return orch


# The single-metric match and the fragment (composed-metric) match both end in
# _execute_metric_sql; each path must carry the validation call.
_PATHS = [
    pytest.param(_metric_orchestrator, "claim amounts", id="metric"),
    pytest.param(_fragment_orchestrator, "how many members in the us listen to jazz", id="fragment"),
]


def _step(response, name):
    return next((s for s in response.result.trace if s.step == name), None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("make", "question"), _PATHS)
async def test_tier1_answer_records_shacl_validate_step(make, question):
    orch = make()
    response = await orch.resolve(InvokeRequest(query=question, namespace="demo"))

    assert response.result.tier == 1
    step = _step(response, "shacl_validate")
    assert step is not None, "a Tier-1 answer must be validated"
    assert step.detail.get("violationCount", 0) >= 1
    assert len(response.result.result_rows) == 2, "informational mode returns every row"


@pytest.mark.asyncio
@pytest.mark.parametrize(("make", "question"), _PATHS)
async def test_tier1_answer_withholds_failing_row_under_blocking(make, question):
    orch = make()
    response = await orch.resolve(InvokeRequest(query=question, namespace="demo", options={"shaclBlocking": True}))

    assert response.result.tier == 1
    assert _step(response, "shacl_validate") is not None
    blocking = _step(response, "shacl_blocking")
    assert blocking is not None and blocking.detail["rowsWithheld"] == 1
    assert [r["id"] for r in response.result.result_rows] == [1]


@pytest.mark.asyncio
async def test_fragment_rows_are_validated_when_the_executor_returns_no_columns():
    """A fragment match declares no columns; the row keys are used instead of skipping."""
    orch = _fragment_orchestrator()
    orch._query_executor.execute.return_value = QueryResult(
        rows=[dict(r) for r in _ROWS], columns=[], row_count=len(_ROWS), truncated=False
    )
    response = await orch.resolve(
        InvokeRequest(
            query="how many members in the us listen to jazz", namespace="demo", options={"shaclBlocking": True}
        )
    )
    step = _step(response, "shacl_validate")
    assert step is not None and step.detail.get("violationCount") == 1
    assert [r["id"] for r in response.result.result_rows] == [1]
