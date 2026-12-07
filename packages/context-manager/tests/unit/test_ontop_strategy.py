# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for OntopStrategy."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.constants import StructuredBackend
from coa_serve.clients.base import VectorClient
from coa_serve.clients.base import VectorHit as BaseVectorHit
from coa_serve.exceptions import AccessDeniedError
from coa_serve.tier2.ontop.strategy import OntopStrategy, _is_retryable_vkg_error
from coa_serve.tier2.strategy import StrategyContext, StrategyOption, StrategyResult
from coa_serve.trace import TraceCollector


def _make_sparql_result(*, valid: bool = True, sparql: str = "SELECT ?x WHERE { ?x a :Foo }", confidence: float = 0.8):
    """Build a mock TranslationResult."""
    result = MagicMock()
    result.valid = valid
    result.sparql = sparql if valid else None
    result.confidence = confidence
    result.trace_steps = []
    return result


def _make_tier2_result(
    *,
    error: str | None = None,
    firewall_denied: bool = False,
    has_query_result: bool = True,
    executed_sql: str | None = None,
):
    """Build a mock Tier2Result from vkg_translator.resolve."""
    result = MagicMock()
    result.error = error
    # Mirror the real translator: it always records a t2.vkg.compile step
    # (success or error) in trace_steps. On a VKG error, that step is the
    # authoritative record of why translation failed.
    compile_step = MagicMock()
    compile_step.step = "t2.vkg.compile"
    compile_step.status = "error" if error else "success"
    compile_step.duration_ms = 5
    compile_step.detail = {"error": error} if error else {"dialect": "ansi"}
    result.trace_steps = [compile_step]

    fw = MagicMock()
    fw.denied = firewall_denied
    fw.reason = "policy violation" if firewall_denied else None
    result.firewall_result = fw

    # VKG result — Ontop's RAW translate output (bare table names).
    vkg = MagicMock()
    vkg.sql = "SELECT col FROM tbl"
    vkg.ontology_version = "2026-09-12T08:15:00Z"
    result.vkg_result = vkg
    # The statement the executor actually ran. ``None`` models a pipeline that never
    # reached execution; an explicit MagicMock default would make every assertion on
    # ``StrategyResult.sql`` pass vacuously.
    result.executed_sql = executed_sql

    if has_query_result and not error:
        qr = MagicMock()
        qr.rows = [{"col": "val"}]
        qr.columns = ["col"]
        qr.row_count = 1
        qr.truncated = False
        result.query_result = qr
    else:
        result.query_result = None

    return result


def _make_vkg_translator() -> AsyncMock:
    """A stand-in for the VKG translator that has no version skew kept (``known_skew`` is synchronous)."""
    translator = AsyncMock()
    translator.known_skew = MagicMock(return_value=None)
    return translator


def _make_context(*, embedding: list[float] | None = None) -> StrategyContext:
    return StrategyContext(
        embedding=embedding,
        profile={"userId": "user-1"},
        options={"maxResults": 100, "dataSourceId": "ds-1"},
        trace=TraceCollector(),
    )


@pytest.mark.unit
class TestIsRetryableVkgError:
    def test_retryable_patterns_detected(self):
        assert _is_retryable_vkg_error("Cannot translate the SPARQL fragment")
        assert _is_retryable_vkg_error("Unsupported SPARQL feature detected")
        assert _is_retryable_vkg_error("Parse error at line 5")
        assert _is_retryable_vkg_error("Nested subquery not supported")
        assert _is_retryable_vkg_error("Translation error in WHERE clause")
        assert _is_retryable_vkg_error("Unsupported expression type")
        assert _is_retryable_vkg_error("Illegal aggregate in projection")

    def test_non_retryable_errors_rejected(self):
        assert not _is_retryable_vkg_error("Connection timeout")
        assert not _is_retryable_vkg_error("500 Internal Server Error")
        assert not _is_retryable_vkg_error("Authentication failed")


