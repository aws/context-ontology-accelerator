# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for lexical baseline retriever and KnowledgeRetriever integration."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_serve.lexical.baseline_retriever import (
    BaselineLexicalRetriever,
    BaselineResult,
)
from coa_serve.lexical.strategies import (
    _PRESERVED_RESULT_SCORE_METADATA_KEY,
    DEFAULT_SPEC,
    STRATEGY_REGISTRY,
    RetrieverStrategy,
    _score_preserving_processors,
)
from coa_serve.tier3.knowledge_retriever import KnowledgeRetriever
from coa_serve.tier3.vector_retriever import ChunkResult


@pytest.fixture(autouse=True)
def _dedicated_toolkit_session(monkeypatch):
    from coa_serve.lexical import baseline_retriever as baseline

    monkeypatch.setenv("COA_BEDROCK_ROLE_ARN", "arn:aws:iam::111122223333:role/serve-bedrock")
    monkeypatch.setattr(baseline, "_graphrag_configured", False)
    with patch.object(baseline, "bedrock_session", return_value=MagicMock()):
        yield


def _make_baseline_result(chunks=None, entities=None):
    from .lexical_helpers import make_baseline_result

    return make_baseline_result(chunks=chunks, entities=entities)


def _make_synthesizer():
    from .lexical_helpers import make_synthesizer

    return make_synthesizer(
        answer="Apple's revenue was $83 billion in Q3 2022.",
        confidence=0.85,
        duration_ms=500,
    )


@pytest.mark.unit
class TestBaselineLexicalRetrieverInit:
    def test_tenant_id_derived_per_request(self):
        """tenant_id is derived from namespace at retrieval time, not at init."""
        from coa_common.constants import to_graphrag_tenant_id

        # to_graphrag_tenant_id strips hyphens and truncates to 25 chars
        assert to_graphrag_tenant_id("550e8400-e29b-41d4-a716-446655440000") == "550e8400e29b41d4a71644665"

    def test_get_engine_calls_factories_with_correct_uris(self):
        retriever = BaselineLexicalRetriever(
            graph_store_uri="neptune-graph://g-mytest",
            vector_store_uri="aoss://https://mytest.aoss.amazonaws.com",
        )

        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory") as mock_gsf,
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory") as mock_vsf,
            patch("graphrag_toolkit.lexical_graph.LexicalGraphQueryEngine"),
        ):
            retriever._get_engine("550e8400-e29b-41d4-a716-446655440000", DEFAULT_SPEC)

            mock_gsf.for_graph_store.assert_called_once_with("neptune-graph://g-mytest")
            # index_names must include "topic": TopicBeamSearch seeds from
            # get_index("topic") and gets a DummyVectorIndex without it.
            mock_vsf.for_vector_store.assert_called_once()
            v_args, v_kwargs = mock_vsf.for_vector_store.call_args
            assert v_args[0] == "aoss://https://mytest.aoss.amazonaws.com"
            assert "topic" in v_kwargs["index_names"]
            assert "chunk" in v_kwargs["index_names"]
            # And must NOT name an index kg-build does not write. The toolkit reads a
            # missing index as its cue to CREATE one, which AOSS NEXTGEN rejects
            # ("Field parameter 'engine' is not supported"); the error is swallowed and
            # the broken handle surfaced as topic_beam returning 1 node / confidence 0.0.
            # Mirrors kg-build's EMBEDDING_INDEXES default (chunk,topic).
            assert "statement" not in v_kwargs["index_names"]


@pytest.mark.unit
class TestBaselineLexicalRetrieverRetrieve:
    async def test_returns_baseline_result_on_success(self):
        retriever = BaselineLexicalRetriever(
            graph_store_uri="neptune-graph://g-test",
            vector_store_uri="aoss://https://test.aoss.amazonaws.com",
        )

        # Mock the sync retrieve to return fake nodes shaped like real toolkit
        # output: nested ``source`` (Source.sourceId) + ``entity_contexts``
        # (EntityContexts.contexts[].entities[].entity).
        mock_node = MagicMock()
        mock_node.node_id = "node-1"
        mock_node.text = "Apple revenue was $83B"
        mock_node.score = 0.9
        mock_node.metadata = {
            "source": {
                "sourceId": "aws:tenant:source:document-42",
                "metadata": {
                    "year": "2022",
                    "source_s3_key": "tenant/raw/source/AAPL-2022-Q3.pdf",
                    "filename": "AAPL-2022-Q3.md",
                },
            },
            "entity_contexts": {
                "contexts": [
                    {
                        "entities": [
                            {
                                "entity": {
                                    "entityId": "ent-apple",
                                    "value": "Apple Inc.",
                                    "classification": "Company",
                                },
                                "score": 0.95,
                            }
                        ]
                    }
                ],
                "keywords": ["revenue"],
            },
        }

        with patch.object(retriever, "_retrieve_sync", return_value=[mock_node]):
            result = await retriever.retrieve("What is Apple revenue?", "550e8400-e29b-41d4-a716-446655440000")

        assert isinstance(result, BaselineResult)
        assert len(result.chunks) == 1
        assert result.chunks[0].text == "Apple revenue was $83B"
        assert result.chunks[0].relevance_score == 0.9
        assert result.chunks[0].source_doc == "aws:tenant:source:document-42"
        assert result.chunks[0].source_doc_name == "AAPL-2022-Q3.pdf"
        assert len(result.entities) == 1
        assert result.entities[0].uri == "ent-apple"
        assert result.entities[0].label == "Apple Inc."
        assert result.entities[0].type == "Company"
        assert result.trace_steps[0]["status"] == "success"

    async def test_timeout_degrades_to_empty(self):
        """A retrieval that exceeds ``timeout_s``
        degrades to an empty ``BaselineResult`` with an error trace step and does
        NOT raise — so Tier 3 resolution can continue gracefully."""
        import threading

        retriever = BaselineLexicalRetriever(
            graph_store_uri="neptune-graph://g-test",
            vector_store_uri="aoss://https://test.aoss.amazonaws.com",
            timeout_s=0.01,  # very short timeout
        )

        # The synchronous toolkit call runs on the dedicated executor and cannot
        # be cancelled; it outlives the (tiny) timeout, so ``asyncio.wait_for``
        # raises ``TimeoutError`` internally, which ``retrieve`` must absorb.
        release = threading.Event()

        def slow_sync(*_args):
            release.wait(timeout=10)
            return []

        with patch.object(retriever, "_retrieve_sync", side_effect=slow_sync):
            result = await retriever.retrieve("test query", "550e8400-e29b-41d4-a716-446655440000")
        release.set()

        # Degraded result: empty, no raise.
        assert isinstance(result, BaselineResult)
        assert result.chunks == ()
        assert result.entities == ()
        # A single error trace step attributing the timeout.
        assert len(result.trace_steps) == 1
        step = result.trace_steps[0]
        assert step["step"] == "lexical_baseline_retrieve"
        assert step["status"] == "error"
        assert "TimeoutError" in step["detail"]

    async def test_concurrency_bounded_by_dedicated_executor(self):
        """Concurrent retrievals are bounded by the
        retriever's own ``ThreadPoolExecutor`` (``_LEXICAL_MAX_WORKERS``) and run
        on its named threads — excess calls queue rather than spawning unbounded
        workers or starving asyncio's shared default ``to_thread`` pool."""
        import asyncio
        import threading
        from concurrent.futures import ThreadPoolExecutor

        from coa_serve.lexical.baseline_retriever import _LEXICAL_MAX_WORKERS

        retriever = BaselineLexicalRetriever(
            graph_store_uri="neptune-graph://g-test",
            vector_store_uri="aoss://https://test.aoss.amazonaws.com",
            timeout_s=30.0,  # generous: we are testing queuing, not timeout
        )

        # The retriever owns a dedicated, bounded pool — not the shared default.
        assert isinstance(retriever._executor, ThreadPoolExecutor)
        assert retriever._executor._max_workers == _LEXICAL_MAX_WORKERS

        lock = threading.Lock()
        release = threading.Event()
        current = 0
        max_observed = 0
        thread_names: set[str] = set()

        def blocking_sync(*_args):
            nonlocal current, max_observed
            with lock:
                current += 1
                max_observed = max(max_observed, current)
                thread_names.add(threading.current_thread().name)
            # Hold the worker until the test releases it, forcing saturation.
            release.wait(timeout=10)
            with lock:
                current -= 1
            return []

        # Launch more concurrent calls than the pool has workers.
        n = _LEXICAL_MAX_WORKERS + 3
        with patch.object(retriever, "_retrieve_sync", side_effect=blocking_sync):
            tasks = [asyncio.create_task(retriever.retrieve("q", "ns")) for _ in range(n)]

            async def _saturated():
                while max_observed < _LEXICAL_MAX_WORKERS:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(_saturated(), timeout=10)
            with lock:
                observed_while_saturated = max_observed
            # Let every queued/running worker finish.
            release.set()
            results = await asyncio.gather(*tasks)

        # Concurrency never exceeded the dedicated pool size, even though we
        # submitted more calls than workers (the excess queued).
        assert observed_while_saturated == _LEXICAL_MAX_WORKERS
        # All work ran on the retriever's own named threads, not the default pool.
        assert thread_names
        assert all(name.startswith("lexical-retr") for name in thread_names)
        # Every call still resolved (to an empty, successful result) once released.
        assert len(results) == n
        assert all(isinstance(r, BaselineResult) for r in results)

    async def test_returns_empty_on_error(self):
        retriever = BaselineLexicalRetriever(
            graph_store_uri="neptune-graph://g-test",
            vector_store_uri="aoss://https://test.aoss.amazonaws.com",
        )

        with patch.object(retriever, "_retrieve_sync", side_effect=RuntimeError("connection failed")):
            result = await retriever.retrieve("test query", "550e8400-e29b-41d4-a716-446655440000")

        assert len(result.chunks) == 0
        assert result.trace_steps[0]["status"] == "error"
        assert "RuntimeError" in result.trace_steps[0]["detail"]


