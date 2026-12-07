# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Runtime validation: guardrail skip, typed Tier-3 graphs, one deadline, fail-closed skips.

Covers the serve-side behaviour that a refused answer is not validated, that
graph values keep their stored types (so clean data reports clean), that the
cap never validates a half-read instance, that the Tier-3 step stays inside one
budget, and that blocking withholds rows a skip left unverified.
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from coa_common.shacl.plugins import CompositeValidator
from coa_common.shacl.row_to_rdf import R2rmlRowToRdf
from coa_common.shacl.runtime_validator import RuntimeShaclValidator, SkipReason, ValidationOutcome
from coa_common.shacl.shape_source import S3ConstraintsTtlSource, _parse_rules
from coa_common.shacl.tier3_graph_to_rdf import Tier3GraphToRdf
from coa_serve.clients.ttl_cache import TtlLruCache
from coa_serve.models import InvokeRequest
from coa_serve.shacl.artifact_reader import S3TurtleArtifactReader
from coa_serve.tier3.knowledge_retriever import Tier3Result
from coa_serve.trace import TraceCollector

from tests.unit.test_orchestrator import _make_orchestrator
from tests.unit.test_shacl_tier3_graph import (
    ROWS,
    FakeGraphClient,
    _graph_validator,
    _orchestrator_with_graph,
    _shacl_steps,
)

pytestmark = pytest.mark.unit

EX = "https://example.org/coa/clean#"
XSD = "http://www.w3.org/2001/XMLSchema#"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"


# ── Guardrail-blocked answers are not validated ──────────────────────────


def test_guardrail_blocked_answer_skips_before_any_probe_or_fetch():
    client = FakeGraphClient(ROWS)
    validator = MagicMock()
    orch = _orchestrator_with_graph(client, validator)
    trace = TraceCollector()

    asyncio.run(
        orch._run_tier3_shacl_validation(namespace="ns", ontology_version=None, trace=trace, guardrail_blocked=True)
    )

    [step] = _shacl_steps(trace)
    assert step["detail"]["skipReason"] == "guardrail_blocked"
    validator.has_shapes.assert_not_called()
    validator.validate_graph.assert_not_called()
    assert client.last_sparql is None, "no instance is read for a blocked answer"


