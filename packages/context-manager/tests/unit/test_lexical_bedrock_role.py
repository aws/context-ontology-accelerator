# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Tier 3 lexical retriever's model calls go through the dedicated role.

graphrag-toolkit makes its Bedrock calls from ``GraphRAGConfig.response_llm``/``extraction_llm``/``embed_model``.
Serve sets those through their public setters (an LLM or embedding INSTANCE passes through ``to_llm`` /
``to_embedding_model`` unchanged), built on the dedicated role's session. The toolkit's own session, which it also
uses for S3, AOSS and Neptune, is left alone. A guard pins the toolkit's version and the retrieval code's direct
Bedrock clients, so a toolkit change fails here loudly. No AWS call: sessions are fakes.
"""

from __future__ import annotations

import importlib.metadata
import pickle
import re
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import graphrag_toolkit.lexical_graph as lexical_graph
import pytest
from coa_serve.clients.bedrock_role import ROLE_ENV, BedrockRoleUnavailable
from coa_serve.clients.factory import build_lexical_retriever
from coa_serve.lexical import baseline_retriever, strategies
from coa_serve.lexical.baseline_retriever import _ACTIVE_MODEL, BaselineLexicalRetriever
from coa_serve.lexical.role_embedding import RoleEmbedding
from graphrag_toolkit.lexical_graph import GraphRAGConfig

from .lexical_helpers import EXPECTED_GRAPHRAG_LEXICAL_GRAPH_VERSION

pytestmark = pytest.mark.unit

ROLE = "arn:aws:iam::111122223333:role/coa-dev-serve-bedrock"


@pytest.fixture
def restore_graphrag_config():
    saved = (GraphRAGConfig._response_llm, GraphRAGConfig._extraction_llm, GraphRAGConfig._embed_model)
    configured = baseline_retriever._graphrag_configured
    baseline_retriever._graphrag_configured = False
    yield
    baseline_retriever._graphrag_configured = configured
    GraphRAGConfig._response_llm, GraphRAGConfig._extraction_llm, GraphRAGConfig._embed_model = saved


def _retriever():
    retriever = BaselineLexicalRetriever(
        graph_store_uri="neptune-graph://g-test", vector_store_uri="aoss://https://t.aoss.amazonaws.com"
    )
    baseline_retriever.ensure_graphrag_configured()
    return retriever


@pytest.mark.usefixtures("restore_graphrag_config")
def test_with_the_role_the_toolkit_llms_and_embeddings_run_on_the_role_session(monkeypatch):
    monkeypatch.setenv(ROLE_ENV, ROLE)
    session = MagicMock()
    with patch("coa_serve.lexical.baseline_retriever.bedrock_session", return_value=session) as role:
        _retriever()
    role.assert_called()
    clients = [c for c in session.client.call_args_list if c.args == ("bedrock-runtime",)]
    assert clients, "no bedrock-runtime client was built from the role session"
    for llm in (GraphRAGConfig.response_llm, GraphRAGConfig.extraction_llm):
        assert llm._client is session.client.return_value
        assert llm.model == _ACTIVE_MODEL
    embed = GraphRAGConfig.embed_model
    assert isinstance(embed, RoleEmbedding)
    with patch("coa_serve.clients.bedrock.bedrock_session", return_value=session):
        assert embed._get_embedder().client is session.client.return_value


def test_the_toolkit_version_is_the_one_these_extension_points_were_checked_against():
    assert importlib.metadata.version("graphrag-lexical-graph") == EXPECTED_GRAPHRAG_LEXICAL_GRAPH_VERSION


def test_the_toolkit_retrieval_code_builds_no_bedrock_client_but_the_known_model_rerankers():
    root = Path(lexical_graph.__file__).parent
    pattern = re.compile(
        r"client\(\s*['\"]bedrock[-a-z]*['\"]|BedrockConverse\(|BedrockEmbedding\(|\.session\.client\("
    )
    sites = sorted(
        str(path.relative_to(root))
        for path in [*(root / "retrieval").rglob("*.py"), root / "lexical_graph_query_engine.py"]
        if pattern.search(path.read_text())
    )
    assert sites == ["retrieval/processors/rerank_statements.py", "retrieval/processors/rerank_topics.py"]


def test_serve_never_selects_the_toolkit_model_reranker():
    assert strategies._BENCHMARK_PROCESSOR_ARGS["reranker"] == "tfidf"


# The embedding's size, its lazy one-time build across threads, and the pickling check.
@pytest.mark.usefixtures("restore_graphrag_config")
def test_with_the_role_the_embedding_is_1024_dimensional_and_the_common_adapter_is_never_built(monkeypatch):
    monkeypatch.setenv(ROLE_ENV, ROLE)
    with patch("coa_serve.lexical.baseline_retriever.bedrock_session", return_value=MagicMock()):
        _retriever()
    assert isinstance(GraphRAGConfig.embed_model, RoleEmbedding)
    assert GraphRAGConfig.embed_model.embed_dimensions == 1024
    # Serve's lexical path no longer builds the common adapter at all (addendum 2: no default-chain fallback).
    assert not hasattr(baseline_retriever, "make_llama_index_embedding")


@pytest.mark.usefixtures("restore_graphrag_config")
def test_without_the_role_the_retriever_refuses_and_configures_nothing(monkeypatch):
    # An unset role fails the same typed way as role_embedder, in code.
    monkeypatch.delenv(ROLE_ENV, raising=False)
    before = (GraphRAGConfig._response_llm, GraphRAGConfig._extraction_llm, GraphRAGConfig._embed_model)
    with pytest.raises(BedrockRoleUnavailable):
        _retriever()
    assert (GraphRAGConfig._response_llm, GraphRAGConfig._extraction_llm, GraphRAGConfig._embed_model) == before


def test_without_the_role_the_factory_reports_lexical_unavailable(monkeypatch):
    monkeypatch.delenv(ROLE_ENV, raising=False)
    config = MagicMock(
        neptune_endpoint="g-abc1234567.us-east-1.neptune-graph.amazonaws.com",
        opensearch_endpoint="https://test.aoss.amazonaws.com",
        tier3_strategy="lexical-baseline",
    )
    assert build_lexical_retriever(config) is None


def test_racing_lexical_threads_build_one_role_embedder():
    embedding = RoleEmbedding(embed_model_id="us.cohere.embed-v4:0", embed_dimensions=1024, embed_region="us-west-2")
    built = []
    barrier = threading.Barrier(8)

    def slow_role_embedder(*args):
        built.append(args)
        time.sleep(0.05)
        return MagicMock()

    seen = []

    def access():
        barrier.wait()
        seen.append(embedding._get_embedder())

    with patch("coa_serve.lexical.role_embedding.role_embedder", side_effect=slow_role_embedder):
        threads = [threading.Thread(target=access) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert len(built) == 1
    assert len({id(e) for e in seen}) == 1


def test_a_fresh_role_embedding_pickles_and_rebuilds_through_role_embedder():
    embedding = RoleEmbedding(embed_model_id="us.cohere.embed-v4:0", embed_dimensions=1024, embed_region="us-west-2")
    copy = pickle.loads(pickle.dumps(embedding))
    with patch("coa_serve.lexical.role_embedding.role_embedder") as helper:
        assert copy._get_embedder() is helper.return_value
    helper.assert_called_once_with("us.cohere.embed-v4:0", "us-west-2", 1024)