@pytest.mark.unit
class TestConnectionRetry:
    """Transient Neptune connection drops are retried on the (idempotent) read path;
    non-transient errors are not (the toolkit itself does not retry — total_max_attempts=1)."""

    def _retriever(self):
        return BaselineLexicalRetriever(
            graph_store_uri="neptune-graph://g-test",
            vector_store_uri="aoss://https://test.aoss.amazonaws.com",
        )

    def test_retries_connection_closed_then_succeeds(self):
        retriever = self._retriever()
        calls = {"n": 0}

        class _Engine:
            def retrieve(self, query):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise RuntimeError(
                        "Connection was closed before we received a valid response from endpoint URL: "
                        "https://neptune:8182/opencypher"
                    )
                return ["ok-node"]

        with (
            patch.object(retriever, "_get_engine", return_value=_Engine()),
            patch("time.sleep"),  # don't actually sleep in the test
        ):
            result = retriever._retrieve_sync("q", "ns", DEFAULT_SPEC)

        assert result == ["ok-node"]
        assert calls["n"] == 3  # two transient failures retried, third succeeded

    def test_retries_ssl_unexpected_eof_then_succeeds(self):
        """A dropped TLS socket mid-read (``SSL: UNEXPECTED_EOF_WHILE_READING``) is a
        transient Neptune connection drop and is retried on an idempotent read.
        """
        retriever = self._retriever()
        calls = {"n": 0}

        class _Engine:
            def retrieve(self, query):
                calls["n"] += 1
                if calls["n"] < 2:
                    raise RuntimeError(
                        "SSL validation failed for "
                        "https://neptune:8182/opencypher [SSL: UNEXPECTED_EOF_WHILE_READING] "
                        "unexpected eof while reading (_ssl.c:2580)"
                    )
                return ["ok-node"]

        with (
            patch.object(retriever, "_get_engine", return_value=_Engine()),
            patch("time.sleep"),
        ):
            result = retriever._retrieve_sync("q", "ns", DEFAULT_SPEC)

        assert result == ["ok-node"]
        assert calls["n"] == 2  # one transient SSL-EOF failure retried, second succeeded

    def test_retries_opensearch_search_connection_drop_then_succeeds(self):
        """A stale-pooled-connection drop on the toolkit's vector-store (_search)
        read surfaces as an opensearch-py ConnectionError over urllib3 — NOT a
        GraphQueryError — and must be retried on the (idempotent) read path, just
        like the Neptune openCypher drops. Regression guard for the benchmark
        document questions whose lexical retrieval zeroed out when a reused AOSS
        keep-alive socket dropped on first use."""
        retriever = self._retriever()
        calls = {"n": 0}

        class _Engine:
            def retrieve(self, query):
                calls["n"] += 1
                if calls["n"] < 2:
                    raise RuntimeError(
                        "ConnectionError(('Connection aborted.', "
                        "RemoteDisconnected('Remote end closed connection without response'))) "
                        "caused by: ProtocolError('Connection aborted.', ...)"
                    )
                return ["ok-node"]

        with (
            patch.object(retriever, "_get_engine", return_value=_Engine()),
            patch("time.sleep"),
        ):
            result = retriever._retrieve_sync("q", "ns", DEFAULT_SPEC)

        assert result == ["ok-node"]
        assert calls["n"] == 2

    def test_retries_connection_reset_then_succeeds(self):
        """ECONNRESET on a reused socket ("Connection reset by peer") is a transient
        drop and is retried on an idempotent read."""
        retriever = self._retriever()
        calls = {"n": 0}

        class _Engine:
            def retrieve(self, query):
                calls["n"] += 1
                if calls["n"] < 2:
                    raise RuntimeError("('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))")
                return ["ok-node"]

        with (
            patch.object(retriever, "_get_engine", return_value=_Engine()),
            patch("time.sleep"),
        ):
            result = retriever._retrieve_sync("q", "ns", DEFAULT_SPEC)

        assert result == ["ok-node"]
        assert calls["n"] == 2

    def test_persistent_ssl_validation_failure_not_retried(self):
        """A generic ``SSL validation failed`` (e.g. a real cert misconfiguration)
        without the ``UNEXPECTED_EOF_WHILE_READING`` marker is NOT a transient drop
        and must propagate on the first occurrence rather than being retried."""
        retriever = self._retriever()
        calls = {"n": 0}

        class _Engine:
            def retrieve(self, query):
                calls["n"] += 1
                raise RuntimeError(
                    "SSL validation failed for https://neptune:8182/opencypher "
                    "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"
                )

        with (
            patch.object(retriever, "_get_engine", return_value=_Engine()),
            patch("time.sleep"),
            pytest.raises(RuntimeError, match="CERTIFICATE_VERIFY_FAILED"),
        ):
            retriever._retrieve_sync("q", "ns", DEFAULT_SPEC)

        assert calls["n"] == 1  # not retried

    def test_exhausts_retries_then_raises(self):
        retriever = self._retriever()

        class _Engine:
            def retrieve(self, query):
                raise RuntimeError("ConnectionClosedError: Connection was closed")

        with (
            patch.object(retriever, "_get_engine", return_value=_Engine()),
            patch("time.sleep"),
            pytest.raises(RuntimeError, match="Connection was closed"),
        ):
            retriever._retrieve_sync("q", "ns", DEFAULT_SPEC)

    def test_non_transient_error_not_retried(self):
        retriever = self._retriever()
        calls = {"n": 0}

        class _Engine:
            def retrieve(self, query):
                calls["n"] += 1
                raise ValueError("bad query syntax")

        with (
            patch.object(retriever, "_get_engine", return_value=_Engine()),
            patch("time.sleep"),
            pytest.raises(ValueError, match="bad query syntax"),
        ):
            retriever._retrieve_sync("q", "ns", DEFAULT_SPEC)

        assert calls["n"] == 1  # not retried


@pytest.mark.unit
class TestGetEngineTenantAndCaching:
    """Strategy-aware engine build + per-(tenant, strategy) cache.

    Covers tenant_id derivation through the real ``_get_engine`` code path and the
    per-``(tenant_id, strategy.name)`` cache so a per-request strategy override does
    not collide with the cached default.
    """

    def _make_retriever(self):
        return BaselineLexicalRetriever(
            graph_store_uri="neptune-graph://g-test123",
            vector_store_uri="aoss://https://test.aoss.amazonaws.com",
        )

    def test_get_engine_passes_derived_tenant_id_to_toolkit_factory(self):
        """``_get_engine`` builds via the toolkit factory with
        ``tenant_id == to_graphrag_tenant_id(namespace)`` — asserted through the
        real ``strategy.build_engine`` code path (not a stubbed builder)."""
        from coa_common.constants import to_graphrag_tenant_id

        retriever = self._make_retriever()
        namespace = "550e8400-e29b-41d4-a716-446655440000"
        expected_tenant = to_graphrag_tenant_id(namespace)
        # chunk_based_semantic is the default spec and routes through
        # LexicalGraphQueryEngine.for_traversal_based_search.
        strategy = STRATEGY_REGISTRY[RetrieverStrategy.CHUNK_BASED_SEMANTIC]

        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.LexicalGraphQueryEngine") as mock_engine,
        ):
            retriever._get_engine(namespace, strategy)

            mock_engine.for_traversal_based_search.assert_called_once()
            _, kwargs = mock_engine.for_traversal_based_search.call_args
            assert kwargs["tenant_id"] == expected_tenant

    def test_cache_key_includes_derived_tenant_id(self):
        """The cache is keyed on the derived tenant_id, not the raw namespace."""
        from coa_common.constants import to_graphrag_tenant_id

        retriever = self._make_retriever()
        namespace = "550e8400-e29b-41d4-a716-446655440000"
        strategy = STRATEGY_REGISTRY[RetrieverStrategy.CHUNK_BASED_SEMANTIC]

        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.LexicalGraphQueryEngine"),
        ):
            retriever._get_engine(namespace, strategy)

        expected_key = (to_graphrag_tenant_id(namespace), strategy.name)
        assert expected_key in retriever._engines

    def test_same_tenant_and_strategy_reuses_cached_engine(self):
        """Same namespace + same strategy reuses the cached engine (built once)."""
        retriever = self._make_retriever()
        strategy = STRATEGY_REGISTRY[RetrieverStrategy.CHUNK_BASED_SEMANTIC]

        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.LexicalGraphQueryEngine") as mock_engine,
        ):
            engine1 = retriever._get_engine("550e8400-e29b-41d4-a716-446655440000", strategy)
            engine2 = retriever._get_engine("550e8400-e29b-41d4-a716-446655440000", strategy)

        assert engine1 is engine2
        mock_engine.for_traversal_based_search.assert_called_once()
        assert len(retriever._engines) == 1

    def test_per_request_strategy_override_does_not_collide_with_cache(self):
        """A per-request strategy override builds a distinct engine keyed
        separately, and the cached default engine is preserved (no collision)."""
        retriever = self._make_retriever()
        default_strategy = STRATEGY_REGISTRY[RetrieverStrategy.CHUNK_BASED_SEMANTIC]
        # All seven strategies build through for_traversal_based_search; the two
        # builds are told apart by their cache key (tenant, strategy.name) and by
        # sequential engine return values.
        override_strategy = STRATEGY_REGISTRY[RetrieverStrategy.TRAVERSAL]

        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.LexicalGraphQueryEngine") as mock_engine,
        ):
            mock_engine.for_traversal_based_search.side_effect = [
                "default-engine",
                "override-engine",
            ]

            engine_default = retriever._get_engine("550e8400-e29b-41d4-a716-446655440000", default_strategy)
            engine_override = retriever._get_engine("550e8400-e29b-41d4-a716-446655440000", override_strategy)
            # Re-request the default: must return the originally cached engine,
            # i.e. the override did not overwrite or collide with it.
            engine_default_again = retriever._get_engine("550e8400-e29b-41d4-a716-446655440000", default_strategy)

        assert engine_default == "default-engine"
        assert engine_override == "override-engine"
        assert engine_default != engine_override
        assert engine_default_again is engine_default
        # Two distinct (tenant, strategy) cache entries; each built exactly once.
        assert mock_engine.for_traversal_based_search.call_count == 2
        assert len(retriever._engines) == 2

    def test_different_namespace_same_strategy_builds_distinct_engine(self):
        """Distinct tenants (namespaces) with the same strategy do not share an engine."""
        retriever = self._make_retriever()
        strategy = STRATEGY_REGISTRY[RetrieverStrategy.CHUNK_BASED_SEMANTIC]

        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.LexicalGraphQueryEngine") as mock_engine,
        ):
            mock_engine.for_traversal_based_search.side_effect = ["engine-a", "engine-b"]

            engine_a = retriever._get_engine("aaaaaaaa-1111-4222-8333-444444444444", strategy)
            engine_b = retriever._get_engine("bbbbbbbb-2222-4333-8444-555555555555", strategy)

        assert engine_a != engine_b
        assert mock_engine.for_traversal_based_search.call_count == 2
        assert len(retriever._engines) == 2