@pytest.mark.asyncio
@pytest.mark.parametrize("deep_reasoning", [False, True], ids=["standard", "deep-reasoning"])
async def test_both_tier3_paths_pass_the_guardrail_verdict(deep_reasoning):
    orch = _make_orchestrator(tier2_success=False)
    blocked = Tier3Result(
        synthesized_answer="I can't help with that.",
        supporting_content=(),
        graph_context=(),
        confidence=0.0,
        guardrail_blocked=True,
    )
    if deep_reasoning:
        orch._agentic_retriever = AsyncMock()
        orch._agentic_retriever.resolve.return_value = blocked
    else:
        orch._knowledge_retriever.resolve.return_value = blocked
    orch._run_tier3_shacl_validation = AsyncMock()

    options = {"mode": "deep-reasoning"} if deep_reasoning else {}
    await orch.resolve(InvokeRequest(query="q", namespace="demo", options=options))

    assert orch._run_tier3_shacl_validation.await_args.kwargs["guardrail_blocked"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("deep_reasoning", [False, True], ids=["standard", "deep-reasoning"])
@pytest.mark.parametrize(("profile", "hidden"), [({"allowedMetrics": ["m1"]}, True), ({}, False)])
async def test_both_tier3_paths_hide_the_governed_graph_for_a_metric_grant(deep_reasoning, profile, hidden):
    orch = _make_orchestrator(tier2_success=False)
    answer = Tier3Result(synthesized_answer="a", supporting_content=(), graph_context=(), confidence=0.5)
    if deep_reasoning:
        orch._agentic_retriever = AsyncMock()
        orch._agentic_retriever.resolve.return_value = answer
    else:
        orch._knowledge_retriever.resolve.return_value = answer
    orch._run_tier3_shacl_validation = AsyncMock()

    options = {"mode": "deep-reasoning"} if deep_reasoning else {}
    await orch.resolve(InvokeRequest(query="q", namespace="demo", options=options, profile=profile))

    assert orch._run_tier3_shacl_validation.await_args.kwargs["hide_governed"] is hidden


def test_contradiction_warning_logs_a_count_not_entity_names():
    orch = _orchestrator_with_graph(FakeGraphClient(ROWS), _graph_validator())
    with structlog.testing.capture_logs() as logs:
        asyncio.run(
            orch._run_tier3_shacl_validation(
                namespace="ns",
                ontology_version="v1",
                trace=TraceCollector(),
                synthesized_answer="Request TR-1002 is approved and may proceed with the distribution.",
            )
        )
    [event] = [e for e in logs if e["event"] == "tier3_answer_faithfulness_contradiction"]
    assert event["contradicting_count"] >= 1
    assert "req-TR-1002" not in repr(event)


# ── Typed values: a conforming store reports zero violations ─────────────

_CLEAN_CONSTRAINTS = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <{EX}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ex:RequestShape a sh:NodeShape ;
    sh:targetClass ex:Request ;
    sh:property [ sh:path ex:submittedOn ; sh:datatype xsd:date ; sh:minCount 1 ] ;
    sh:property [ sh:path ex:postalCode ; sh:datatype xsd:string ; sh:pattern "^[0-9]{{5}}$" ] ;
    sh:property [ sh:path ex:homepage ; sh:nodeKind sh:Literal ; sh:datatype xsd:string ] ;
    sh:property [ sh:path ex:status ; sh:in ( "open"^^xsd:string "closed"^^xsd:string ) ] ;
    sh:property [ sh:path ex:amount ; sh:minInclusive 0 ; sh:maxInclusive 100000 ] ;
    sh:property [ sh:path ex:requestId ; sh:minCount 1 ] .
"""


def _instance_bindings(i: int) -> list[dict]:
    s = {"type": "uri", "value": f"{EX}req-{i:05d}"}

    def row(p: str, o: dict) -> dict:
        return {"s": s, "p": {"type": "uri", "value": p}, "o": o}

    return [
        row(RDF_TYPE, {"type": "uri", "value": EX + "Request"}),
        row(EX + "amount", {"type": "literal", "value": str(100 + i), "datatype": XSD + "decimal"}),
        row(EX + "homepage", {"type": "literal", "value": f"https://example.org/r/{i}"}),
        row(EX + "postalCode", {"type": "literal", "value": "02139"}),
        row(EX + "requestId", {"type": "literal", "value": f"R-{i}"}),
        row(EX + "status", {"type": "literal", "value": "open" if i % 2 else "closed"}),
        row(EX + "submittedOn", {"type": "literal", "value": "2026-01-15", "datatype": XSD + "date"}),
    ]


class _BindingsClient:
    """Serves typed bindings in subject order and honours max_results (the LIMIT)."""

    def __init__(self, bindings: list[dict]):
        self._bindings = bindings
        self.max_results: int | None = None

    async def query(self, sparql, *, max_results=5000):
        return []  # graph-IRI resolve: none -> prefix filter

    async def query_bindings(self, sparql, *, max_results=5000):
        self.max_results = max_results
        return self._bindings[:max_results]


def _clean_validator() -> CompositeValidator:
    constraints = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: _CLEAN_CONSTRAINTS), object(), name="shacl_constraints"
    )
    rules = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: "", parser=_parse_rules), object(), name="shacl_rules", advanced=True
    )
    return CompositeValidator([constraints, rules])


@pytest.mark.parametrize("instances", [10, 1000])
def test_a_conforming_store_reports_zero_violations_and_a_consistent_verdict(instances):
    bindings = [b for i in range(instances) for b in _instance_bindings(i)]
    orch = _orchestrator_with_graph(_BindingsClient(bindings), _clean_validator())
    orch._shacl_max_graph_triples = len(bindings)
    trace = TraceCollector()

    asyncio.run(
        orch._run_tier3_shacl_validation(
            namespace="ns",
            ontology_version="v1",
            trace=trace,
            synthesized_answer="Request R-1 is approved.",
        )
    )

    [step] = _shacl_steps(trace)
    detail = step["detail"]
    assert "skipReason" not in detail, detail
    assert detail["violationCount"] == 0, detail.get("violationsByGroup")
    assert detail["constraintsChecked"] > 0
    assert detail["answerFaithfulness"]["verdict"] == "consistent"
    assert detail["truncated"] is False
    assert detail["graphSubjectCount"] == instances


def test_a_string_is_one_of_matches_a_plain_literal():
    adapter = Tier3GraphToRdf(_BindingsClient(_instance_bindings(1)))
    g = asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    out = _clean_validator().validate_graph(g, "ns", "v1")
    assert not out.skipped and out.warnings == []


def test_terms_keep_their_stored_types():
    from rdflib import Literal, URIRef
    from rdflib.namespace import XSD as XSD_NS

    adapter = Tier3GraphToRdf(_BindingsClient(_instance_bindings(3)))
    g = asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    s = URIRef(f"{EX}req-00003")
    assert (s, URIRef(EX + "postalCode"), Literal("02139", datatype=XSD_NS.string)) in g
    assert (s, URIRef(EX + "submittedOn"), Literal("2026-01-15", datatype=XSD_NS.date)) in g
    assert (s, URIRef(EX + "homepage"), Literal("https://example.org/r/3", datatype=XSD_NS.string)) in g


def test_the_cap_never_leaves_a_half_read_instance():
    bindings = [b for i in range(3) for b in _instance_bindings(i)]  # 7 triples each
    cap = 7 * 2 + 3  # ends three triples into the third instance
    client = _BindingsClient(bindings)
    adapter = Tier3GraphToRdf(client, max_triples=cap)

    g = asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))

    assert client.max_results == cap + 1
    assert adapter.truncated is True
    assert adapter.subject_count == 2, "the cut instance is dropped whole"
    out = _clean_validator().validate_graph(g, "ns", "v1")
    assert out.warnings == [], "no instance is flagged for properties past the cap"


def test_a_namespace_under_the_cap_is_not_truncated():
    bindings = _instance_bindings(0)
    adapter = Tier3GraphToRdf(_BindingsClient(bindings), max_triples=len(bindings))
    asyncio.run(adapter.build_graph("ns", "https://ontology-workbench.local/ns/"))
    assert adapter.truncated is False and adapter.subject_count == 1


# ── One budget for the whole Tier-3 step ────────────────────────────────


class _BlockedProbeValidator:
    """has_shapes blocks (an uncached S3 read) until released; validate_graph is never reached."""

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.validated = False

    def has_shapes(self, namespace, version):
        self.started.set()
        self.release.wait(10)
        return True

    def validate_graph(self, data_graph, namespace, version):
        self.validated = True
        return ValidationOutcome(skipped=False, warnings=[])


def test_the_shapes_probe_runs_off_the_event_loop_inside_the_budget():
    validator = _BlockedProbeValidator()
    orch = _orchestrator_with_graph(FakeGraphClient(ROWS), validator)
    orch._shacl_timeout_s = 1
    trace = TraceCollector()

    async def run_alongside() -> bool:
        # A coroutine scheduled next to the step finishes while the probe blocks,
        # so the probe is not on the event loop.
        async def other_work():
            await asyncio.to_thread(validator.started.wait, 10)

        other = asyncio.create_task(other_work())
        await orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace)
        return other.done()

    try:
        assert asyncio.run(run_alongside()) is True
    finally:
        validator.release.set()
    assert _shacl_steps(trace)[0]["detail"]["skipReason"] == "validator_timeout"
    assert validator.validated is False, "the step stopped at the budget"


class _Clock:
    """Stands in for the orchestrator's monotonic clock; tests move it forward."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class _BuildUsesMostOfTheBudget(FakeGraphClient):
    def __init__(self, rows, clock: _Clock):
        super().__init__(rows)
        self._clock = clock

    async def query_bindings(self, sparql, *, max_results=5000):
        self._clock.now += 0.9  # the build takes 0.9 s of the 1 s budget
        return await super().query_bindings(sparql, max_results=max_results)


def test_graph_build_and_validation_share_one_deadline(monkeypatch):
    """The validate stage gets only what the build stage left of the one budget:
    after a 0.9 s build, 0.1 s is too little to start validating."""
    from coa_serve import orchestrator as orch_mod

    clock = _Clock()
    monkeypatch.setattr(orch_mod.time, "monotonic", clock)
    validator = MagicMock()
    validator.has_shapes.return_value = True
    orch = _orchestrator_with_graph(_BuildUsesMostOfTheBudget(ROWS, clock), validator)
    orch._shacl_timeout_s = 1
    trace = TraceCollector()
    asyncio.run(orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace))
    assert _shacl_steps(trace)[0]["detail"]["skipReason"] == "validator_timeout"
    validator.validate_graph.assert_not_called()


