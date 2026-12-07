# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integration-style parity test for SHACL row-validation across Standard vs Deep-Reasoning.

Regression guard for the DR fast-path prefetch validation-bypass (the
parity): in deep-reasoning mode the fast-path prefetch serves structured
``nl_to_sql`` rows and — when the sufficiency check passes — sets
``skip_loop=True`` so the MAIN agentic loop (which carries the SHACL row-hook) is
skipped. Before the fix the prefetched rows reached synthesis WITHOUT ever being
validated, so a ``shaclBlocking`` constraint silently failed to block and the DR
trace reported ZERO row violations where Standard Tier-2 reported several.

This test wires the SAME components both paths use in production — a REAL
``RuntimeShaclValidator`` over induction-compiled shapes, and the REAL
``Orchestrator._shacl_hook`` closure (``_run_shacl_validation`` +
``_apply_shacl_blocking``) — and asserts the DR prefetch path produces the SAME
violation set as the Standard row path over the same constrained rows. No AWS, no
Bedrock, no deployed runtime: the shapes/R2RML come from the real compiler and
pyshacl runs locally.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from coa_common.shacl.row_to_rdf import R2rmlRowToRdf
from coa_common.shacl.runtime_validator import RuntimeShaclValidator
from coa_common.shacl.shape_source import S3ConstraintsTtlSource
from coa_serve.clients.ttl_cache import TtlLruCache
from coa_serve.orchestrator import Orchestrator
from coa_serve.tier3.agentic import AgenticBudgetConfig
from coa_serve.tier3.agentic.models import SubQuestion
from coa_serve.tier3.agentic.retriever import AgenticRetriever
from coa_serve.tier3.agentic.tools.base import ToolResult
from coa_serve.tier3.agentic.tools.registry import ToolRegistry
from coa_serve.tier3.synthesizer import SynthesisResult
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit

NS = "http://ex.org/ont#"
TENANT = "acme"


# ── Real induction-produced SHACL + R2RML (same fixtures as test_shacl_runtime) ──


def _shapes_ttl() -> str:
    from coa_ontology.validation.shapes.config import (
        ClassConstraints,
        ConstraintConfig,
        ConstraintSource,
        ConstraintType,
        PropertyConstraint,
        compile_to_shacl,
    )

    cfg = ConstraintConfig(
        classes=[
            ClassConstraints(
                class_uri=f"{NS}Claim",
                class_name="claims",
                constraints=[
                    PropertyConstraint(
                        property_path=f"{NS}claims_amount",
                        property_name="amount",
                        constraint_type=ConstraintType.POSITIVE,
                        params={"min_exclusive": 0},
                        source=ConstraintSource.DB_CONSTRAINT,
                        description="amount positive",
                    ),
                    PropertyConstraint(
                        property_path=f"{NS}claims_status",
                        property_name="status",
                        constraint_type=ConstraintType.REQUIRED,
                        source=ConstraintSource.DB_CONSTRAINT,
                        description="status required",
                    ),
                ],
            )
        ]
    )
    return compile_to_shacl(cfg, NS)


def _r2rml_ttl() -> str:
    return f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:TM_Claims a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{NS}claims/{{\\"id\\"}}" ; rr:class ind:Claim ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_amount ;
      rr:objectMap [ rr:column "\\"amount\\"" ; rr:datatype xsd:decimal ] ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_status ;
      rr:objectMap [ rr:column "\\"status\\"" ; rr:datatype xsd:string ] ] .