@pytest.mark.unit
class TestRetrieveTraceStrategyDetail:
    """The resolved strategy name is recorded in the trace step detail
    as ``detail="strategy=…; N nodes retrieved"`` on success."""

    def _make_retriever(self):
        return BaselineLexicalRetriever(
            graph_store_uri="neptune-graph://g-test",
            vector_store_uri="aoss://https://test.aoss.amazonaws.com",
        )

    async def test_success_detail_records_instance_default_strategy(self):
        retriever = self._make_retriever()  # instance default = chunk_based_semantic
        nodes = [MagicMock(node_id="n1", text="t1", score=0.5, metadata={"source": "doc-1"})]

        with patch.object(retriever, "_retrieve_sync", return_value=nodes):
            result = await retriever.retrieve("q", "ns")

        step = result.trace_steps[0]
        assert step["status"] == "success"
        assert step["detail"] == f"strategy={DEFAULT_SPEC.name}; {len(nodes)} nodes retrieved"
        # The default spec is chunk_based_semantic.
        assert "strategy=chunk_based_semantic" in step["detail"]

    async def test_success_detail_records_per_request_override_strategy(self):
        retriever = self._make_retriever()
        override = STRATEGY_REGISTRY[RetrieverStrategy.TRAVERSAL]
        nodes = [
            MagicMock(node_id="n1", text="t1", score=0.5, metadata={"source": "doc-1"}),
            MagicMock(node_id="n2", text="t2", score=0.4, metadata={"source": "doc-2"}),
        ]

        with patch.object(retriever, "_retrieve_sync", return_value=nodes):
            result = await retriever.retrieve("q", "ns", strategy=override)

        step = result.trace_steps[0]
        assert step["status"] == "success"
        assert step["detail"] == f"strategy=traversal; {len(nodes)} nodes retrieved"

    async def test_anonymous_nodes_are_dropped_and_traced_as_degraded(self):
        retriever = self._make_retriever()
        nodes = [MagicMock(node_id="n1", text="anonymous", score=0.5, metadata={})]

        with patch.object(retriever, "_retrieve_sync", return_value=nodes):
            result = await retriever.retrieve("q", "ns")

        assert result.chunks == ()
        assert result.dropped_anonymous_chunks == 1
        assert result.trace_steps[0]["status"] == "degraded"
        assert "dropped 1 anonymous or malformed document chunks" in result.trace_steps[0]["detail"]

    def test_source_document_text_without_node_id_is_counted_as_dropped(self):
        # A node with a source document, text and entities but no node id is not a
        # chunk (a chunk needs its id) and not a graph statement (it has a source
        # document), so its text is discarded and must be counted, not lost silently.
        node = _make_node(
            node_id="",
            text="Document text without a chunk id.",
            metadata={
                "source": _source_metadata("aws:tenant:source:document-7"),
                "entity_contexts": _entity_contexts([("ent-acme", "Acme", "Company")]),
            },
        )

        chunks, entities, dropped = BaselineLexicalRetriever._map_results_with_diagnostics([node])

        assert chunks == []
        assert [entity.uri for entity in entities] == ["ent-acme"]
        assert "supportingStatements" not in entities[0].properties
        assert dropped == 1

    def test_anonymous_text_kept_as_graph_statement_is_not_counted_as_dropped(self):
        node = _make_node(
            node_id="",
            text="Acme acquired Example Corp.",
            metadata={"entity_contexts": _entity_contexts([("ent-acme", "Acme", "Company")])},
        )

        chunks, entities, dropped = BaselineLexicalRetriever._map_results_with_diagnostics([node])

        assert chunks == []
        assert entities[0].properties["supportingStatements"] == '["Acme acquired Example Corp."]'
        assert dropped == 0

    async def test_error_detail_records_resolved_strategy(self):
        retriever = self._make_retriever()
        override = STRATEGY_REGISTRY[RetrieverStrategy.TRAVERSAL]

        with patch.object(retriever, "_retrieve_sync", side_effect=RuntimeError("boom")):
            result = await retriever.retrieve("q", "ns", strategy=override)

        step = result.trace_steps[0]
        assert step["status"] == "error"
        assert step["detail"].startswith("strategy=traversal; ")
        assert "RuntimeError" in step["detail"]


@pytest.mark.unit
class TestTenantIdOverrideSeam:
    """The eval-only ``tenant_id_override`` seam on ``BaselineLexicalRetriever``.

    By default ``_get_engine`` derives ``tenant_id = to_graphrag_tenant_id(namespace)``
    and passes it to the toolkit factory. The override seam bypasses that
    derivation only when explicitly constructed:

      * ``None``                     -> derive tenant from namespace (unchanged).
      * ``DEFAULT_TENANT_OVERRIDE``  -> toolkit default tenant (``tenant_id=None``).
      * any other string             -> that literal tenant.

    The cache key incorporates the effective tenant so an override engine never
    collides with a namespace-derived engine.
    """

    def _make_retriever(self, *, tenant_id_override=None):
        return BaselineLexicalRetriever(
            graph_store_uri="neptune-graph://g-test123",
            vector_store_uri="aoss://https://test.aoss.amazonaws.com",
            tenant_id_override=tenant_id_override,
        )

    def test_default_override_none_passes_namespace_derived_tenant(self):
        """Default (``tenant_id_override=None``): ``_get_engine`` still calls the
        toolkit factory with ``tenant_id == to_graphrag_tenant_id(namespace)``."""
        from coa_common.constants import to_graphrag_tenant_id

        retriever = self._make_retriever()  # production default
        namespace = "550e8400-e29b-41d4-a716-446655440000"
        expected_tenant = to_graphrag_tenant_id(namespace)
        # DEFAULT_SPEC (chunk_based_semantic) routes through for_traversal_based_search.
        strategy = STRATEGY_REGISTRY[RetrieverStrategy.CHUNK_BASED_SEMANTIC]

        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.LexicalGraphQueryEngine") as mock_engine,
        ):
            retriever._get_engine(namespace, strategy)

            mock_engine.for_traversal_based_search.assert_called_once()
            _, kwargs = mock_engine.for_traversal_based_search.call_args
            assert kwargs["tenant_id"] == expected_tenant
            # Sanity: a real namespace-derived tenant is a non-empty string.
            assert isinstance(kwargs["tenant_id"], str) and kwargs["tenant_id"]

    def test_default_tenant_override_passes_none_regardless_of_namespace(self):
        """Default-tenant override: ``_get_engine`` calls the factory with
        ``tenant_id is None`` (toolkit default tenant) regardless of the
        namespace passed."""
        from coa_serve.lexical.baseline_retriever import DEFAULT_TENANT_OVERRIDE

        retriever = self._make_retriever(tenant_id_override=DEFAULT_TENANT_OVERRIDE)
        strategy = STRATEGY_REGISTRY[RetrieverStrategy.CHUNK_BASED_SEMANTIC]

        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.LexicalGraphQueryEngine") as mock_engine,
        ):
            # A namespace that WOULD derive a non-default tenant if not overridden.
            retriever._get_engine("550e8400-e29b-41d4-a716-446655440000", strategy)

            mock_engine.for_traversal_based_search.assert_called_once()
            _, kwargs = mock_engine.for_traversal_based_search.call_args
            assert kwargs["tenant_id"] is None

    def test_explicit_string_override_passes_that_literal_tenant(self):
        """Explicit-string override: the factory receives exactly that tenant
        string, regardless of the namespace passed."""
        retriever = self._make_retriever(tenant_id_override="sec10qbaselinetest")
        strategy = STRATEGY_REGISTRY[RetrieverStrategy.CHUNK_BASED_SEMANTIC]

        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.LexicalGraphQueryEngine") as mock_engine,
        ):
            retriever._get_engine("some-other-namespace", strategy)

            mock_engine.for_traversal_based_search.assert_called_once()
            _, kwargs = mock_engine.for_traversal_based_search.call_args
            assert kwargs["tenant_id"] == "sec10qbaselinetest"

    def test_override_engine_does_not_collide_with_namespace_derived_engine(self):
        """Cache isolation: an override engine and a namespace-derived engine for
        the same ``(namespace, strategy)`` occupy DISTINCT cache entries and do
        not overwrite one another."""
        from coa_common.constants import to_graphrag_tenant_id
        from coa_serve.lexical.baseline_retriever import DEFAULT_TENANT_OVERRIDE

        strategy = STRATEGY_REGISTRY[RetrieverStrategy.CHUNK_BASED_SEMANTIC]
        namespace = "550e8400-e29b-41d4-a716-446655440000"
        derived_tenant = to_graphrag_tenant_id(namespace)

        # Namespace-derived retriever (production default).
        derived_retriever = self._make_retriever()
        # Default-tenant override retriever (eval harness).
        override_retriever = self._make_retriever(tenant_id_override=DEFAULT_TENANT_OVERRIDE)

        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.LexicalGraphQueryEngine") as mock_engine,
        ):
            mock_engine.for_traversal_based_search.side_effect = ["derived-engine", "override-engine"]

            engine_derived = derived_retriever._get_engine(namespace, strategy)
            engine_override = override_retriever._get_engine(namespace, strategy)

        # Distinct engines, keyed by the effective tenant (derived vs None).
        assert engine_derived == "derived-engine"
        assert engine_override == "override-engine"
        assert engine_derived != engine_override

        # The derived retriever cached under the namespace-derived tenant.
        assert (derived_tenant, strategy.name) in derived_retriever._engines
        # The override retriever cached under the toolkit default tenant (None).
        assert (None, strategy.name) in override_retriever._engines
        assert (derived_tenant, strategy.name) not in override_retriever._engines

    def test_single_retriever_override_uses_distinct_cache_key_from_derived(self):
        """Within a single retriever instance, the effective-tenant cache key
        means a default-tenant override engine is keyed on ``None`` rather than
        the namespace-derived tenant — so it never collides with what the
        production (un-overridden) path would cache for the same namespace."""
        from coa_common.constants import to_graphrag_tenant_id
        from coa_serve.lexical.baseline_retriever import DEFAULT_TENANT_OVERRIDE

        strategy = STRATEGY_REGISTRY[RetrieverStrategy.CHUNK_BASED_SEMANTIC]
        namespace = "550e8400-e29b-41d4-a716-446655440000"
        derived_tenant = to_graphrag_tenant_id(namespace)

        override_retriever = self._make_retriever(tenant_id_override=DEFAULT_TENANT_OVERRIDE)

        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.LexicalGraphQueryEngine"),
        ):
            override_retriever._get_engine(namespace, strategy)

        # The override keys on the toolkit default tenant (None), NOT on the
        # tenant the namespace would have derived.
        assert (None, strategy.name) in override_retriever._engines
        assert (derived_tenant, strategy.name) not in override_retriever._engines