@pytest.mark.unit
class TestOntopStrategyResolve:
    @pytest.fixture
    def nl_to_sparql(self):
        return AsyncMock()

    @pytest.fixture
    def vkg_translator(self):
        return _make_vkg_translator()

    @pytest.fixture
    def vector_client(self):
        # spec: a re-added count_documents probe fails loudly, not via a TypeError.
        return AsyncMock(spec=VectorClient)

    @pytest.fixture
    def strategy(self, nl_to_sparql, vkg_translator, vector_client):
        return OntopStrategy(
            nl_to_sparql=nl_to_sparql,
            vkg_translator=vkg_translator,
            vector_client=vector_client,
            oss_ontology_index="test-index",
        )

    @pytest.mark.asyncio
    async def test_success_path_returns_strategy_result_with_ontop_assembly(
        self, strategy, nl_to_sparql, vkg_translator
    ):
        nl_to_sparql.translate.return_value = _make_sparql_result()
        vkg_translator.resolve.return_value = _make_tier2_result()
        context = _make_context()

        result = await strategy.resolve("How many orders?", "ns1", context)

        assert result is not None
        assert isinstance(result, StrategyResult)
        assert result.ontop_assembly is True
        assert result.strategy_name == StrategyOption.ONTOP
        assert result.sql == "SELECT col FROM tbl"
        assert result.rows == [{"col": "val"}]
        assert result.columns == ["col"]
        assert result.confidence == 0.8
        # The VKG ontology version must reach the StrategyResult.
        assert result.ontology_version == "2026-09-12T08:15:00Z"

    @pytest.mark.asyncio
    async def test_vkg_unknown_ontology_version_is_not_reported(self, strategy, nl_to_sparql, vkg_translator):
        """``unknown`` is the VKG's missing-value sentinel, not a version."""
        nl_to_sparql.translate.return_value = _make_sparql_result()
        tier2_result = _make_tier2_result()
        tier2_result.vkg_result.ontology_version = "unknown"
        vkg_translator.resolve.return_value = tier2_result

        result = await strategy.resolve("How many orders?", "ns1", _make_context())

        assert result is not None
        assert result.ontology_version == ""

    @pytest.mark.asyncio
    async def test_reported_sql_is_the_qualified_statement_that_executed(self, strategy, nl_to_sparql, vkg_translator):
        """The reported SQL is the qualified statement that ran, not the raw translate output."""
        qualified = 'SELECT col FROM "awsdatacatalog"."sales"."tbl"'
        nl_to_sparql.translate.return_value = _make_sparql_result()
        vkg_translator.resolve.return_value = _make_tier2_result(executed_sql=qualified)

        result = await strategy.resolve("How many orders?", "ns1", _make_context())

        assert result is not None
        assert result.sql == qualified

    @pytest.mark.asyncio
    async def test_reported_sql_falls_back_to_translate_output_when_never_executed(
        self, strategy, nl_to_sparql, vkg_translator
    ):
        """A translator that returns rows without recording ``executed_sql`` (older
        shape / no qualification step) must still report SQL rather than an empty
        string — the fallback keeps the debug field populated."""
        nl_to_sparql.translate.return_value = _make_sparql_result()
        vkg_translator.resolve.return_value = _make_tier2_result(executed_sql=None)

        result = await strategy.resolve("How many orders?", "ns1", _make_context())

        assert result is not None
        assert result.sql == "SELECT col FROM tbl"

    @pytest.mark.asyncio
    async def test_sparql_translation_substeps_replayed(self, strategy, nl_to_sparql, vkg_translator):
        """The NL→SPARQL sub-steps (context/translate/validate) must be replayed
        into the outer trace so the VKG pipeline is fully visible."""
        sparql = _make_sparql_result()
        sparql.trace_steps = [
            {"step": "t2.vkg.context", "status": "success", "durationMs": 30, "detail": "12 classes"},
            {"step": "t2.vkg.translate", "status": "success", "durationMs": 200, "detail": "confidence=0.80"},
            {"step": "t2.vkg.validate", "status": "success", "durationMs": 5, "detail": "passed"},
        ]
        nl_to_sparql.translate.return_value = sparql
        vkg_translator.resolve.return_value = _make_tier2_result()
        context = _make_context()

        await strategy.resolve("How many orders?", "ns1", context)

        replayed = {s.step for s in context.trace.steps}
        assert {"t2.vkg.context", "t2.vkg.translate", "t2.vkg.validate"}.issubset(replayed)

    @pytest.mark.asyncio
    async def test_sparql_invalid_returns_none(self, strategy, nl_to_sparql, vkg_translator):
        nl_to_sparql.translate.return_value = _make_sparql_result(valid=False)
        context = _make_context()

        result = await strategy.resolve("nonsense query", "ns1", context)

        assert result is None
        vkg_translator.resolve.assert_not_called()

    @pytest.mark.asyncio
    async def test_vkg_exception_retryable_retries_and_succeeds(self, strategy, nl_to_sparql, vkg_translator):
        nl_to_sparql.translate.return_value = _make_sparql_result()

        vkg_translator.resolve.side_effect = [
            Exception("Cannot translate the SPARQL fragment"),
            _make_tier2_result(),
        ]
        nl_to_sparql.translate.side_effect = [
            _make_sparql_result(),
            _make_sparql_result(sparql="SELECT ?y WHERE { ?y a :Bar }"),
        ]
        context = _make_context()

        result = await strategy.resolve("query", "ns1", context)

        assert result is not None
        assert result.ontop_assembly is True
        assert nl_to_sparql.translate.call_count == 2

    @pytest.mark.asyncio
    async def test_vkg_exception_non_retryable_returns_none_immediately(self, strategy, nl_to_sparql, vkg_translator):
        nl_to_sparql.translate.return_value = _make_sparql_result()
        vkg_translator.resolve.side_effect = Exception("Connection timeout")
        context = _make_context()

        result = await strategy.resolve("query", "ns1", context)

        assert result is None
        assert nl_to_sparql.translate.call_count == 1

    @pytest.mark.asyncio
    async def test_vkg_result_based_error_with_vkg_keyword_triggers_retry(self, strategy, nl_to_sparql, vkg_translator):
        nl_to_sparql.translate.return_value = _make_sparql_result()

        first_result = _make_tier2_result(error="VKG translation failed: unsupported join")
        second_result = _make_tier2_result()
        vkg_translator.resolve.side_effect = [first_result, second_result]

        # Re-translation for retry also valid; its sub-steps must be replayed.
        retry_sparql = _make_sparql_result(sparql="SELECT ?z WHERE { ?z a :Baz }")
        retry_sparql.trace_steps = [
            {"step": "t2.vkg.context", "status": "success", "durationMs": 25, "detail": "retry ctx"},
            {"step": "t2.vkg.translate", "status": "success", "durationMs": 180, "detail": "confidence=0.70"},
            {"step": "t2.vkg.validate", "status": "success", "durationMs": 4, "detail": "passed"},
        ]
        nl_to_sparql.translate.side_effect = [_make_sparql_result(), retry_sparql]
        context = _make_context()

        result = await strategy.resolve("query", "ns1", context)

        assert result is not None
        assert result.ontop_assembly is True
        assert nl_to_sparql.translate.call_count == 2
        assert vkg_translator.resolve.call_count == 2
        # The first (result-based) failure must be visible as an explicit error
        # step so the retry isn't shown in the trace without its cause. It is the
        # Ontop compile step (t2.vkg.compile), distinct from the LLM translate step.
        first_fail = [s for s in context.trace.steps if s.step == "t2.vkg.compile" and s.status == "error"]
        assert first_fail, "expected a t2.vkg.compile/error step for the first attempt"
        # The retry's re-translation sub-steps are replayed into the outer trace
        # (only the retry sparql carries trace_steps in this test).
        validate_steps = [s for s in context.trace.steps if s.step == "t2.vkg.validate"]
        assert len(validate_steps) == 1, "expected the retry's validate sub-step to be replayed"

    @pytest.mark.asyncio
    async def test_a_version_skew_is_not_retried_and_the_trace_says_why(self, strategy, nl_to_sparql, vkg_translator):
        """A VKG still on the previous version compiles any SPARQL against the old
        mapping, so rewriting the SPARQL cannot help: no retry, no result, and the
        compile step names both versions so the fallback is explained."""
        nl_to_sparql.translate.return_value = _make_sparql_result()
        skewed = _make_tier2_result(error="vkg_version_skew")
        reason = "The VKG still serves v1; the ontology is v2."
        skewed.trace_steps[0].detail = {"error": "vkg_version_skew", "reason": reason}
        vkg_translator.resolve.return_value = skewed
        context = _make_context()

        result = await strategy.resolve("How many purchase orders?", "ns1", context)

        assert result is None
        assert nl_to_sparql.translate.call_count == 1
        assert vkg_translator.resolve.call_count == 1
        compile_steps = [s for s in context.trace.steps if s.step == "t2.vkg.compile"]
        assert [(s.status, s.detail["reason"]) for s in compile_steps] == [("error", reason)]
        assert not [s for s in context.trace.steps if s.step == "t2.vkg.retry"]

    @pytest.mark.asyncio
    async def test_a_kept_skew_gives_no_result_before_the_vector_search_and_the_llm(
        self, strategy, nl_to_sparql, vkg_translator, vector_client
    ):
        """While the translator keeps a skew it confirmed, every translation would be refused, so none is paid for."""
        reason = "The VKG still serves v1; the ontology is v2."
        skew = {"error": "vkg_version_skew", "reason": reason, "vkgVersion": "v1", "ontologyVersion": "v2"}
        vkg_translator.known_skew.return_value = skew
        context = _make_context(embedding=[0.1] * 10)

        result = await strategy.resolve("How many purchase orders?", "ns1", context)

        assert result is None
        vkg_translator.known_skew.assert_called_once_with("ns1")
        vector_client.search.assert_not_called()
        nl_to_sparql.translate.assert_not_called()
        vkg_translator.resolve.assert_not_called()
        (step,) = context.trace.steps
        assert (step.step, step.status, step.duration_ms, step.detail) == ("t2.vkg.compile", "error", 0, skew)
        assert step.tool_used == "ontop"

    @pytest.mark.asyncio
    async def test_retry_also_fails_surfaces_both_compile_steps(self, strategy, nl_to_sparql, vkg_translator):
        """When the retry's VKG translation also fails, BOTH compile failures
        must be visible — the first attempt's and the retry's — so the trace
        explains the whole retry loop."""
        nl_to_sparql.translate.return_value = _make_sparql_result()
        vkg_translator.resolve.side_effect = [
            _make_tier2_result(error="vkg_translation_error"),
            _make_tier2_result(error="vkg_translation_error"),
        ]
        nl_to_sparql.translate.side_effect = [
            _make_sparql_result(),
            _make_sparql_result(sparql="SELECT ?z WHERE { ?z a :Baz }"),
        ]
        context = _make_context()

        result = await strategy.resolve("query", "ns1", context)

        assert result is None
        compile_errors = [s for s in context.trace.steps if s.step == "t2.vkg.compile" and s.status == "error"]
        assert len(compile_errors) == 2, f"expected 2 compile/error steps, got {len(compile_errors)}"
        retry_failed = [s for s in context.trace.steps if s.step == "t2.vkg.retry" and s.status == "failed"]
        assert retry_failed, "expected a t2.vkg.retry/failed step"

    @pytest.mark.asyncio
    async def test_retry_retranslation_fails_validation_returns_none(self, strategy, nl_to_sparql, vkg_translator):
        nl_to_sparql.translate.return_value = _make_sparql_result()
        vkg_translator.resolve.side_effect = Exception("Cannot translate the fragment")

        nl_to_sparql.translate.side_effect = [
            _make_sparql_result(),
            _make_sparql_result(valid=False),
        ]
        context = _make_context()

        result = await strategy.resolve("query", "ns1", context)

        assert result is None

    @pytest.mark.asyncio
    async def test_vkg_exception_trace_names_the_type_not_the_backend_text(
        self, strategy, nl_to_sparql, vkg_translator
    ):
        """CWE-209: the compile step reaches the client; the VKG message (backend
        response body, internal URLs) must stay in the logs."""
        secret = "VKG returned 500: http://vkg.internal:8080/sparql/translate failed"
        nl_to_sparql.translate.return_value = _make_sparql_result()
        vkg_translator.resolve.side_effect = RuntimeError(secret)
        context = _make_context()

        assert await strategy.resolve("query", "ns1", context) is None

        compile_errors = [s for s in context.trace.steps if s.step == "t2.vkg.compile" and s.status == "error"]
        assert compile_errors and compile_errors[0].detail == {"error": "RuntimeError"}
        assert secret not in str([s.detail for s in context.trace.steps])

    @pytest.mark.asyncio
    async def test_retry_second_vkg_call_also_fails_returns_none(self, strategy, nl_to_sparql, vkg_translator):
        nl_to_sparql.translate.return_value = _make_sparql_result()

        vkg_translator.resolve.side_effect = [
            Exception("Cannot translate the SPARQL fragment"),
            Exception("Still cannot translate"),
        ]
        nl_to_sparql.translate.side_effect = [
            _make_sparql_result(),
            _make_sparql_result(sparql="SELECT ?y WHERE { ?y a :Bar }"),
        ]
        context = _make_context()

        result = await strategy.resolve("query", "ns1", context)

        assert result is None

    @pytest.mark.asyncio
    async def test_firewall_denied_raises_access_denied_error(self, strategy, nl_to_sparql, vkg_translator):
        nl_to_sparql.translate.return_value = _make_sparql_result()
        vkg_translator.resolve.return_value = _make_tier2_result(firewall_denied=True)
        context = _make_context()

        with pytest.raises(AccessDeniedError):
            await strategy.resolve("query", "ns1", context)

    @pytest.mark.asyncio
    async def test_vkg_returns_query_result_with_error_returns_none(self, strategy, nl_to_sparql, vkg_translator):
        nl_to_sparql.translate.return_value = _make_sparql_result()
        tier2 = _make_tier2_result()
        tier2.error = "execution timeout"
        context = _make_context()

        vkg_translator.resolve.return_value = tier2

        result = await strategy.resolve("query", "ns1", context)

        assert result is None