"""


def _real_validator() -> RuntimeShaclValidator:
    shapes, r2rml = _shapes_ttl(), _r2rml_ttl()
    shape_source = S3ConstraintsTtlSource(lambda ns, ver: shapes)
    row_to_rdf = R2rmlRowToRdf(lambda ns, ver: r2rml, TtlLruCache(ttl_s=900, max_size=8))
    return RuntimeShaclValidator(shape_source, row_to_rdf)


def _orch(validator: RuntimeShaclValidator) -> Orchestrator:
    return Orchestrator(
        metric_resolver=MagicMock(),
        knowledge_retriever=MagicMock(),
        structured_query_tier=MagicMock(),
        shacl_validator=validator,
    )


def _warning_set(trace: TraceCollector) -> set[tuple]:
    """Collect the row-level SHACL violation set from a trace's shacl_validate step.

    Normalised to ``(row, shape, constraint)`` tuples so the Standard row path and
    the DR prefetch path can be compared for EQUALITY regardless of which path
    produced them.
    """
    out: set[tuple] = set()
    for s in trace.steps:
        if s.step == "shacl_validate" and s.conformance_warnings:
            for w in s.conformance_warnings:
                out.add((w.get("row"), w.get("shape"), w.get("constraint")))
    return out


# ── the orchestrator's production hook (verbatim shape of _run_tier3's closure) ──


def _build_shacl_hook(orch: Orchestrator, *, blocking: bool):
    async def _shacl_hook(rows, columns, ontology_version, hook_trace):  # noqa: ANN001
        outcome = await orch._run_shacl_validation(
            rows=rows,
            columns=columns,
            namespace=TENANT,
            ontology_version=ontology_version or None,
            trace=hook_trace,
            explain=False,
        )
        if not blocking:
            return None
        kept = orch._apply_shacl_blocking(rows, outcome, namespace=TENANT, trace=hook_trace)
        return kept if len(kept) != len(rows) else None

    return _shacl_hook


# ── DR fast-path prefetch doubles (skip_loop=True) ──


class _StructuredTool:
    name = "nl_to_sql"
    description = "sql"
    input_schema = {"query": "str"}
    output_schema: dict = {}

    def __init__(self, rows, columns) -> None:
        self._rows = tuple(rows)
        self._columns = tuple(columns)

    async def invoke(self, *, namespace, query="", **_):
        return ToolResult(
            rows=self._rows,
            columns=self._columns,
            ontology_version="v7",
            items=tuple({"type": "row", **r} for r in self._rows),
            detail=f"nl_to_sql: {len(self._rows)} rows",
        )


class _SufficientController:
    async def assess(self, sub_question: SubQuestion, ctx):
        return True, "working answer"

    async def run_one_loop(self, *a, **kw):  # pragma: no cover - skipped on the fast path
        raise AssertionError("main loop must be skipped (skip_loop=True) on this fast path")


class _Decomposer:
    async def decompose_with_language(self, query, trace=None):
        return [SubQuestion(text=query)], "en"

    async def decompose_with_terms(self, query, trace=None):
        return [SubQuestion(text=query)], "en", []


class _Synth:
    def __init__(self) -> None:
        self.structured_rows: list[dict] | None = None

    async def synthesize(self, query, chunks, entities, *, structured_data=None, **_):
        self.structured_rows = list(structured_data) if structured_data is not None else []
        return SynthesisResult(answer="ok", confidence=0.8, duration_ms=1)


def _dr_retriever(tool, synth) -> AgenticRetriever:
    reg = ToolRegistry()
    reg.register(tool)
    return AgenticRetriever(
        reg,
        _SufficientController(),
        _Decomposer(),
        synth,
        AgenticBudgetConfig(max_steps=2, time_budget_s=60),
        final_semantic_search=False,
    )


# Rows: row 0 violates POSITIVE (amount -5) AND REQUIRED (status None);
# row 1 is conforming. Columns map via R2RML to the constrained properties.
_ROWS = [{"id": 1, "amount": -5, "status": None}, {"id": 2, "amount": 50, "status": "OPEN"}]
_COLUMNS = ["id", "amount", "status"]


class TestStandardVsDeepReasoningParity:
    @pytest.mark.asyncio
    async def test_dr_prefetch_produces_the_same_violation_set_as_standard(self):
        """Parity: the DR fast-path prefetch validation yields the SAME SHACL
        row violations as the Standard Tier-2 row path over the same rows — the
        regression guard for the fast-path bypass."""
        # 1) Standard row path: validate the rows directly (what Tier-2 does).
        std_orch = _orch(_real_validator())
        std_trace = TraceCollector()
        std_outcome = await std_orch._run_shacl_validation(
            rows=[dict(r) for r in _ROWS],
            columns=list(_COLUMNS),
            namespace=TENANT,
            ontology_version="v7",
            trace=std_trace,
        )
        standard_violations = _warning_set(std_trace)
        # Sanity: the constrained rows DO violate (so the test is meaningful).
        assert std_outcome is not None and not std_outcome.skipped
        assert len(standard_violations) >= 1

        # 2) DR fast-path prefetch: the SAME hook, driven through skip_loop=True.
        dr_orch = _orch(_real_validator())
        dr_trace = TraceCollector()
        synth = _Synth()
        tool = _StructuredTool([dict(r) for r in _ROWS], _COLUMNS)
        await _dr_retriever(tool, synth).resolve(
            "list claims with amount and status",
            TENANT,
            options={"prefetchMode": "assess"},
            trace=dr_trace,
            shacl_hook=_build_shacl_hook(dr_orch, blocking=False),
        )
        dr_violations = _warning_set(dr_trace)

        # PARITY: identical violation sets. Before the fix dr_violations was empty
        # (the prefetched rows never hit the hook) while standard_violations was not.
        assert dr_violations == standard_violations

    @pytest.mark.asyncio
    async def test_dr_prefetch_blocking_withholds_the_same_rows_standard_would(self):
        """With per-request blocking on, the DR prefetch withholds the violating row
        from synthesis — closing the bypass where a shaclBlocking constraint failed
        to block on the fast path."""
        dr_orch = _orch(_real_validator())
        synth = _Synth()
        tool = _StructuredTool([dict(r) for r in _ROWS], _COLUMNS)
        await _dr_retriever(tool, synth).resolve(
            "list claims with amount and status",
            TENANT,
            options={"prefetchMode": "assess", "shaclBlocking": True},
            trace=TraceCollector(),
            shacl_hook=_build_shacl_hook(dr_orch, blocking=True),
        )
        # The violating row (id=1) is withheld; only the conforming row reaches synthesis.
        assert synth.structured_rows is not None
        kept_ids = {r.get("id") for r in synth.structured_rows}
        assert 1 not in kept_ids
        assert kept_ids == {2}