def _make_node(node_id="n1", text="some text", score=0.5, metadata=None):
    """Build a fake toolkit ``NodeWithScore`` (delegates to the shared helper).

    Kept as a thin local alias so the existing 7.a tests read unchanged while
    the shared ``lexical_helpers.make_toolkit_node`` is the single source of
    truth for the fake-node shape.
    """
    from .lexical_helpers import make_toolkit_node

    return make_toolkit_node(node_id=node_id, text=text, score=score, metadata=metadata)


def _source_metadata(source_id="doc-123", extra_metadata=None):
    """The real toolkit ``Source`` shape (delegates to the shared helper)."""
    from .lexical_helpers import source_metadata

    return source_metadata(source_id=source_id, extra_metadata=extra_metadata)


def _entity_contexts(entities):
    """The real toolkit ``EntityContexts`` shape (delegates to the shared helper)."""
    from .lexical_helpers import entity_contexts

    return entity_contexts(entities)


@pytest.fixture(autouse=True)
def _reset_shape_mismatch_warning():
    """Reset the module-level one-time-warning guard around each test.

    ``_map_results`` warns at most once per process on a shape mismatch; tests
    that assert the warning fires must start from a clean (un-warned) state.
    """
    import coa_serve.lexical.baseline_retriever as br

    br._shape_mismatch_warned = False
    yield
    br._shape_mismatch_warned = False


