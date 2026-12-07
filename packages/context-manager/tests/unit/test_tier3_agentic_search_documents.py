# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the Search_Documents_Tool (exhaustive, dedup-by-document retrieval).

Covers ``coa_serve.tier3.agentic.tools.search_documents_tool`` and its wiring:

- breadth paging surfaces passages from MANY more distinct documents than a single
  top-k page, returning exactly one (best-ranked) passage per document;
- paging stops when a larger page adds no new document, and respects ``max_documents``;
- ``candidate_keys`` restricts the result to the supplied document references
  (ids / ``ntsb__<id>.md`` keys), covering a SQL-returned candidate set;
- embed/search errors degrade and the tool never raises (Req 9.1-9.2);
- the recommended defaults opt the tool in (``exhaustiveSearch``), and the planner
  advertises it only when the tool is offered.

All backends are lightweight fakes — no OpenSearch / Bedrock / graphrag access.
"""

from __future__ import annotations

import subprocess
import sys

import pytest
from coa_serve.tier3.agentic.context import AccumulatedContext
from coa_serve.tier3.agentic.defaults import RECOMMENDED_OPTIONS
from coa_serve.tier3.agentic.models import SubQuestion
from coa_serve.tier3.agentic.planner import BedrockStepPlanner
from coa_serve.tier3.agentic.tools import ToolRegistry
from coa_serve.tier3.agentic.tools.search_documents_tool import (
    DEFAULT_MAX_DOCUMENTS,
    SearchDocumentsTool,
    build_search_documents_tool,
)
from coa_serve.tier3.vector_retriever import ChunkResult, ChunkSearchResults


def _chunk(doc: str, *, chunk_id: str = "", name: str = "", score: float = 0.5) -> ChunkResult:
    return ChunkResult(
        chunk_id=chunk_id or f"{doc}#c",
        text=f"passage from {doc}",
        source_doc=doc,
        relevance_score=score,
        label=name or doc,
        uri=f"s3://b/{name or doc}",
        source_doc_name=name,
    )


class FakeVectorRetriever:
    """Returns the configured ranked chunk list sliced to ``top_k`` (deeper k = more hits)."""

    def __init__(self, ranked, *, raises: Exception | None = None) -> None:
        self._ranked = list(ranked)
        self._raises = raises
        self.calls: list[dict] = []

    async def search(self, embedding, namespace, *, top_k=20, max_top_k=50):
        self.calls.append({"namespace": namespace, "top_k": top_k, "max_top_k": max_top_k})
        if self._raises is not None:
            raise self._raises
        return ChunkSearchResults(self._ranked[:top_k])


class FakeEmbed:
    def __init__(self, *, raises: Exception | None = None) -> None:
        self._raises = raises
        self.calls: list[str] = []

    async def embed(self, text: str):
        self.calls.append(text)
        if self._raises is not None:
            raise self._raises
        return [0.1, 0.2, 0.3]


@pytest.mark.unit
class TestInterface:
    def test_name_and_schema(self):
        tool = SearchDocumentsTool(FakeVectorRetriever([]), FakeEmbed())
        assert tool.name == "search_documents"
        assert {"query", "max_documents", "candidate_keys"} <= set(tool.input_schema)
        assert tool.description.strip()

    def test_registrable(self):
        registry = ToolRegistry()
        build_search_documents_tool(registry, FakeVectorRetriever([]), FakeEmbed())
        assert registry.names() == ["search_documents"]


@pytest.mark.unit
class TestBreadth:
    async def test_breadth_surfaces_many_more_documents_than_one_page(self):
        # Top page (20) clusters on 3 documents; deeper hits are distinct documents.
        ranked = [_chunk(f"d{i % 3}", chunk_id=f"top{i}", score=0.9) for i in range(20)]
        ranked += [_chunk(f"deep{i}", chunk_id=f"x{i}", score=0.4) for i in range(100)]
        vr = FakeVectorRetriever(ranked)
        tool = SearchDocumentsTool(vr, FakeEmbed())

        out = await tool.invoke(namespace="ns", query="which X have had Y", max_documents=40)

        docs = {c.source_doc for c in out.chunks}
        # A single top-20 page would dedup to only 3 documents; breadth reaches the cap.
        assert len(docs) == 40
        assert any(c.source_doc.startswith("deep") for c in out.chunks)
        # Exactly one passage per distinct document.
        assert len(out.chunks) == len(docs)

    async def test_one_passage_per_document(self):
        ranked = [
            _chunk("d1", chunk_id="a", score=0.9),
            _chunk("d1", chunk_id="b", score=0.8),
            _chunk("d2", chunk_id="c", score=0.7),
        ]
        tool = SearchDocumentsTool(FakeVectorRetriever(ranked), FakeEmbed())
        out = await tool.invoke(namespace="ns", query="q")
        assert {c.source_doc for c in out.chunks} == {"d1", "d2"}
        # The first (highest-ranked) passage of d1 is the one kept.
        assert next(c for c in out.chunks if c.source_doc == "d1").chunk_id == "a"

    async def test_paging_stops_when_no_new_document_arrives(self):
        ranked = [_chunk(f"d{i}", chunk_id=f"c{i}") for i in range(5)] * 30  # only 5 distinct docs
        vr = FakeVectorRetriever(ranked)
        tool = SearchDocumentsTool(vr, FakeEmbed())

        out = await tool.invoke(namespace="ns", query="q", max_documents=40)

        assert len({c.source_doc for c in out.chunks}) == 5
        # Stops after the second page confirms no new document — not all 4 max pages.
        assert len(vr.calls) == 2

    async def test_respects_max_documents_cap(self):
        ranked = [_chunk(f"d{i}") for i in range(200)]
        tool = SearchDocumentsTool(FakeVectorRetriever(ranked), FakeEmbed())
        out = await tool.invoke(namespace="ns", query="q", max_documents=10)
        assert len(out.chunks) == 10


@pytest.mark.unit
class TestScoped:
    async def test_candidate_keys_restrict_to_supplied_documents(self):
        ranked = [
            _chunk("aws:100", name="ntsb__100.md"),
            _chunk("aws:200", name="ntsb__200.md"),
            _chunk("aws:300", name="ntsb__300.md"),
        ]
        tool = SearchDocumentsTool(FakeVectorRetriever(ranked), FakeEmbed())

        out = await tool.invoke(namespace="ns", query="q", candidate_keys=["100", "ntsb__300.md"])

        names = {c.source_doc_name for c in out.chunks}
        assert names == {"ntsb__100.md", "ntsb__300.md"}
        assert "restricted to 2 candidate" in out.detail


class FakeScopedRetriever(FakeVectorRetriever):
    """A retriever whose k-NN pages miss most candidates, but that can fetch by id.

    ``search`` returns only ``ranked`` (the global top-k, which clusters on a few
    documents); ``search_by_document_keys`` returns one passage for EVERY requested
    key — the behaviour the real index gives when candidates are read directly.
    """

    def __init__(self, ranked) -> None:
        super().__init__(ranked)
        self.key_calls: list[dict] = []

    async def search_by_document_keys(self, query_text, candidate_keys, namespace, *, size=100):
        self.key_calls.append({"query": query_text, "keys": list(candidate_keys), "namespace": namespace, "size": size})
        return [_chunk(f"aws:{k}", name=f"{k}.md", score=0.5) for k in candidate_keys]


@pytest.mark.unit
class TestScopedDirectFetch:
    async def test_reads_every_candidate_even_when_knn_would_miss_them(self):
        # k-NN only ever surfaces one document; the 40-candidate answer needs the rest.
        vr = FakeScopedRetriever([_chunk("aws:only", name="only.md", score=0.9)])
        tool = SearchDocumentsTool(vr, FakeEmbed())
        keys = [f"id{i}" for i in range(40)]

        out = await tool.invoke(namespace="ns", query="spatial disorientation", candidate_keys=keys)

        names = {c.source_doc_name for c in out.chunks}
        assert names == {f"id{i}.md" for i in range(40)}  # every candidate read, not just the k-NN hit
        assert vr.key_calls and vr.key_calls[0]["keys"] == keys
        assert vr.calls == []  # the paged k-NN path was not used
        assert "read directly by id" in out.detail

    async def test_scoped_fetch_respects_max_documents_cap(self):
        vr = FakeScopedRetriever([])
        tool = SearchDocumentsTool(vr, FakeEmbed())
        out = await tool.invoke(
            namespace="ns", query="q", candidate_keys=[f"id{i}" for i in range(50)], max_documents=10
        )
        assert len(out.chunks) == 10

    async def test_scoped_fetch_needs_no_embedding(self):
        embed = FakeEmbed(raises=ValueError("must not be called"))
        vr = FakeScopedRetriever([])
        tool = SearchDocumentsTool(vr, embed)
        out = await tool.invoke(namespace="ns", query="q", candidate_keys=["a", "b"])
        assert {c.source_doc_name for c in out.chunks} == {"a.md", "b.md"}
        assert embed.calls == []

    async def test_falls_back_to_paged_path_when_scoped_fetch_empty(self):
        # Retriever can fetch by id but returns nothing: the paged, token-filtered
        # path runs instead (and is reported with "restricted to").
        class Empty(FakeScopedRetriever):
            async def search_by_document_keys(self, *a, **k):
                return []

        vr = Empty([_chunk("aws:100", name="ntsb__100.md")])
        tool = SearchDocumentsTool(vr, FakeEmbed())
        out = await tool.invoke(namespace="ns", query="q", candidate_keys=["100"])
        assert {c.source_doc_name for c in out.chunks} == {"ntsb__100.md"}
        assert "restricted to 1 candidate" in out.detail
        assert vr.calls  # the paged k-NN path WAS used

    async def test_partial_key_match_still_searches_for_the_rest(self):
        # The key fetch finds only "a" (say "200" is not a whole token of its key);
        # the paged path still finds "200" with its lenient candidate match, and the
        # result keeps both.
        class Partial(FakeScopedRetriever):
            async def search_by_document_keys(self, query_text, candidate_keys, namespace, *, size=100):
                return [_chunk("aws:a", name="a.md", score=0.5)]

        vr = Partial([_chunk("aws:200", name="ntsb__200.md")])
        tool = SearchDocumentsTool(vr, FakeEmbed())
        out = await tool.invoke(namespace="ns", query="q", candidate_keys=["a", "200"])
        assert {c.source_doc_name for c in out.chunks} == {"a.md", "ntsb__200.md"}
        assert vr.calls  # the paged path ran for the missing candidate
        assert "1 read directly by id" in out.detail

    async def test_partial_key_match_kept_when_the_paged_path_cannot_run(self):
        class Partial(FakeScopedRetriever):
            async def search_by_document_keys(self, query_text, candidate_keys, namespace, *, size=100):
                return [_chunk("aws:a", name="a.md", score=0.5)]

        tool = SearchDocumentsTool(Partial([]), FakeEmbed(raises=ValueError("down")))
        out = await tool.invoke(namespace="ns", query="q", candidate_keys=["a", "b"])
        assert {c.source_doc_name for c in out.chunks} == {"a.md"}
        # The rest were never searched because the embed call failed: say so.
        assert out.degraded_reason == "error"

    async def test_a_key_match_that_is_not_exact_is_not_a_candidate(self):
        # The index matches a phrase inside the key, so "2023" also finds a document
        # whose key only contains it; only the exact candidate is kept.
        class Loose(FakeScopedRetriever):
            async def search_by_document_keys(self, query_text, candidate_keys, namespace, *, size=100):
                return [_chunk("aws:2023", name="2023.md"), _chunk("aws:x", name="reports/2023/other.md")]

        tool = SearchDocumentsTool(Loose([]), FakeEmbed())
        out = await tool.invoke(namespace="ns", query="q", candidate_keys=["2023"])
        assert {c.source_doc_name for c in out.chunks} == {"2023.md"}

    async def test_retriever_without_capability_uses_paged_path(self):
        # The plain FakeVectorRetriever has no search_by_document_keys → fallback.
        vr = FakeVectorRetriever([_chunk("aws:100", name="ntsb__100.md")])
        tool = SearchDocumentsTool(vr, FakeEmbed())
        out = await tool.invoke(namespace="ns", query="q", candidate_keys=["100"])
        assert {c.source_doc_name for c in out.chunks} == {"ntsb__100.md"}
        assert "restricted to 1 candidate" in out.detail


@pytest.mark.unit
class TestNeverRaises:
    async def test_embed_error_degrades(self):
        tool = SearchDocumentsTool(FakeVectorRetriever([]), FakeEmbed(raises=ValueError("x")))
        out = await tool.invoke(namespace="ns", query="q")
        assert out.chunks == ()
        assert out.degraded_reason == "error"

    async def test_search_error_degrades(self):
        tool = SearchDocumentsTool(FakeVectorRetriever([], raises=RuntimeError("boom")), FakeEmbed())
        out = await tool.invoke(namespace="ns", query="q")
        assert out.chunks == ()
        assert out.degraded_reason == "error"

    async def test_no_query_or_embedding_is_not_an_error(self):
        vr = FakeVectorRetriever([_chunk("d1")])
        tool = SearchDocumentsTool(vr, FakeEmbed())
        out = await tool.invoke(namespace="ns")
        assert out.chunks == ()
        assert vr.calls == []
        assert "no query or embedding" in out.detail

    async def test_precomputed_embedding_skips_embed_call(self):
        embed = FakeEmbed()
        vr = FakeVectorRetriever([_chunk("d1")])
        tool = SearchDocumentsTool(vr, embed)
        await tool.invoke(namespace="ns", embedding=[1.0, 2.0])
        assert embed.calls == []
        assert vr.calls and vr.calls[0]["namespace"] == "ns"


@pytest.mark.unit
class TestWiring:
    def test_recommended_defaults_opt_the_tool_in(self):
        assert RECOMMENDED_OPTIONS.get("exhaustiveSearch") is True

    async def test_planner_advertises_the_tool_only_when_offered(self):
        captured: list[str] = []

        class FakeReply:
            text = '{"candidates": []}'
            guardrail_blocked = False

        class FakeClient:
            async def converse(self, *, system, **kw):
                captured.append(system)
                return FakeReply()

        planner = BedrockStepPlanner(FakeClient())
        sq = SubQuestion(text="which states have had fatal helicopter accidents?")
        ctx = AccumulatedContext()
        search_spec = [{"name": "search_documents", "description": "d", "input_schema": {}}]
        vector_spec = [{"name": "vector_search", "description": "d", "input_schema": {}}]
        # Offered: the instruction is present. Not offered: it is absent.
        await planner.propose_steps(sub_question=sq, context=ctx, tool_specs=search_spec)
        await planner.propose_steps(sub_question=sq, context=AccumulatedContext(), tool_specs=vector_spec)
        assert "SEARCH EVERY DOCUMENT" in captured[0]
        assert "SEARCH EVERY DOCUMENT" not in captured[1]


@pytest.mark.unit
class TestLazyImport:
    def test_import_does_not_pull_graphrag(self):
        import os

        code = (
            "import sys; import coa_serve.tier3.agentic.tools.search_documents_tool as m; "
            "leaked = [x for x in sys.modules if x == 'graphrag_toolkit' or x.startswith('graphrag_toolkit.')]; "
            "assert not leaked, leaked; print('OK')"
        )
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
        assert r.returncode == 0 and "OK" in r.stdout, r.stderr


@pytest.mark.unit
def test_default_max_documents_is_bounded():
    assert 1 <= DEFAULT_MAX_DOCUMENTS <= 100