# ── Partial outcomes ─────────────────────────────────────────────────────


def test_tier3_step_is_partial_when_one_plugin_errored():
    class _Errors:
        def has_shapes(self, namespace, version):
            return True

        def validate_graph(self, data_graph, namespace, version):
            from coa_common.shacl.plugins import merge_outcomes

            return merge_outcomes(
                [
                    ("shacl_constraints", ValidationOutcome(skipped=False, warnings=[], constraints_checked=2)),
                    ("shacl_rules", ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)),
                ]
            )

    orch = _orchestrator_with_graph(FakeGraphClient(ROWS), _Errors())
    trace = TraceCollector()
    asyncio.run(orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace))
    [step] = _shacl_steps(trace)
    assert step["status"] == "partial"
    assert step["detail"]["partialError"] == "validator_error"


def test_merged_outcome_status_is_partial_when_a_plugin_errored():
    from coa_common.shacl.plugins import merge_outcomes

    merged = merge_outcomes(
        [
            ("a", ValidationOutcome(skipped=False, warnings=[])),
            ("b", ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR)),
        ]
    )
    assert merged.status == "partial"
    clean = merge_outcomes([("a", ValidationOutcome(skipped=False, warnings=[]))])
    assert clean.status == "success"


# ── Timeout: 3 s by default, clamped to the request deadline ─────────────


