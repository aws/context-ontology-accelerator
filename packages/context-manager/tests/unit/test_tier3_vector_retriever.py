# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for Tier 3 vector retriever."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from coa_common.run_visibility import RunVisibility, build_run_visibility, opensearch_filter
from coa_serve.clients.base import VectorHit
from coa_serve.tier3.vector_retriever import VectorRetriever


@pytest.fixture
def mock_opensearch():
    client = AsyncMock()
    client.search.return_value = [
        VectorHit(
            id="c1",
            text="Claims processing SLA is 10 business days",
            score=0.92,
            metadata={
                "source_doc": "policy_v2.3.pdf",
                "label": "Policy v2.3",
                "uri": "s3://docs/policy.pdf",
            },
        ),
    ]
    return client


@pytest.fixture
def vector_retriever(mock_opensearch):
    return VectorRetriever(mock_opensearch)


@pytest.mark.unit
class TestVectorRetriever:
    async def test_search_returns_chunks(self, vector_retriever, mock_opensearch):
        embedding = [0.1] * 1024
        results = await vector_retriever.search(embedding, "550e8400-e29b-41d4-a716-446655440000")

        mock_opensearch.search.assert_awaited_once()
        assert len(results) == 1
        assert results[0].chunk_id == "c1"
        assert results[0].relevance_score == 0.92
        assert results[0].source_doc == "policy_v2.3.pdf"
        assert results[0].label == "Policy v2.3"

    async def test_search_uses_chunk_index(self, mock_opensearch):
        retriever = VectorRetriever(mock_opensearch)
        await retriever.search([0.1] * 10, "550e8400-e29b-41d4-a716-446655440000")

        call_kwargs = mock_opensearch.search.call_args
        assert call_kwargs.kwargs["index"].startswith("chunk_")

    async def test_search_empty_results(self):
        os_client = AsyncMock()
        os_client.search.return_value = []
        retriever = VectorRetriever(os_client)
        results = await retriever.search([0.1] * 10, "550e8400-e29b-41d4-a716-446655440000")
        assert results == []

    async def test_search_passes_top_k(self, mock_opensearch):
        retriever = VectorRetriever(mock_opensearch)
        await retriever.search([0.1] * 10, "550e8400-e29b-41d4-a716-446655440000", top_k=5)

        call_kwargs = mock_opensearch.search.call_args
        assert call_kwargs.kwargs["top_k"] == 5

    async def test_search_default_top_k(self, mock_opensearch):
        retriever = VectorRetriever(mock_opensearch)
        await retriever.search([0.1] * 10, "550e8400-e29b-41d4-a716-446655440000")

        call_kwargs = mock_opensearch.search.call_args
        assert call_kwargs.kwargs["top_k"] == 20

    async def test_search_drops_chunk_without_document_provenance(self):
        os_client = AsyncMock()
        os_client.search.return_value = [
            VectorHit(
                id="c2",
                text="Some text",
                score=0.8,
                metadata={},
            ),
        ]
        retriever = VectorRetriever(os_client)
        results = await retriever.search([0.1] * 10, "550e8400-e29b-41d4-a716-446655440000")

        assert results == []
        assert results.dropped_anonymous_chunks == 1

    async def test_search_preserves_order(self):
        os_client = AsyncMock()
        os_client.search.return_value = [
            VectorHit(
                id=f"c{i}",
                text=f"Chunk {i}",
                score=0.9 - i * 0.01,
                metadata={"source_doc": f"doc-{i}"},
            )
            for i in range(5)
        ]
        retriever = VectorRetriever(os_client)
        results = await retriever.search([0.1] * 10, "550e8400-e29b-41d4-a716-446655440000")

        assert len(results) == 5
        scores = [r.relevance_score for r in results]
        assert scores == sorted(scores, reverse=True)

    async def test_search_drops_malformed_chunk_fields_without_random_fallbacks(self):
        os_client = AsyncMock()
        os_client.search.return_value = [
            VectorHit(id="", text="Missing id", score=0.9, metadata={"source_doc": "doc-1"}),
            VectorHit(id="c2", text="", score=0.8, metadata={"source_doc": "doc-2"}),
            VectorHit(id="c3", text="Anonymous", score=0.7, metadata={"source_doc": "   "}),
            VectorHit(id="c4", text="Valid", score=0.6, metadata={"source_doc": "doc-4"}),
        ]
        retriever = VectorRetriever(os_client)

        results = await retriever.search([0.1] * 10, "550e8400-e29b-41d4-a716-446655440000")

        assert [chunk.chunk_id for chunk in results] == ["c4"]
        assert results.dropped_anonymous_chunks == 3