@pytest.mark.unit
class TestOntopStrategyVectorHits:
    @pytest.fixture
    def nl_to_sparql(self):
        return AsyncMock()

    @pytest.fixture
    def vkg_translator(self):
        return _make_vkg_translator()

    @pytest.fixture
    def vector_client(self):
        # spec: a re-added count_documents probe fails loudly, not via a TypeError.
        return AsyncMock(spec=VectorClient)

    @pytest.mark.asyncio
    async def test_vector_hits_returned_and_filtered(self, nl_to_sparql, vkg_translator, vector_client):
        strategy = OntopStrategy(
            nl_to_sparql=nl_to_sparql,
            vkg_translator=vkg_translator,
            vector_client=vector_client,
            oss_ontology_index="test-index",
        )

        # Classes are retrieved in their own mapped-gated search; properties and
        # metrics come from the unfiltered one (see _fetch_vector_hits).
        class_hit = BaseVectorHit(
            id="1", text="ClassA", score=0.9, metadata={"entity_type": "class", "entity_uri": "uri:A"}
        )
        vector_client.search.side_effect = [
            [class_hit],
            [
                class_hit,  # re-returned by the unfiltered pass; must not be counted twice
                BaseVectorHit(
                    id="2", text="PropB", score=0.85, metadata={"entity_type": "property", "entity_uri": "uri:B"}
                ),
                BaseVectorHit(
                    id="3", text="MetricC", score=0.8, metadata={"entity_type": "metric", "entity_uri": "uri:C"}
                ),
                BaseVectorHit(id="4", text="Unknown", score=0.7, metadata={"entity_type": "unknown"}),
            ],
        ]
        nl_to_sparql.translate.return_value = _make_sparql_result(valid=False)

        context = _make_context(embedding=[0.1] * 10)

        await strategy.resolve("query", "ns1", context)

        call_kwargs = nl_to_sparql.translate.call_args[1]
        hits = call_kwargs["vector_hits"]
        assert len(hits) == 3
        assert hits[0].type == "ontology_class"
        assert hits[1].type == "ontology_property"
        assert hits[2].type == "metric"

    # Unmapped classes have no table behind them, so class retrieval is
    # mapped-gated.

    def _strategy(self, nl_to_sparql, vkg_translator, vector_client):
        return OntopStrategy(
            nl_to_sparql=nl_to_sparql,
            vkg_translator=vkg_translator,
            vector_client=vector_client,
            oss_ontology_index="test-index",
        )

    @pytest.mark.asyncio
    async def test_class_search_is_always_mapped_gated(self, nl_to_sparql, vkg_translator, vector_client):
        """Even when the gated class search finds nothing (a namespace with no
        mapped class), there is no unfiltered class retry and no mapped-count probe."""
        vector_client.search.return_value = []
        nl_to_sparql.translate.return_value = _make_sparql_result(valid=False)

        await self._strategy(nl_to_sparql, vkg_translator, vector_client).resolve(
            "query", "ns1", _make_context(embedding=[0.1] * 10)
        )

        class_calls = [c for c in vector_client.search.call_args_list if c.kwargs.get("entity_type") == "class"]
        assert class_calls and all(c.kwargs["require_mapped"] is True for c in class_calls)

    @pytest.mark.asyncio
    async def test_class_search_excludes_graph_classes(self, nl_to_sparql, vkg_translator, vector_client):
        """Graph (RDF_SPARQL) classes are answered by the SPARQL strategy, never by Ontop."""
        vector_client.search.return_value = []
        nl_to_sparql.translate.return_value = _make_sparql_result(valid=False)

        await self._strategy(nl_to_sparql, vkg_translator, vector_client).resolve(
            "query", "ns1", _make_context(embedding=[0.1] * 10)
        )

        class_calls = [c for c in vector_client.search.call_args_list if c.kwargs.get("entity_type") == "class"]
        assert class_calls and all(c.kwargs.get("query_backend") is StructuredBackend.SQL for c in class_calls)

    @pytest.mark.asyncio
    async def test_unmapped_classes_from_the_unfiltered_pass_are_excluded(
        self, nl_to_sparql, vkg_translator, vector_client
    ):
        """The second (unfiltered) search exists for properties/metrics only — its
        classes must not slip past the gate."""
        vector_client.search.side_effect = [
            [
                BaseVectorHit(
                    id="1", text="MappedClass", score=0.9, metadata={"entity_type": "class", "entity_uri": "uri:mapped"}
                )
            ],
            [
                BaseVectorHit(
                    id="9",
                    text="UnmappedDocClass",
                    score=0.95,
                    metadata={"entity_type": "class", "entity_uri": "uri:unmapped"},
                ),
                BaseVectorHit(
                    id="2", text="PropB", score=0.8, metadata={"entity_type": "property", "entity_uri": "uri:B"}
                ),
            ],
        ]
        nl_to_sparql.translate.return_value = _make_sparql_result(valid=False)

        await self._strategy(nl_to_sparql, vkg_translator, vector_client).resolve(
            "query", "ns1", _make_context(embedding=[0.1] * 10)
        )

        hits = nl_to_sparql.translate.call_args[1]["vector_hits"]
        uris = {h.uri for h in hits}
        assert "uri:mapped" in uris
        assert "uri:unmapped" not in uris, "an unmapped class reached the NL→SPARQL context"

    @pytest.mark.asyncio
    async def test_properties_and_metrics_are_not_mapped_gated(self, nl_to_sparql, vkg_translator, vector_client):
        """Only classes carry the data_source_id stamp the gate reads."""
        vector_client.search.return_value = []
        nl_to_sparql.translate.return_value = _make_sparql_result(valid=False)

        await self._strategy(nl_to_sparql, vkg_translator, vector_client).resolve(
            "query", "ns1", _make_context(embedding=[0.1] * 10)
        )

        unfiltered = [c for c in vector_client.search.call_args_list if "entity_type" not in c.kwargs]
        assert unfiltered, "expected an unfiltered search for properties/metrics"
        for call in unfiltered:
            assert not call.kwargs.get("require_mapped")

    @pytest.mark.asyncio
    async def test_vector_search_exception_returns_none_gracefully(self, nl_to_sparql, vkg_translator, vector_client):
        strategy = OntopStrategy(
            nl_to_sparql=nl_to_sparql,
            vkg_translator=vkg_translator,
            vector_client=vector_client,
            oss_ontology_index="test-index",
        )

        vector_client.search.side_effect = Exception("OpenSearch unavailable")
        nl_to_sparql.translate.return_value = _make_sparql_result(valid=False)

        context = _make_context(embedding=[0.1] * 10)

        result = await strategy.resolve("query", "ns1", context)

        assert result is None
        nl_to_sparql.translate.assert_called_once()
        call_kwargs = nl_to_sparql.translate.call_args[1]
        assert call_kwargs["vector_hits"] is None

    @pytest.mark.asyncio
    async def test_no_vector_client_vector_hits_is_none(self, nl_to_sparql, vkg_translator):
        strategy = OntopStrategy(
            nl_to_sparql=nl_to_sparql,
            vkg_translator=vkg_translator,
            vector_client=None,
            oss_ontology_index="test-index",
        )

        nl_to_sparql.translate.return_value = _make_sparql_result()
        vkg_translator.resolve.return_value = _make_tier2_result()
        context = _make_context(embedding=[0.1] * 10)

        result = await strategy.resolve("query", "ns1", context)

        assert result is not None
        call_kwargs = nl_to_sparql.translate.call_args[1]
        assert call_kwargs["vector_hits"] is None

    @pytest.mark.asyncio
    async def test_no_embedding_skips_vector_fetch(self, nl_to_sparql, vkg_translator, vector_client):
        strategy = OntopStrategy(
            nl_to_sparql=nl_to_sparql,
            vkg_translator=vkg_translator,
            vector_client=vector_client,
            oss_ontology_index="test-index",
        )

        nl_to_sparql.translate.return_value = _make_sparql_result()
        vkg_translator.resolve.return_value = _make_tier2_result()
        context = _make_context(embedding=None)

        result = await strategy.resolve("query", "ns1", context)

        assert result is not None
        vector_client.search.assert_not_called()
        call_kwargs = nl_to_sparql.translate.call_args[1]
        assert call_kwargs["vector_hits"] is None


@pytest.mark.unit
async def test_a_retry_the_firewall_denies_is_a_denial_and_its_reason_stays_out_of_the_trace():
    from coa_serve.exceptions import AccessDeniedError

    nl_to_sparql, vkg = AsyncMock(), _make_vkg_translator()
    nl_to_sparql.translate.return_value = _make_sparql_result()
    # As the real translator returns a denial: its steps carry no reason, its error does.
    denied = _make_tier2_result(firewall_denied=True, has_query_result=False)
    denied.error = "Firewall denied: Table 'people' not allowed"
    denied.firewall_result.reason = "Table 'people' not allowed"
    vkg.resolve.side_effect = [RuntimeError("Cannot translate the SPARQL fragment"), denied]
    strategy = OntopStrategy(nl_to_sparql=nl_to_sparql, vkg_translator=vkg)
    context = _make_context()
    with pytest.raises(AccessDeniedError):
        await strategy.resolve("How many people?", "ns1", context)
    assert "people" not in str(context.trace.steps_serializable)
