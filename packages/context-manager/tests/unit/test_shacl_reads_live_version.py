# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SHACL reads the namespace-live ``latest`` artifacts whatever version the VKG reports.

A VKG that serves a deployed ontology version reports it as ``ontologyVersion``
(``"v3"``, the snapshot's ``owl:versionInfo``). Deep Reasoning hands that value to
the SHACL hook with each structured sub-result. Rules are published only to
``ontologies/{ns}/latest/``, and a version snapshot holds no rules, so reading
the artifacts under ``"v3"`` finds none and the rows go through unchecked.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from coa_common.shacl.row_to_rdf import R2rmlRowToRdf
from coa_common.shacl.runtime_validator import RuntimeShaclValidator, SkipReason
from coa_common.shacl.shape_source import S3ConstraintsTtlSource
from coa_serve.clients.ttl_cache import TtlLruCache
from coa_serve.orchestrator import Orchestrator
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit

NS = "http://ex.org/ont#"
TENANT = "acme"

_SHAPES = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:ClaimShape a sh:NodeShape ;
  sh:targetClass ind:Claim ;
  sh:property [ sh:path ind:claims_amount ; sh:minExclusive 0 ; sh:message "amount positive" ] .
"""

_R2RML = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:TM_Claims a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}claims/{{\\"id\\"}}" ; rr:class ind:Claim ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_amount ;
      rr:objectMap [ rr:column "\\"amount\\"" ; rr:datatype xsd:decimal ] ] .
"""


def _live_only_validator(reads: list[tuple[str, str]]) -> RuntimeShaclValidator:
    """Artifacts exist only under ``latest``, as the Rules publish writes them."""

    def shapes(ns: str, ver: str) -> str | None:
        reads.append(("shapes", ver))
        return _SHAPES if ver == "latest" else None

    def r2rml(ns: str, ver: str) -> str | None:
        reads.append(("r2rml", ver))
        return _R2RML if ver == "latest" else None

    return RuntimeShaclValidator(
        S3ConstraintsTtlSource(shapes), R2rmlRowToRdf(r2rml, TtlLruCache(ttl_s=900, max_size=8))
    )


def _orch(validator: RuntimeShaclValidator) -> Orchestrator:
    return Orchestrator(
        metric_resolver=MagicMock(),
        knowledge_retriever=MagicMock(),
        structured_query_tier=MagicMock(),
        shacl_validator=validator,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", ["v3", "1.0.0", None, "latest"])
async def test_row_validation_reads_latest_whatever_the_vkg_reports(reported):
    reads: list[tuple[str, str]] = []
    orch = _orch(_live_only_validator(reads))
    trace = TraceCollector()

    outcome = await orch._run_shacl_validation(
        rows=[{"id": 1, "amount": -5}, {"id": 2, "amount": 10}],
        columns=["id", "amount"],
        namespace=TENANT,
        ontology_version=reported,
        trace=trace,
    )

    assert outcome is not None
    assert outcome.skip_reason is not SkipReason.NO_SHAPES
    assert not outcome.skipped
    assert [w.row for w in outcome.warnings] == [0]
    assert reads and {ver for _, ver in reads} == {"latest"}


@pytest.mark.asyncio
async def test_has_shapes_probe_reads_latest_for_a_reported_snapshot_version():
    reads: list[tuple[str, str]] = []
    orch = _orch(_live_only_validator(reads))

    assert await orch._namespace_has_shapes(TENANT, "v3") is True
    assert {ver for _, ver in reads} == {"latest"}