@pytest.mark.unit
class TestMapResults:
    """``_map_results`` against the REAL nested toolkit
    metadata shape (``metadata["source"]["sourceId"]`` / ``entity_contexts``),
    plus defensive fallbacks that degrade to empties + a one-time warning rather
    than crashing on a shape mismatch."""

    # ---- real nested toolkit shape -------------------------------------

    def test_source_doc_read_from_nested_source_id(self):
        """``source_doc`` comes from ``metadata["source"]["sourceId"]`` (the real
        ``Source`` shape), NOT a flat ``metadata["source"]`` string."""
        node = _make_node(metadata={"source": _source_metadata("AAPL-2022-Q3.pdf")})

        chunks, entities = BaselineLexicalRetriever._map_results([node])

        assert len(chunks) == 1
        assert chunks[0].source_doc == "AAPL-2022-Q3.pdf"
        assert chunks[0].chunk_id == "n1"
        assert chunks[0].text == "some text"
        assert chunks[0].relevance_score == 0.5
        assert entities == []

    def test_source_document_name_uses_original_filename_separately_from_identity(self):
        """The raw upload name is display metadata, never the opaque identity."""
        node = _make_node(
            metadata={
                "source": _source_metadata(
                    "aws:tenant:source:document-42",
                    {
                        "source_s3_key": "tenant/raw/source/AAPL-2022-Q3.pdf",
                        "filename": "AAPL-2022-Q3.md",
                    },
                )
            }
        )

        chunks, _ = BaselineLexicalRetriever._map_results([node])

        assert chunks[0].source_doc == "aws:tenant:source:document-42"
        assert chunks[0].source_doc_name == "AAPL-2022-Q3.pdf"

    def test_entities_read_from_entity_contexts(self):
        """Entities are read from the nested ``entity_contexts`` structure
        (``contexts[].entities[].entity`` with ``entityId``/``value``/
        ``classification``)."""
        node = _make_node(
            metadata={
                "source": _source_metadata("doc.pdf"),
                "entity_contexts": _entity_contexts(
                    [
                        ("ent-apple", "Apple Inc.", "Company"),
                        ("ent-tim", "Tim Cook", "Person"),
                    ]
                ),
            }
        )

        chunks, entities = BaselineLexicalRetriever._map_results([node])

        assert len(chunks) == 1
        assert chunks[0].source_doc == "doc.pdf"
        assert len(entities) == 2
        by_uri = {e.uri: e for e in entities}
        assert by_uri["ent-apple"].label == "Apple Inc."
        assert by_uri["ent-apple"].type == "Company"
        assert by_uri["ent-tim"].label == "Tim Cook"
        assert by_uri["ent-tim"].type == "Person"

    def test_source_doc_read_from_traversal_result_shape(self):
        """The traversal retriever nests the source under
        ``metadata["result"]["source"]["sourceId"]``; the mapper reads it too."""
        node = _make_node(
            metadata={
                "result": {
                    "source": _source_metadata(
                        "aws:tenant:source:traversal-9",
                        {
                            "source_s3_key": "tenant/raw/source/traversal-doc.pdf",
                            "filename": "traversal-doc.md",
                        },
                    )
                }
            }
        )

        chunks, _ = BaselineLexicalRetriever._map_results([node])

        assert chunks[0].source_doc == "aws:tenant:source:traversal-9"
        assert chunks[0].source_doc_name == "traversal-doc.pdf"

    def test_source_level_wrapper_expands_real_chunks_with_stable_evidence_fields(self):
        node = _make_node(
            node_id="random-wrapper-node-id",
            text='{"aggregate": "formatted wrapper text"}',
            score=0.25,
            metadata={
                "result": {
                    "source": _source_metadata(
                        "aws:tenant:source:document-42",
                        {"source_s3_key": "tenant/raw/source/report.pdf"},
                    ),
                    "score": 0.7,
                    "topics": [
                        {
                            "chunks": [
                                {
                                    "chunkId": "chunk-1",
                                    "value": "First evidence chunk.",
                                    "score": 0.91,
                                },
                                {
                                    "chunkId": "chunk-2",
                                    "metadata": {
                                        "value": "Second evidence chunk.",
                                        _PRESERVED_RESULT_SCORE_METADATA_KEY: 0.83,
                                    },
                                },
                            ]
                        }
                    ],
                }
            },
        )

        chunks, _ = BaselineLexicalRetriever._map_results([node])

        assert [chunk.chunk_id for chunk in chunks] == ["chunk-1", "chunk-2"]
        assert [chunk.text for chunk in chunks] == ["First evidence chunk.", "Second evidence chunk."]
        assert [chunk.source_doc for chunk in chunks] == [
            "aws:tenant:source:document-42",
            "aws:tenant:source:document-42",
        ]
        assert [chunk.source_doc_name for chunk in chunks] == ["report.pdf", "report.pdf"]
        assert [chunk.relevance_score for chunk in chunks] == pytest.approx([0.91, 0.83])
        assert all(chunk.chunk_id != "random-wrapper-node-id" for chunk in chunks)
        assert all("aggregate" not in chunk.text for chunk in chunks)

    def test_source_level_wrapper_carries_its_topic_statements_on_its_first_chunk(self):
        # A topic_beam source's statements are the evidence an answer is written
        # from; they must reach synthesis even when the chunk holding the fact
        # falls outside the prompt window.
        node = _make_node(
            node_id="random-wrapper-node-id",
            metadata={
                "result": {
                    "source": _source_metadata("aws:tenant:source:treaty-re-300"),
                    "topics": [
                        {
                            "topic": "Program overview",
                            "chunks": [{"chunkId": "chunk-title", "value": "Reinsurance Treaty Summary RE-300."}],
                            "statements": ["The treaty covers property catastrophe losses."],
                        },
                        {
                            "topic": "Retention",
                            "chunks": [
                                {"chunkId": "chunk-title", "value": "Reinsurance Treaty Summary RE-300."},
                                {"chunkId": "chunk-retention", "value": "Section 4. Retention ..."},
                            ],
                            "statements": [
                                {"statement": "The per-event retention is $1,000,000."},
                                "The treaty covers property catastrophe losses.",
                                "   ",
                            ],
                        },
                    ],
                }
            },
        )

        chunks, _ = BaselineLexicalRetriever._map_results([node])

        assert [chunk.chunk_id for chunk in chunks] == ["chunk-title", "chunk-retention"]
        assert chunks[0].statements == (
            "The treaty covers property catastrophe losses.",
            "The per-event retention is $1,000,000.",
        )
        assert chunks[1].statements == ()
        assert all("$1,000,000" not in chunk.text for chunk in chunks)

    def test_source_statements_skip_a_blank_first_chunk(self):
        node = _make_node(
            metadata={
                "result": {
                    "source": _source_metadata("aws:tenant:source:treaty-re-300"),
                    "topics": [
                        {
                            "chunks": [
                                {"chunkId": "chunk-blank", "value": "   "},
                                {"chunkId": "chunk-retention", "value": "Section 4. Retention ..."},
                            ],
                            "statements": ["The per-event retention is $1,000,000."],
                        }
                    ],
                }
            },
        )

        chunks, _ = BaselineLexicalRetriever._map_results([node])

        by_id = {chunk.chunk_id: chunk.statements for chunk in chunks}
        assert by_id["chunk-retention"] == ("The per-event retention is $1,000,000.",)
        assert by_id.get("chunk-blank", ()) == ()

    def test_preserved_score_marker_never_reaches_synthesis_text(self):
        # The score marker is an ADAPTER-ONLY key written onto raw chunk metadata.
        # `_BENCHMARK_PROCESSOR_ARGS` sets `include_chunk_details: True`, so the
        # toolkit's raw wrapper text now carries the full chunk dicts — marker
        # included — and that wrapper text must never become evidence the model
        # reads, or the model can see (and quote) an internal ranking field.
        marker = _PRESERVED_RESULT_SCORE_METADATA_KEY
        wrapper_text = json.dumps(
            {
                "source": {"sourceId": "aws:tenant:source:document-42"},
                "topics": [{"chunks": [{"chunkId": "chunk-1", "metadata": {marker: 0.91}}]}],
            }
        )
        assert marker in wrapper_text  # the leak is available to leak
        node = _make_node(
            node_id="random-wrapper-node-id",
            text=wrapper_text,
            score=0.25,
            metadata={
                "result": {
                    "source": _source_metadata(
                        "aws:tenant:source:document-42",
                        {"source_s3_key": "tenant/raw/source/report.pdf"},
                    ),
                    "topics": [
                        {
                            "chunks": [
                                {
                                    "chunkId": "chunk-1",
                                    "value": "First evidence chunk.",
                                    "metadata": {marker: 0.91},
                                }
                            ]
                        }
                    ],
                }
            },
        )

        chunks, entities = BaselineLexicalRetriever._map_results([node])

        # The score is recovered...
        assert [chunk.relevance_score for chunk in chunks] == pytest.approx([0.91])
        # ...but the marker key appears in nothing that reaches the synthesizer.
        for chunk in chunks:
            assert marker not in chunk.text
            assert marker not in chunk.source_doc
            assert marker not in chunk.source_doc_name
            assert marker not in chunk.label
        for entity in entities:
            assert marker not in json.dumps(dict(entity.properties))
            assert marker not in entity.label

    def test_source_level_wrapper_without_provenance_does_not_emit_anonymous_evidence(self):
        node = _make_node(
            node_id="random-wrapper-node-id",
            text='{"aggregate": "formatted wrapper text"}',
            metadata={
                "result": {
                    "topics": [
                        {
                            "chunks": [
                                {
                                    "chunkId": "chunk-1",
                                    "value": "Anonymous evidence must not reach synthesis.",
                                }
                            ]
                        }
                    ]
                }
            },
        )

        chunks, _ = BaselineLexicalRetriever._map_results([node])

        assert chunks == []

    def test_exact_pre_truncation_relevance_score_survives_clear_scores(self):
        """The exact pre-truncation rank survives the real processor suffix."""
        from graphrag_toolkit.lexical_graph.metadata import FilterConfig
        from graphrag_toolkit.lexical_graph.retrieval.model import (
            Chunk,
            EntityContexts,
            SearchResult,
            SearchResultCollection,
            Source,
            Statement,
            Topic,
            Versioning,
        )
        from graphrag_toolkit.lexical_graph.retrieval.processors import ProcessorArgs
        from llama_index.core.schema import QueryBundle

        def result(source_id: str, scores: list[float]) -> SearchResult:
            return SearchResult(
                source=Source(sourceId=source_id, versioning=Versioning()),
                topics=[
                    Topic(
                        topic=f"topic-{source_id}",
                        topicId=f"topic-{source_id}",
                        chunks=[Chunk(chunkId=f"chunk-{source_id}", value=f"evidence-{source_id}")],
                        statements=[
                            Statement(statement=f"statement-{index}", score=score) for index, score in enumerate(scores)
                        ],
                    )
                ],
            )

        search_results = SearchResultCollection(
            results=[
                # Original mean: 0.755. After truncation, the surviving top ten
                # statements average 1.0, so reconstruction would invert B > A.
                result("A", [1.0] * 10 + [0.51] * 10),
                result("B", [0.9] * 10),
            ],
            entity_contexts=EntityContexts(),
        )
        args = ProcessorArgs(max_statements_per_topic=10)
        filter_config = FilterConfig()
        query = QueryBundle(query_str="rank these")
        processors = _score_preserving_processors()
        rescore_index = next(
            index for index, processor in enumerate(processors) if processor.__name__ == "RescoreResults"
        )
        for processor in processors[rescore_index:]:
            search_results = processor(args, filter_config).process_results(search_results, query, "test")

        assert [item.source.sourceId for item in search_results.results] == ["B", "A"]
        assert len(search_results.results[1].topics[0].statements) == 10
        nodes = [
            _make_node(
                node_id=f"node-{item.source.sourceId}",
                score=item.score,
                metadata={
                    "result": item.model_dump(
                        exclude_none=True,
                        exclude_unset=True,
                        exclude_defaults=True,
                    )
                },
            )
            for item in search_results.results
        ]

        chunks, _ = BaselineLexicalRetriever._map_results(nodes)

        assert [chunk.source_doc for chunk in chunks] == ["B", "A"]
        assert [chunk.relevance_score for chunk in chunks] == pytest.approx([0.9, 0.755])

    def test_source_name_never_mixes_with_a_higher_priority_legacy_identity(self):
        """A legacy top-level identity cannot borrow a name from another source."""
        node = _make_node(
            metadata={
                "source": "legacy-source-id",
                "result": {
                    "source": _source_metadata(
                        "aws:tenant:source:different-document",
                        {"source_s3_key": "tenant/raw/source/different.pdf"},
                    )
                },
            }
        )

        chunks, _ = BaselineLexicalRetriever._map_results([node])

        assert chunks[0].source_doc == "legacy-source-id"
        assert chunks[0].source_doc_name == ""

    def test_entities_deduplicated_across_nodes(self):
        """The same entity URI appearing on multiple nodes yields a single
        ``GraphEntity`` and source-less text stays graph-only."""
        ec = _entity_contexts([("ent-apple", "Apple Inc.", "Company")])
        node1 = _make_node(node_id="n1", metadata={"entity_contexts": ec})
        node2 = _make_node(node_id="n2", metadata={"entity_contexts": ec})

        chunks, entities = BaselineLexicalRetriever._map_results([node1, node2])

        assert chunks == []
        assert len(entities) == 1
        assert entities[0].uri == "ent-apple"
        assert json.loads(entities[0].properties["supportingStatements"]) == ["some text"]

    def test_missing_classification_falls_back_to_default_type(self):
        """An entity context with a value but missing classification uses the
        default lexical entity type rather than crashing."""
        from coa_serve.lexical.baseline_retriever import _DEFAULT_ENTITY_TYPE

        node = _make_node(
            metadata={
                "entity_contexts": {
                    "contexts": [{"entities": [{"entity": {"entityId": "e1", "value": "Acme"}, "score": 0.5}]}],
                    "keywords": [],
                }
            }
        )

        _, entities = BaselineLexicalRetriever._map_results([node])

        assert len(entities) == 1
        assert entities[0].uri == "e1"
        assert entities[0].label == "Acme"
        assert entities[0].type == _DEFAULT_ENTITY_TYPE

    # ---- defensive fallbacks + one-time warning ------------------------

    def test_empty_metadata_drops_anonymous_chunk_without_shape_warning(self):
        """A node with NO metadata is the legitimate empty case (e.g. an empty
        graph) — it is dropped WITHOUT a shape warning, since there is no shape
        to mismatch and no provenance that could support a document citation."""
        import coa_serve.lexical.baseline_retriever as br

        node = _make_node(metadata={})

        with patch.object(br.logger, "warning") as mock_warn:
            chunks, entities = BaselineLexicalRetriever._map_results([node])

        assert chunks == []
        assert entities == []
        mock_warn.assert_not_called()

    def test_shape_mismatch_degrades_and_warns_once(self):
        """A node that HAS metadata but matches none of the known shapes (neither
        a usable ``source`` nor any entities) degrades to empties AND emits a
        single ``logger.warning`` — it does not crash."""
        import coa_serve.lexical.baseline_retriever as br

        # Unexpected keys / wrong nesting: no sourceId, no entity_contexts.
        bad_meta_1 = {"unexpected_key": "value", "source": {"wrong": "shape"}}
        bad_meta_2 = {"another": "mismatch", "entities": 12345}
        node1 = _make_node(node_id="n1", metadata=bad_meta_1)
        node2 = _make_node(node_id="n2", metadata=bad_meta_2)

        with patch.object(br.logger, "warning") as mock_warn:
            chunks, entities = BaselineLexicalRetriever._map_results([node1, node2])

        # Degraded, not crashed.
        assert chunks == []
        assert entities == []
        # Warned exactly once despite two mismatched nodes (one-time guard).
        mock_warn.assert_called_once()
        # The warning carries the diagnostic event name + offending keys.
        args, kwargs = mock_warn.call_args
        assert args[0] == "baseline_map_results_shape_mismatch"
        assert "metadata_keys" in kwargs

    def test_source_less_graph_text_is_retained_only_in_graph_context_properties(self):
        node = _make_node(
            node_id="graph-node",
            text="Acme acquired Example Corp.",
            metadata={
                "entity_contexts": _entity_contexts(
                    [
                        ("urn:acme", "Acme", "Company"),
                    ]
                )
            },
        )

        chunks, entities = BaselineLexicalRetriever._map_results([node])

        assert chunks == []
        assert len(entities) == 1
        assert json.loads(entities[0].properties["supportingStatements"]) == ["Acme acquired Example Corp."]

    def test_malformed_entity_contexts_does_not_crash(self):
        """Wholly malformed ``entity_contexts`` (wrong types at every level)
        yields no entities instead of raising."""
        node = _make_node(
            metadata={
                "source": _source_metadata("doc.pdf"),
                "entity_contexts": {"contexts": "not-a-list"},
            }
        )

        # Has a valid source_doc, so this is not a full mismatch — just no entities.
        chunks, entities = BaselineLexicalRetriever._map_results([node])

        assert chunks[0].source_doc == "doc.pdf"
        assert entities == []

    def test_partial_entity_entries_are_skipped(self):
        """Malformed individual entity entries (non-dict, missing ``value``) are
        skipped while well-formed siblings are still mapped."""
        node = _make_node(
            metadata={
                "entity_contexts": {
                    "contexts": [
                        {
                            "entities": [
                                "not-a-dict",
                                {"entity": {"entityId": "e-missing-value"}},  # no value
                                {"entity": {"entityId": "e-ok", "value": "Good", "classification": "Thing"}},
                            ]
                        }
                    ],
                    "keywords": [],
                }
            }
        )

        _, entities = BaselineLexicalRetriever._map_results([node])

        assert len(entities) == 1
        assert entities[0].uri == "e-ok"
        assert entities[0].label == "Good"

    def test_entity_without_entity_id_uses_value_as_uri(self):
        """When an entity lacks ``entityId`` but has a ``value``, the value is
        used as the URI (defensive fallback) rather than dropping the entity."""
        node = _make_node(
            metadata={
                "entity_contexts": {
                    "contexts": [
                        {"entities": [{"entity": {"value": "Apple Inc.", "classification": "Company"}, "score": 0.5}]}
                    ],
                    "keywords": [],
                }
            }
        )

        _, entities = BaselineLexicalRetriever._map_results([node])

        assert len(entities) == 1
        assert entities[0].uri == "Apple Inc."
        assert entities[0].label == "Apple Inc."

    def test_empty_node_list_returns_empty(self):
        """An empty node list maps to empty chunks/entities (no crash, no warning)."""
        import coa_serve.lexical.baseline_retriever as br

        with patch.object(br.logger, "warning") as mock_warn:
            chunks, entities = BaselineLexicalRetriever._map_results([])

        assert chunks == []
        assert entities == []
        mock_warn.assert_not_called()

    def test_legacy_flat_source_string_still_supported(self):
        """A flat ``metadata["source"]`` string (simple/legacy shape) is still
        read, so the mapper is backward compatible while preferring the nested
        ``Source`` shape."""
        node = _make_node(metadata={"source": "legacy-doc.pdf"})

        chunks, _ = BaselineLexicalRetriever._map_results([node])

        assert chunks[0].source_doc == "legacy-doc.pdf"