def test_default_shacl_timeout_is_three_seconds(monkeypatch):
    from coa_serve.config import load_config

    monkeypatch.delenv("SHACL_TIMEOUT_S", raising=False)
    assert load_config().shacl_timeout_s == 3


@pytest.mark.asyncio
async def test_row_validation_is_clamped_to_the_request_deadline():
    """The configured bound is 60 s, the request has ~1.2 s left: validation must
    give up near the deadline rather than at the configured bound."""
    from coa_serve.deadline import Deadline
    from coa_serve.orchestrator import Orchestrator

    release = threading.Event()

    def slow_validate(**_kwargs):
        release.wait(10)  # held until the test is done; only the deadline can end the wait
        return ValidationOutcome(skipped=False, warnings=[])

    val = MagicMock()
    val.validate.side_effect = slow_validate
    orch = Orchestrator(
        metric_resolver=MagicMock(),
        knowledge_retriever=MagicMock(),
        structured_query_tier=MagicMock(),
        shacl_validator=val,
        shacl_timeout_s=60,
    )
    try:
        # With the 60 s bound this would wait for the release; the 1.2 s deadline
        # ends it first.
        outcome = await asyncio.wait_for(
            orch._run_shacl_validation(
                rows=[{"amount": 1}],
                columns=["amount"],
                namespace="ns",
                ontology_version=None,
                trace=MagicMock(),
                deadline=Deadline(budget_s=1.2),
            ),
            timeout=8,
        )
    finally:
        release.set()
    assert outcome.skip_reason is SkipReason.VALIDATOR_TIMEOUT


# ── S3 read errors are validator errors, never "no rules" ────────────────


class _ClientError(Exception):
    def __init__(self, code: str, status: int):
        super().__init__(code)
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


def _reader_raising(exc: Exception) -> S3TurtleArtifactReader:
    s3 = MagicMock()
    s3.get_object.side_effect = exc
    return S3TurtleArtifactReader(bucket="b", region="us-east-1", s3_client=s3)