# ── committed-run view ───────────────────────────────────────────────────

_NS = "550e8400-e29b-41d4-a716-446655440000"
_SRC = "4c3e4ba1-6a0f-4a49-8d52-abd6b42e2b22"
_RUN = "11111111-1111-4111-8111-111111111111"


def _view(*items):
    return build_run_visibility(list(items))


_COMMITTED = {
    "SK": f"SRC#{_SRC}",
    "sourceId": _SRC,
    "sourceType": "DOCUMENTS",
    "status": "COMPLETED",
    "committedRunId": _RUN,
}


@pytest.mark.unit
class TestVectorRetrieverCommittedRuns:
    async def test_search_available_view_sends_its_filter(self, vector_retriever, mock_opensearch, bind_run_view):
        view = _view(_COMMITTED)
        bind_run_view(view, namespace=_NS)

        await vector_retriever.search([0.1], _NS)

        assert mock_opensearch.search.call_args.kwargs["source_filter"] == opensearch_filter(view)

    async def test_search_no_scope_sends_no_filter(self, vector_retriever, mock_opensearch):
        await vector_retriever.search([0.1], _NS)

        assert mock_opensearch.search.call_args.kwargs["source_filter"] is None

    async def test_search_no_document_source_returns_empty_without_query(
        self, vector_retriever, mock_opensearch, bind_run_view
    ):
        bind_run_view(_view(), namespace=_NS)

        result = await vector_retriever.search([0.1], _NS)

        assert list(result) == [] and not result.source_inventory_unavailable
        mock_opensearch.search.assert_not_called()

    async def test_search_unreadable_source_list_returns_typed_empty(
        self, vector_retriever, mock_opensearch, bind_run_view
    ):
        bind_run_view(RunVisibility.unavailable("source items read failed: ClientError"), namespace=_NS)

        result = await vector_retriever.search([0.1], _NS)

        assert list(result) == [] and result.source_inventory_unavailable
        mock_opensearch.search.assert_not_called()


@pytest.mark.unit
class TestSearchByDocumentKeys:
    async def test_delegates_to_client_and_shapes_chunks(self):
        os_client = AsyncMock()
        os_client.search_documents_by_keys.return_value = [
            VectorHit(
                id="c1",
                text="spatial disorientation cited",
                score=0.3,
                metadata={"source_doc": "aws:doc:1", "source_doc_name": "20001206X01950.md"},
            ),
        ]
        retriever = VectorRetriever(os_client)

        chunks = await retriever.search_by_document_keys(
            "spatial disorientation", ["20001206X01950"], "550e8400-e29b-41d4-a716-446655440000", size=40
        )

        kw = os_client.search_documents_by_keys.call_args
        assert kw.args[0] == "spatial disorientation"
        assert kw.args[1] == ["20001206X01950"]
        assert kw.kwargs["index"].startswith("chunk_")
        assert kw.kwargs["size"] == 40
        assert [c.chunk_id for c in chunks] == ["c1"]
        assert chunks[0].source_doc_name == "20001206X01950.md"

    async def test_drops_chunks_without_provenance(self):
        os_client = AsyncMock()
        os_client.search_documents_by_keys.return_value = [
            VectorHit(id="c1", text="valid", score=0.2, metadata={"source_doc": "aws:doc:1"}),
            VectorHit(id="c2", text="anon", score=0.1, metadata={}),
        ]
        retriever = VectorRetriever(os_client)
        chunks = await retriever.search_by_document_keys("q", ["k"], "550e8400-e29b-41d4-a716-446655440000", size=10)
        assert [c.chunk_id for c in chunks] == ["c1"]

    async def test_empty_keys_returns_empty_without_calling_client(self):
        os_client = AsyncMock()
        retriever = VectorRetriever(os_client)
        assert await retriever.search_by_document_keys("q", [], "ns") == []
        os_client.search_documents_by_keys.assert_not_called()

    async def test_client_without_capability_returns_empty(self):
        class PlainClient:
            async def search(self, *a, **k):
                return []

        retriever = VectorRetriever(PlainClient())
        assert await retriever.search_by_document_keys("q", ["k"], "ns") == []