@pytest.mark.unit
class TestKnowledgeRetrieverWithLexical:
    async def test_calls_lexical_retriever_when_present(self):
        from coa_serve.lexical.strategies import STRATEGY_REGISTRY, RetrieverStrategy

        mock_lexical = AsyncMock()
        mock_lexical.retrieve.return_value = _make_baseline_result()

        mock_vector = AsyncMock()
        mock_graph = AsyncMock()
        synthesizer = _make_synthesizer()

        retriever = KnowledgeRetriever(
            vector_retriever=mock_vector,
            graph_traverser=mock_graph,
            synthesizer=synthesizer,
            lexical_retriever=mock_lexical,
        )

        # A resolved strategy engages the lexical path (request- or deployment-driven).
        result = await retriever.resolve(
            "What is Apple revenue?",
            "550e8400-e29b-41d4-a716-446655440000",
            retriever_strategy=RetrieverStrategy.CHUNK_BASED_SEMANTIC,
        )

        mock_lexical.retrieve.assert_called_once_with(
            "What is Apple revenue?",
            "550e8400-e29b-41d4-a716-446655440000",
            strategy=STRATEGY_REGISTRY[RetrieverStrategy.CHUNK_BASED_SEMANTIC],
        )
        mock_vector.search.assert_not_called()
        mock_graph.traverse.assert_not_called()
        mock_graph.traverse_from_uris.assert_not_called()
        synthesizer.synthesize.assert_called_once()
        assert result.synthesized_answer == "Apple's revenue was $83 billion in Q3 2022."
        assert result.confidence == 0.85

    async def test_lexical_present_but_no_strategy_runs_hand_rolled(self):
        """A lexical retriever is built on every deployment, but without a
        resolved strategy (no request field, hand-rolled deployment) Tier 3 runs
        the parallel vector + graph path — the retriever is not engaged."""
        mock_lexical = AsyncMock()
        mock_vector = AsyncMock()
        mock_vector.search.return_value = [
            ChunkResult(chunk_id="c1", text="test", source_doc="doc.pdf", relevance_score=0.8)
        ]
        mock_graph = AsyncMock()
        mock_graph.traverse.return_value = []
        synthesizer = _make_synthesizer()

        retriever = KnowledgeRetriever(
            vector_retriever=mock_vector,
            graph_traverser=mock_graph,
            synthesizer=synthesizer,
            lexical_retriever=mock_lexical,
        )

        # No retriever_strategy → hand-rolled path even though lexical is present.
        await retriever.resolve("test query", "550e8400-e29b-41d4-a716-446655440000", embedding=[0.1] * 1024)

        mock_lexical.retrieve.assert_not_called()
        mock_vector.search.assert_called_once()
        mock_graph.traverse.assert_called_once()

    async def test_does_not_call_lexical_when_none(self):
        mock_vector = AsyncMock()
        mock_vector.search.return_value = [
            ChunkResult(chunk_id="c1", text="test", source_doc="doc.pdf", relevance_score=0.8)
        ]
        mock_graph = AsyncMock()
        mock_graph.traverse.return_value = []
        synthesizer = _make_synthesizer()

        retriever = KnowledgeRetriever(
            vector_retriever=mock_vector,
            graph_traverser=mock_graph,
            synthesizer=synthesizer,
            lexical_retriever=None,  # hand-rolled mode
        )

        await retriever.resolve("test query", "550e8400-e29b-41d4-a716-446655440000", embedding=[0.1] * 1024)

        mock_vector.search.assert_called_once()
        mock_graph.traverse.assert_called_once()

    async def test_lexical_trace_steps_included(self):
        from coa_serve.lexical.strategies import RetrieverStrategy

        mock_lexical = AsyncMock()
        mock_lexical.retrieve.return_value = _make_baseline_result()
        synthesizer = _make_synthesizer()

        retriever = KnowledgeRetriever(
            vector_retriever=None,
            graph_traverser=None,
            synthesizer=synthesizer,
            lexical_retriever=mock_lexical,
        )

        result = await retriever.resolve(
            "test", "550e8400-e29b-41d4-a716-446655440000", retriever_strategy=RetrieverStrategy.CHUNK_BASED_SEMANTIC
        )

        step_names = [s["step"] if isinstance(s, dict) else s.step for s in result.trace_steps]
        assert "lexical_baseline_retrieve" in step_names
        assert "t3.synthesize" in step_names


@pytest.mark.unit
class TestGraphStoreUri:
    """Backend-aware graph_store_uri computation."""

    def test_ndb_endpoint_produces_neptune_db_uri(self):
        from coa_serve.clients.factory import _graph_store_uri

        uri = _graph_store_uri("test-cluster.us-east-1.neptune.amazonaws.com")
        assert uri == "neptune-db://test-cluster.us-east-1.neptune.amazonaws.com:8182"

    def test_ndb_endpoint_with_wss_prefix(self):
        from coa_serve.clients.factory import _graph_store_uri

        uri = _graph_store_uri("wss://test-cluster.us-east-1.neptune.amazonaws.com:8182/gremlin")
        assert uri == "neptune-db://test-cluster.us-east-1.neptune.amazonaws.com:8182"

    def test_na_graph_id_produces_neptune_graph_uri(self):
        from coa_serve.clients.factory import _graph_store_uri

        uri = _graph_store_uri("g-abc1234567")
        assert uri == "neptune-graph://g-abc1234567"

    def test_na_host_produces_neptune_graph_uri(self):
        from coa_serve.clients.factory import _graph_store_uri

        uri = _graph_store_uri("g-abc1234567.us-east-1.neptune-graph.amazonaws.com")
        assert uri == "neptune-graph://g-abc1234567"

    def test_na_uri_prefix_produces_neptune_graph_uri(self):
        from coa_serve.clients.factory import _graph_store_uri

        uri = _graph_store_uri("neptune-graph://g-abc1234567")
        assert uri == "neptune-graph://g-abc1234567"