@pytest.mark.parametrize(
    "exc",
    [_ClientError("AccessDenied", 403), _ClientError("SlowDown", 503), _ClientError("ThrottlingException", 400)],
    ids=["access-denied", "slow-down", "throttling"],
)
def test_an_s3_read_error_is_a_validator_error_and_not_cached(exc):
    reader = _reader_raising(exc)
    source = S3ConstraintsTtlSource(reader.shacl_reader())
    first = source.load("ns", "latest")
    assert first.load_error is True
    source.load("ns", "latest")
    assert reader._s3.get_object.call_count == 2, "a read failure is never cached"


def test_a_missing_artifact_still_means_no_rules():
    reader = _reader_raising(_ClientError("NoSuchKey", 404))
    out = S3ConstraintsTtlSource(reader.shacl_reader()).load("ns", "latest")
    assert out.load_error is False and out.is_empty


def test_an_r2rml_read_error_is_a_validator_error():
    reader = _reader_raising(_ClientError("AccessDenied", 403))
    shapes = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix ex: <http://ex.org/o#> .\n"
        "ex:S a sh:NodeShape ; sh:targetClass ex:C ; sh:property [ sh:path ex:p ; sh:minCount 1 ] .\n"
    )
    validator = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: shapes),
        R2rmlRowToRdf(reader.r2rml_reader(), TtlLruCache(ttl_s=900, max_size=8)),
    )
    out = validator.validate([{"p": 1}], ["p"], "ns", "latest")
    assert out.skip_reason is SkipReason.VALIDATOR_ERROR


# ── Under blocking, skips that left rows unverified withhold them ────────


@pytest.mark.parametrize(
    "reason", [SkipReason.ROW_CAP, SkipReason.WORK_CAP, SkipReason.DR_VALIDATION_DISABLED], ids=lambda r: r.value
)
def test_blocking_withholds_rows_a_skip_left_unverified(reason):
    from coa_serve.orchestrator import Orchestrator

    orch = Orchestrator(metric_resolver=MagicMock(), knowledge_retriever=MagicMock(), structured_query_tier=MagicMock())
    trace = MagicMock()
    kept = orch._apply_shacl_blocking(
        [{"id": 1}, {"id": 2}], ValidationOutcome.skip(reason), namespace="d", trace=trace
    )
    assert kept == []
    assert trace.record.call_args.kwargs["detail"]["skipReason"] == reason.value


def test_graph_validation_switch_does_not_withhold():
    from coa_serve.orchestrator import Orchestrator

    orch = Orchestrator(metric_resolver=MagicMock(), knowledge_retriever=MagicMock(), structured_query_tier=MagicMock())
    rows = [{"id": 1}]
    outcome = ValidationOutcome.skip(SkipReason.GRAPH_VALIDATION_DISABLED)
    assert orch._apply_shacl_blocking(rows, outcome, namespace="d", trace=MagicMock()) is rows


# ── Numeric "is one of" is enforced at serve ────────────────────────────

_NUM_NS = "http://ex.org/o#"
# What the constraints compiler emits for a numeric enum (values 1 and 2): a
# property-level SPARQL check comparing in value space.
_NUMERIC_ENUM_SELECT = (
    f"SELECT $this ?value WHERE {{ $this <{_NUM_NS}orders_qty> ?value . FILTER(?value != 1 && ?value != 2) }}"
)
_NUMERIC_ENUM_SHAPES = f"""
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <{_NUM_NS}> .
ind:OrderShape a sh:NodeShape ;
    sh:targetClass ind:Order ;
    sh:property [ sh:name "qty" ; sh:path ind:orders_qty ;
        sh:sparql [ sh:message "qty is not one of the allowed values" ; sh:select "{_NUMERIC_ENUM_SELECT}" ] ] .
"""
_NUMERIC_ENUM_R2RML = f"""
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <{_NUM_NS}> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
ind:TM a rr:TriplesMap ;
  rr:subjectMap [ rr:template "{_NUM_NS}orders/{{\\"id\\"}}" ; rr:class ind:Order ] ;
  rr:predicateObjectMap [ rr:predicate ind:orders_qty ;
      rr:objectMap [ rr:column "qty" ; rr:datatype xsd:decimal ] ] .
"""