@pytest.mark.unit
class TestBuildLexicalRetrieverStrategy:
    """The factory builds the retriever with the resolved StrategySpec."""

    def test_retriever_receives_resolved_strategy_spec(self):
        from coa_serve.clients.factory import build_lexical_retriever
        from coa_serve.lexical.strategies import STRATEGY_REGISTRY, RetrieverStrategy

        mock_config = MagicMock()
        mock_config.tier3_strategy = "lexical-baseline"
        mock_config.neptune_endpoint = "g-abc1234567.us-east-1.neptune-graph.amazonaws.com"
        mock_config.opensearch_endpoint = "https://test.aoss.amazonaws.com"
        mock_config.lexical_retriever_strategy = "chunk_based_semantic"

        result = build_lexical_retriever(mock_config)

        assert result is not None
        assert result._strategy is STRATEGY_REGISTRY[RetrieverStrategy.CHUNK_BASED_SEMANTIC]

    def test_retriever_instance_default_is_default_spec_regardless_of_config(self):
        """The instance default strategy is DEFAULT_SPEC regardless of ``config.lexical_retriever_strategy``."""
        from coa_serve.clients.factory import build_lexical_retriever
        from coa_serve.lexical.strategies import DEFAULT_SPEC

        mock_config = MagicMock()
        mock_config.tier3_strategy = "lexical-baseline"
        mock_config.neptune_endpoint = "test-cluster.us-east-1.neptune.amazonaws.com"
        mock_config.opensearch_endpoint = "https://test.aoss.amazonaws.com"
        mock_config.lexical_retriever_strategy = "traversal"

        result = build_lexical_retriever(mock_config)

        assert result is not None
        assert result._strategy is DEFAULT_SPEC

    def test_timeout_s_omitted_uses_standard_mode_default(self, monkeypatch):
        """No ``timeout_s`` and no env override → the standard-mode fallback (45s),
        NOT the retriever's own 15s. The 15s default is too low for slow single-shot
        traversal strategies (topic_beam's graph beam-traversal times out to empty),
        so build_lexical_retriever raises the standard-mode timeout when the caller
        (the deep-reasoning path) does not pass its own budget."""
        from coa_serve.clients.factory import build_lexical_retriever

        monkeypatch.delenv("LEXICAL_RETRIEVER_TIMEOUT_S", raising=False)
        mock_config = MagicMock()
        mock_config.tier3_strategy = "lexical-baseline"
        mock_config.neptune_endpoint = "test-cluster.us-east-1.neptune.amazonaws.com"
        mock_config.opensearch_endpoint = "https://test.aoss.amazonaws.com"

        result = build_lexical_retriever(mock_config)

        assert result is not None
        assert result._timeout_s == 45.0

    def test_timeout_s_from_env_override(self, monkeypatch):
        """LEXICAL_RETRIEVER_TIMEOUT_S tunes the standard-mode timeout without code."""
        from coa_serve.clients.factory import build_lexical_retriever

        monkeypatch.setenv("LEXICAL_RETRIEVER_TIMEOUT_S", "90")
        mock_config = MagicMock()
        mock_config.tier3_strategy = "lexical-baseline"
        mock_config.neptune_endpoint = "test-cluster.us-east-1.neptune.amazonaws.com"
        mock_config.opensearch_endpoint = "https://test.aoss.amazonaws.com"

        result = build_lexical_retriever(mock_config)

        assert result is not None
        assert result._timeout_s == 90.0

    def test_invalid_env_timeout_falls_back_to_default(self, monkeypatch):
        """A non-numeric LEXICAL_RETRIEVER_TIMEOUT_S is ignored (logged), not fatal:
        it falls back to the 45s standard-mode default rather than crashing startup."""
        from coa_serve.clients.factory import build_lexical_retriever

        monkeypatch.setenv("LEXICAL_RETRIEVER_TIMEOUT_S", "not-a-number")
        mock_config = MagicMock()
        mock_config.tier3_strategy = "lexical-baseline"
        mock_config.neptune_endpoint = "test-cluster.us-east-1.neptune.amazonaws.com"
        mock_config.opensearch_endpoint = "https://test.aoss.amazonaws.com"

        result = build_lexical_retriever(mock_config)

        assert result is not None
        assert result._timeout_s == 45.0

    def test_explicit_timeout_s_overrides_env(self, monkeypatch):
        """An explicit timeout_s (the deep-reasoning per-tool budget) wins over the env
        fallback — the env only applies on the standard-mode path (timeout_s=None)."""
        from coa_serve.clients.factory import build_lexical_retriever

        monkeypatch.setenv("LEXICAL_RETRIEVER_TIMEOUT_S", "90")
        mock_config = MagicMock()
        mock_config.tier3_strategy = "deep-reasoning"
        mock_config.neptune_endpoint = "test-cluster.us-east-1.neptune.amazonaws.com"
        mock_config.opensearch_endpoint = "https://test.aoss.amazonaws.com"

        result = build_lexical_retriever(mock_config, timeout_s=30.0)

        assert result is not None
        assert result._timeout_s == 30.0

    def test_retriever_uses_na_graph_store_uri(self):
        from coa_serve.clients.factory import build_lexical_retriever

        mock_config = MagicMock()
        mock_config.tier3_strategy = "lexical-baseline"
        mock_config.neptune_endpoint = "g-abc1234567.us-east-1.neptune-graph.amazonaws.com"
        mock_config.opensearch_endpoint = "https://test.aoss.amazonaws.com"
        mock_config.lexical_retriever_strategy = "chunk_based_semantic"

        result = build_lexical_retriever(mock_config)

        assert result._graph_store_uri == "neptune-graph://g-abc1234567"
        assert result._vector_store_uri == "aoss://https://test.aoss.amazonaws.com"

    def test_retriever_uses_ndb_graph_store_uri(self):
        from coa_serve.clients.factory import build_lexical_retriever

        mock_config = MagicMock()
        mock_config.tier3_strategy = "lexical-baseline"
        mock_config.neptune_endpoint = "test-cluster.us-east-1.neptune.amazonaws.com"
        mock_config.opensearch_endpoint = "https://test.aoss.amazonaws.com"
        mock_config.lexical_retriever_strategy = "chunk_based_semantic"

        result = build_lexical_retriever(mock_config)

        assert result._graph_store_uri == "neptune-db://test-cluster.us-east-1.neptune.amazonaws.com:8182"
        assert result._vector_store_uri == "aoss://https://test.aoss.amazonaws.com"


@pytest.mark.unit
class TestBuildLexicalRetriever:
    def test_builds_on_hand_rolled_when_endpoints_present(self):
        """The lexical retriever is built on every deployment (so a per-request
        retrieverStrategy can engage graphrag on-demand); whether the default
        Tier 3 path uses it is decided in the orchestrator, not here."""
        from coa_serve.clients.factory import build_lexical_retriever

        mock_config = MagicMock()
        mock_config.tier3_strategy = "hand-rolled"
        mock_config.neptune_endpoint = "test-cluster.us-east-1.neptune.amazonaws.com"
        mock_config.opensearch_endpoint = "https://test.aoss.amazonaws.com"

        result = build_lexical_retriever(mock_config)
        assert isinstance(result, BaselineLexicalRetriever)

    def test_returns_none_when_endpoints_unset(self):
        from coa_serve.clients.factory import build_lexical_retriever

        mock_config = MagicMock()
        mock_config.tier3_strategy = "lexical-baseline"
        mock_config.neptune_endpoint = ""
        mock_config.opensearch_endpoint = ""

        result = build_lexical_retriever(mock_config)
        assert result is None


@pytest.mark.unit
class TestRetiredModelPatch:
    """The graphrag-toolkit retired default model is patched before use.

    graphrag-toolkit 3.18.3 hardcodes the now-retired
    ``us.anthropic.claude-3-7-sonnet-20250219-v1:0`` as the default extraction
    AND response model. ``ensure_graphrag_configured()`` (run before the first
    toolkit store or engine is built) patches the module-level constants
    (``_graphrag_cfg.DEFAULT_EXTRACTION_MODEL`` / ``DEFAULT_RESPONSE_MODEL``) to an
    active model. This is LOAD-BEARING: without
    it every strategy fails inside retrieval (``keyword_vss_provider`` calls the
    extraction LLM) with ``ResourceNotFoundException`` ("model ... end of its
    life").
    """

    _RETIRED_MODEL = "us.anthropic.claude-3-7-sonnet-20250219-v1:0"

    def test_extraction_and_response_constants_patched_once_configured(self):
        """Both toolkit default-model constants equal the adapter's active model."""
        import graphrag_toolkit.lexical_graph.config as _graphrag_cfg
        from coa_serve.lexical.baseline_retriever import _ACTIVE_MODEL, ensure_graphrag_configured

        ensure_graphrag_configured()

        assert _graphrag_cfg.DEFAULT_EXTRACTION_MODEL == _ACTIVE_MODEL
        assert _graphrag_cfg.DEFAULT_RESPONSE_MODEL == _ACTIVE_MODEL

    def test_active_model_is_not_the_retired_default(self):
        """The patched-in model is NOT the retired toolkit default."""
        import graphrag_toolkit.lexical_graph.config as _graphrag_cfg
        from coa_serve.lexical.baseline_retriever import _ACTIVE_MODEL, ensure_graphrag_configured

        ensure_graphrag_configured()

        assert _ACTIVE_MODEL != self._RETIRED_MODEL
        assert _graphrag_cfg.DEFAULT_EXTRACTION_MODEL != self._RETIRED_MODEL
        assert _graphrag_cfg.DEFAULT_RESPONSE_MODEL != self._RETIRED_MODEL

    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            pytest.param(
                {"BEDROCK_MODEL_ID": "global.anthropic.claude-sonnet-5"},
                "global.anthropic.claude-sonnet-5",
                id="graphrag-unset-uses-bedrock-model-id",
            ),
            pytest.param(
                {"GRAPHRAG_LLM_MODEL": "", "BEDROCK_MODEL_ID": "global.anthropic.claude-sonnet-5"},
                "global.anthropic.claude-sonnet-5",
                id="graphrag-empty-falls-through-to-bedrock-model-id",
            ),
            pytest.param(
                {
                    "GRAPHRAG_LLM_MODEL": "us.anthropic.claude-sonnet-4-6",
                    "BEDROCK_MODEL_ID": "global.anthropic.claude-sonnet-5",
                },
                "us.anthropic.claude-sonnet-4-6",
                id="graphrag-set-wins-over-bedrock-model-id",
            ),
            pytest.param({}, "us.anthropic.claude-sonnet-5", id="both-unset-uses-default"),
        ],
    )
    def test_active_model_resolution_order(self, env, expected):
        """Serve sets ``BEDROCK_MODEL_ID`` from ``bedrockLlmModelId`` but never
        ``GRAPHRAG_LLM_MODEL``, so the toolkit model must follow ``BEDROCK_MODEL_ID``
        when the GraphRAG override is unset or empty. Otherwise a non-US deploy
        sends a ``us.`` model ID to Bedrock and the LLM-backed strategies fail."""
        import importlib
        import os
        from unittest.mock import patch as _patch

        import coa_serve.lexical.baseline_retriever as br
        import graphrag_toolkit.lexical_graph.config as _graphrag_cfg

        try:
            with _patch.dict(os.environ):
                os.environ.pop("GRAPHRAG_LLM_MODEL", None)
                os.environ.pop("BEDROCK_MODEL_ID", None)
                os.environ.update(env)
                importlib.reload(br)
                with _patch.object(br, "bedrock_session", return_value=MagicMock()):
                    br.ensure_graphrag_configured()
                assert expected == br._ACTIVE_MODEL
                assert expected == _graphrag_cfg.DEFAULT_EXTRACTION_MODEL
                assert expected == _graphrag_cfg.DEFAULT_RESPONSE_MODEL
        finally:
            # Restore the module (and the toolkit constants) to the default patch.
            importlib.reload(br)
            with _patch.object(br, "bedrock_session", return_value=MagicMock()):
                br.ensure_graphrag_configured()