def test_numeric_is_one_of_is_enforced_in_value_space_at_serve():
    validator = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: _NUMERIC_ENUM_SHAPES),
        R2rmlRowToRdf(lambda ns, ver: _NUMERIC_ENUM_R2RML, TtlLruCache(ttl_s=900, max_size=8)),
    )
    rows = [{"qty": "2"}, {"qty": "2.0"}, {"qty": "2.00"}, {"qty": "1"}, {"qty": "3"}]
    out = validator.validate(rows, ["qty"], "ns", "latest")
    assert not out.skipped, out
    assert {w.row for w in out.warnings} == {4}, "only 3 is outside {1, 2}"


@pytest.mark.asyncio
async def test_deep_reasoning_withholds_rows_under_blocking_when_its_row_check_is_off():
    """With the Deep Reasoning row check switched off, a blocking request still
    never receives rows nobody checked: the hook withholds them."""
    orch = _make_orchestrator(tier2_success=False)
    orch._shacl_validator = MagicMock()
    orch._shacl_dr_validation_enabled = False
    orch._agentic_retriever = AsyncMock()
    orch._agentic_retriever.resolve.return_value = Tier3Result(
        synthesized_answer="a", supporting_content=(), graph_context=(), confidence=0.5
    )
    orch._run_tier3_shacl_validation = AsyncMock()

    await orch.resolve(
        InvokeRequest(query="q", namespace="demo", options={"mode": "deep-reasoning", "shaclBlocking": True})
    )

    hook = orch._agentic_retriever.resolve.await_args.kwargs["shacl_hook"]
    assert hook is not None
    trace = TraceCollector()
    kept = await hook([{"id": 1}, {"id": 2}], ["id"], "latest", trace)
    assert kept == []
    [blocking] = [s for s in trace.steps_serializable if s.get("step") == "shacl_blocking"]
    assert blocking["detail"]["skipReason"] == "dr_validation_disabled"
    orch._shacl_validator.validate.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("blocking", "expected"), [(True, []), (False, None)])
async def test_deep_reasoning_hook_error_withholds_rows_only_under_blocking(blocking, expected):
    """An unexpected error in the row check must not pass the rows on unchecked under blocking."""
    orch = _make_orchestrator(tier2_success=False)
    orch._shacl_validator = MagicMock()
    orch._agentic_retriever = AsyncMock()
    orch._agentic_retriever.resolve.return_value = Tier3Result(
        synthesized_answer="a", supporting_content=(), graph_context=(), confidence=0.5
    )
    orch._run_tier3_shacl_validation = AsyncMock()
    options = {"mode": "deep-reasoning", "shaclBlocking": blocking}
    await orch.resolve(InvokeRequest(query="q", namespace="demo", options=options))

    hook = orch._agentic_retriever.resolve.await_args.kwargs["shacl_hook"]
    orch._run_shacl_validation = AsyncMock(side_effect=RuntimeError("boom"))
    trace = TraceCollector()
    assert await hook([{"id": 1}, {"id": 2}], ["id"], "latest", trace) == expected
    blocking_steps = [s for s in trace.steps_serializable if s.get("step") == "shacl_blocking"]
    assert [s["detail"]["skipReason"] for s in blocking_steps] == (["validator_error"] if blocking else [])


@pytest.mark.asyncio
async def test_deep_reasoning_without_blocking_keeps_rows_when_its_row_check_is_off():
    orch = _make_orchestrator(tier2_success=False)
    orch._shacl_validator = MagicMock()
    orch._shacl_dr_validation_enabled = False
    orch._agentic_retriever = AsyncMock()
    orch._agentic_retriever.resolve.return_value = Tier3Result(
        synthesized_answer="a", supporting_content=(), graph_context=(), confidence=0.5
    )
    orch._run_tier3_shacl_validation = AsyncMock()
    await orch.resolve(InvokeRequest(query="q", namespace="demo", options={"mode": "deep-reasoning"}))
    assert orch._agentic_retriever.resolve.await_args.kwargs["shacl_hook"] is None