# ── Lazy graphrag-toolkit import ────────────────────────────────────


def _run_isolated(code: str) -> str:
    """Run ``code`` in a fresh interpreter (so sibling tests' imports cannot mask a leak)."""
    import subprocess
    import sys

    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    return result.stdout


@pytest.mark.unit
class TestGraphragImportIsLazy:
    """graphrag_toolkit / llama-index load only when a toolkit engine or store is built.

    Importing them costs seconds; Context Manager initialization imports this module
    and constructs the retriever on every deployment, so neither may load them.
    """

    _LEAK_CHECK = (
        "leaked = sorted(m for m in sys.modules if m.startswith(('graphrag_toolkit', 'llama_index'))); "
        "assert not leaked, leaked; "
        "print('OK')"
    )

    def test_import_lexical_package_does_not_import_graphrag_toolkit(self):
        out = _run_isolated("import sys; import coa_serve.lexical; " + self._LEAK_CHECK)
        assert "OK" in out

    def test_import_serve_main_does_not_import_graphrag_toolkit(self):
        out = _run_isolated("import sys; import coa_serve.main; " + self._LEAK_CHECK)
        assert "OK" in out

    def test_retriever_construction_does_not_import_graphrag_toolkit(self):
        code = (
            "import sys; "
            "from coa_serve.lexical import BaselineLexicalRetriever; "
            "BaselineLexicalRetriever(graph_store_uri='neptune-graph://g-abc', "
            "vector_store_uri='aoss://https://xyz.aoss.amazonaws.com'); " + self._LEAK_CHECK
        )
        assert "OK" in _run_isolated(code)

    def test_first_engine_build_configures_graphrag_before_store_creation(self):
        """The first engine build applies the toolkit config before any store exists."""
        import textwrap

        code = textwrap.dedent(
            """
            import dataclasses
            from unittest.mock import patch

            from coa_common.constants import DEFAULT_EMBED_DIMENSIONS
            from coa_serve.lexical import BaselineLexicalRetriever
            from coa_serve.lexical.baseline_retriever import _ACTIVE_MODEL
            from coa_serve.lexical.strategies import DEFAULT_SPEC

            r = BaselineLexicalRetriever(
                graph_store_uri="neptune-graph://g-abc", vector_store_uri="aoss://https://xyz.aoss.amazonaws.com"
            )
            import graphrag_toolkit.lexical_graph.config as cfg
            from graphrag_toolkit.lexical_graph import GraphRAGConfig

            seen = {}

            def fake_store(*args, **kwargs):
                seen["model"] = cfg.DEFAULT_RESPONSE_MODEL
                seen["dims"] = GraphRAGConfig.embed_dimensions
                return object()

            spec = dataclasses.replace(DEFAULT_SPEC, build_engine=lambda *args, **kwargs: object())
            with (
                patch("coa_serve.lexical.baseline_retriever.bedrock_session"),
                patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory.for_graph_store", fake_store),
                patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory.for_vector_store"),
            ):
                r._get_engine("550e8400-e29b-41d4-a716-446655440000", spec)
            assert seen == {"model": _ACTIVE_MODEL, "dims": DEFAULT_EMBED_DIMENSIONS}, seen
            print("OK")
            """
        )
        assert "OK" in _run_isolated(code)


# ── committed-run view ──────────────────────────────────────────────

_NS = "550e8400-e29b-41d4-a716-446655440000"
_SRC_A = "4c3e4ba1-6a0f-4a49-8d52-abd6b42e2b22"
_SRC_B = "0d0e8f3a-1b2c-4d5e-8f90-a1b2c3d4e5f6"
_RUN_A1 = "11111111-1111-4111-8111-111111111111"
_RUN_A2 = "22222222-2222-4222-8222-222222222222"
_RUN_B1 = "33333333-3333-4333-8333-333333333333"


def _view(*committed_and_legacy):
    """Items from ``(source, run_or_None)`` pairs."""
    from coa_common.run_visibility import build_run_visibility

    items = []
    for source_id, run_id in committed_and_legacy:
        item = {"SK": f"SRC#{source_id}", "sourceId": source_id, "sourceType": "DOCUMENTS", "status": "COMPLETED"}
        if run_id:
            item["committedRunId"] = run_id
        items.append(item)
    return build_run_visibility(items)


def _retriever_with_stub_builder():
    from .lexical_helpers import make_baseline_retriever, make_strategy_spec

    calls = []

    def build_engine(graph_store, vector_store, *, tenant_id, filter_config=None):
        calls.append({"graph_store": graph_store, "filter_config": filter_config})
        return MagicMock(name=f"engine-{len(calls)}")

    spec = make_strategy_spec(build_engine=build_engine)
    return make_baseline_retriever(strategy=spec), calls, spec


def _run_ids(filter_config):
    return [f.value for f in filter_config.source_filters.filters if getattr(f, "key", "") == "coa_run_id"]


@pytest.mark.unit
class TestEngineFollowsTheView:
    def test_get_engine_same_view_in_another_order_reuses_the_engine(self):
        retriever, calls, spec = _retriever_with_stub_builder()
        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory") as graph_factory,
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
        ):
            first = retriever._get_engine(_NS, spec, _view((_SRC_A, _RUN_A1), (_SRC_B, None)))
            same = retriever._get_engine(_NS, spec, _view((_SRC_B, None), (_SRC_A, _RUN_A1)))

        assert first is same and len(calls) == 1
        assert _run_ids(calls[0]["filter_config"]) == [_RUN_A1]
        assert graph_factory.for_graph_store.call_count == 1

    @pytest.mark.parametrize(
        "after",
        [((_SRC_A, _RUN_A2), (_SRC_B, None)), ((_SRC_A, _RUN_A1), (_SRC_B, _RUN_B1))],
        ids=["new-commit", "legacy-to-committed"],
    )
    def test_get_engine_changed_view_rebuilds_on_the_same_stores(self, after):
        retriever, calls, spec = _retriever_with_stub_builder()
        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory") as graph_factory,
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory") as vector_factory,
        ):
            before = retriever._get_engine(_NS, spec, _view((_SRC_A, _RUN_A1), (_SRC_B, None)))
            rebuilt = retriever._get_engine(_NS, spec, _view(*after))

        assert before is not rebuilt
        assert _run_ids(calls[1]["filter_config"]) == sorted(r for _, r in after if r)
        assert calls[0]["graph_store"] is calls[1]["graph_store"]
        assert graph_factory.for_graph_store.call_count == 1 and vector_factory.for_vector_store.call_count == 1
        assert len(retriever._engines) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("view_name", "status"), [("none", "success"), ("unavailable", "degraded")])
    async def test_retrieve_view_without_predicate_builds_no_engine(self, view_name, status):
        from coa_common.run_visibility import RunVisibility

        view = _view() if view_name == "none" else RunVisibility.unavailable("source items read failed: ClientError")
        retriever, calls, spec = _retriever_with_stub_builder()

        result = await retriever.retrieve("q", _NS, spec, run_visibility=view)

        assert result.chunks == () and result.entities == () and calls == []
        assert result.trace_steps[0]["status"] == status
        assert result.source_inventory_unavailable is (view_name == "unavailable")
        # The detail goes to the client; the view's reason stays in the logs.
        assert "ClientError" not in result.trace_steps[0]["detail"]

    @pytest.mark.asyncio
    async def test_retrieve_takes_the_request_view_when_none_is_passed(self, bind_run_view):
        view = _view()
        reads = bind_run_view(view, namespace=_NS)
        retriever, calls, spec = _retriever_with_stub_builder()

        result = await retriever.retrieve("q", _NS, spec)

        assert reads == [_NS] and calls == [] and result.chunks == ()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("passed", [True, False], ids=["passed-view", "request-view"])
    async def test_retrieve_available_view_filters_the_engine(self, bind_run_view, passed):
        view = _view((_SRC_A, _RUN_A1), (_SRC_B, None))
        reads = [] if passed else bind_run_view(view, namespace=_NS)
        retriever, calls, spec = _retriever_with_stub_builder()

        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
        ):
            await retriever.retrieve("q", _NS, spec, run_visibility=view if passed else None)

        assert reads == ([] if passed else [_NS])
        assert len(calls) == 1
        assert _run_ids(calls[0]["filter_config"]) == [_RUN_A1]