_JOIN_SHAPES = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <http://ex.org/o#> .
ind:CustomerShape a sh:NodeShape ; sh:targetClass ind:Customer ;
    sh:property [ sh:path ind:cust_name ; sh:minCount 1 ] ;
    sh:property [ sh:path ind:cust_tier ; sh:minCount 1 ] .
"""
_JOIN_R2RML = """
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix ind: <http://ex.org/o#> .
ind:TM_Claims a rr:TriplesMap ;
  rr:subjectMap [ rr:template "http://ex.org/o#claims/{id}" ; rr:class ind:Claim ] ;
  rr:predicateObjectMap [ rr:predicate ind:claims_amount ; rr:objectMap [ rr:column "claims_amount" ] ] .
ind:TM_Customer a rr:TriplesMap ;
  rr:subjectMap [ rr:template "http://ex.org/o#customers/{id}" ; rr:class ind:Customer ] ;
  rr:predicateObjectMap [ rr:predicate ind:cust_name ; rr:objectMap [ rr:column "cust_name" ] ] ;
  rr:predicateObjectMap [ rr:predicate ind:cust_tier ; rr:objectMap [ rr:column "cust_tier" ] ] .
"""


def test_an_unmatched_join_side_is_not_flagged_but_a_missing_value_is():
    validator = RuntimeShaclValidator(
        S3ConstraintsTtlSource(lambda ns, ver: _JOIN_SHAPES),
        R2rmlRowToRdf(lambda ns, ver: _JOIN_R2RML, TtlLruCache(ttl_s=900, max_size=8)),
    )
    rows = [
        {"claims_amount": 10, "cust_name": None, "cust_tier": None},  # no customer matched
        {"claims_amount": 20, "cust_name": "Ada", "cust_tier": None},  # customer missing a tier
    ]
    out = validator.validate(rows, ["claims_amount", "cust_name", "cust_tier"], "ns", "latest")
    assert {w.row for w in out.warnings} == {1}


@pytest.mark.asyncio
async def test_deep_reasoning_keeps_rows_under_blocking_when_the_namespace_has_no_rules():
    """With the row check off and no published rules, there is nothing to withhold for."""
    orch = _make_orchestrator(tier2_success=False)
    orch._shacl_validator = MagicMock()
    orch._shacl_validator.has_shapes.return_value = False
    orch._shacl_dr_validation_enabled = False
    orch._agentic_retriever = AsyncMock()
    orch._agentic_retriever.resolve.return_value = Tier3Result(
        synthesized_answer="a", supporting_content=(), graph_context=(), confidence=0.5
    )
    orch._run_tier3_shacl_validation = AsyncMock()

    response = await orch.resolve(
        InvokeRequest(query="q", namespace="demo", options={"mode": "deep-reasoning", "shaclBlocking": True})
    )

    assert orch._agentic_retriever.resolve.await_args.kwargs["shacl_hook"] is None
    reasons = [s.detail.get("skipReason") for s in response.result.trace if s.step == "shacl_validate"]
    assert "no_shapes" in reasons
    assert "dr_validation_disabled" not in reasons


@pytest.mark.asyncio
async def test_a_result_over_the_row_cap_is_not_withheld_when_the_namespace_has_no_rules():
    orch = _make_orchestrator(tier2_success=False)
    orch._shacl_validator = MagicMock()
    orch._shacl_validator.has_shapes.return_value = False
    orch._shacl_max_validation_rows = 1
    outcome = await orch._run_shacl_validation(
        rows=[{"id": 1}, {"id": 2}], columns=["id"], namespace="demo", ontology_version=None, trace=TraceCollector()
    )
    assert outcome.skip_reason is SkipReason.NO_SHAPES
    assert orch._apply_shacl_blocking([{"id": 1}, {"id": 2}], outcome, namespace="demo", trace=MagicMock()) == [
        {"id": 1},
        {"id": 2},
    ]
    orch._shacl_validator.has_shapes.return_value = True
    outcome = await orch._run_shacl_validation(
        rows=[{"id": 1}, {"id": 2}], columns=["id"], namespace="demo", ontology_version=None, trace=TraceCollector()
    )
    assert outcome.skip_reason is SkipReason.ROW_CAP
