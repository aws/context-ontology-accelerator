# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every serve model path refuses the same way without the dedicated role.

``MODEL_PATHS`` lists each path serve calls Bedrock or AgentCore Memory through. With ``COA_BEDROCK_ROLE_ARN``
unset, each must end in the same refusal (``BedrockRoleUnavailable``, or the path's typed "unavailable" result),
build no Bedrock client and send nothing. ``SITES`` pins where serve's source builds such clients, so a NEW path
fails here until it is listed in both. The ambient chain has fake keys; every HTTP send is refused.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

import botocore.endpoint
import botocore.session
import coa_serve
import pytest
from coa_serve import main
from coa_serve.agents.sql_agent import SqlAgent
from coa_serve.clients import bedrock_role, factory
from coa_serve.clients.bedrock import BedrockLLMClient
from coa_serve.clients.bedrock_role import ROLE_ENV, BedrockRoleUnavailable
from coa_serve.lexical import baseline_retriever
from coa_serve.lexical.baseline_retriever import BaselineLexicalRetriever
from coa_serve.session import SessionManager
from graphrag_toolkit.lexical_graph import GraphRAGConfig

pytestmark = pytest.mark.unit

UNAVAILABLE = "unavailable"
BEDROCK_SERVICES = {"bedrock", "bedrock-runtime", "bedrock-agent-runtime", "bedrock-agentcore"}
MESSAGES = [{"role": "user", "content": [{"text": "how many households"}]}]


def _llm():
    client = BedrockLLMClient(model_id="us.anthropic.claude-sonnet-5", region="us-west-2")
    return client._get_client().converse(modelId="us.anthropic.claude-sonnet-5", messages=MESSAGES)


def _query_embedding():
    client = BedrockLLMClient(model_id="us.anthropic.claude-sonnet-5", region="us-west-2")
    return client._embedder.embed_query("how many households")


def _sql_agent():
    agent = SqlAgent(
        catalog=MagicMock(), authoring=MagicMock(), execution=MagicMock(), region="us-west-2", model_id="m"
    )
    outcome = asyncio.run(agent.run("how many households", namespace="ns", profile={"userId": "u"}))
    return UNAVAILABLE if outcome.unavailable else outcome


def _memory():
    return SessionManager(memory_id="coa_dev_mem-AbCdEf1234", region="us-west-2")


def _serve_memory():
    manager = main._build_session_manager(MagicMock(memory_id="coa_dev_mem-AbCdEf1234", bedrock_region="us-west-2"))
    return UNAVAILABLE if manager is None else manager


def _lexical():
    BaselineLexicalRetriever(
        graph_store_uri="neptune-graph://g-test", vector_store_uri="aoss://https://t.aoss.amazonaws.com"
    )
    baseline_retriever.ensure_graphrag_configured()
    return GraphRAGConfig.response_llm.complete("how many households")


def _lexical_factory():
    config = MagicMock(neptune_endpoint="g-test", opensearch_endpoint="https://t.aoss.amazonaws.com")
    retriever = factory.build_lexical_retriever(config)
    return UNAVAILABLE if retriever is None else retriever


MODEL_PATHS = {
    "llm": _llm,
    "query_embedding": _query_embedding,
    "sql_agent": _sql_agent,
    "memory": _memory,
    "serve_memory": _serve_memory,
    "lexical": _lexical,
    "lexical_factory": _lexical_factory,
}

# Where serve's source builds a Bedrock/AgentCore client or model, found by an AST walk: any
# *.client(...) / *.create_client(...) whose service (positional or service_name=) is a "bedrock*" literal;
# any Agent(...) call (strands builds a default BedrockModel on the default chain when no model= is given);
# any call of a named Bedrock/Memory constructor, or one passed along as an argument (as in _role_model).
CLIENT_FACTORIES = {"client", "create_client"}
NAMED_CONSTRUCTORS = {
    "BedrockModel",
    "MemorySessionManager",
    "BedrockConverse",
    "BedrockEmbedder",
    "make_llama_index_embedding",
    "GuardrailScreener",
}


def _called_name(node: ast.Call) -> str | None:
    func = node.func
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None


def _bedrock_service(node: ast.Call) -> bool:
    args = [*node.args[:1], *(k.value for k in node.keywords if k.arg == "service_name")]
    return any(isinstance(a, ast.Constant) and str(a.value).startswith("bedrock") for a in args)


def _sites(tree: ast.AST) -> int:
    count = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _called_name(node)
        passed = [a for a in [*node.args, *(k.value for k in node.keywords)] if isinstance(a, ast.Name)]
        count += (name in CLIENT_FACTORIES and _bedrock_service(node)) or name in {"Agent", *NAMED_CONSTRUCTORS}
        count += sum(a.id in NAMED_CONSTRUCTORS for a in passed)
    return count


SITES = {
    "agents/sql_agent.py": (2, "sql_agent"),
    # role_screener: ApplyGuardrail on the dedicated Bedrock role, not a model path.
    "clients/bedrock.py": (3, "llm, query_embedding, not a model path: guardrail screener"),
    "lexical/baseline_retriever.py": (2, "lexical, lexical_factory"),
    # main's LLM-usage patch reads and replaces BedrockConverse's methods; it builds no client: not a model path.
    "lexical/graphrag_patches.py": (2, "not a model path: patches BedrockConverse.chat to count usage"),
    "session.py": (1, "memory, serve_memory"),
}


@pytest.fixture
def isolated(monkeypatch):
    """No role, fake ambient keys, every Bedrock client recorded and every HTTP send refused."""
    monkeypatch.delenv(ROLE_ENV, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAAMBIENTPARITY000")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret")
    bedrock_role.reset_cache()
    monkeypatch.setattr(baseline_retriever, "_graphrag_configured", False)
    saved = (GraphRAGConfig._response_llm, GraphRAGConfig._extraction_llm, GraphRAGConfig._embed_model)
    built: list[str] = []
    sent: list[str] = []
    create = botocore.session.Session.create_client

    def recording_create(self, service_name, *args, **kwargs):
        if service_name in BEDROCK_SERVICES:
            built.append(service_name)
        return create(self, service_name, *args, **kwargs)

    def refuse_send(self, request):
        sent.append(request.url)
        raise ConnectionError(f"parity: send refused {request.url}")

    with (
        patch.object(botocore.session.Session, "create_client", recording_create),
        patch.object(botocore.endpoint.Endpoint, "_send", refuse_send),
    ):
        yield built, sent
    GraphRAGConfig._response_llm, GraphRAGConfig._extraction_llm, GraphRAGConfig._embed_model = saved
    bedrock_role.reset_cache()


@pytest.mark.parametrize("name", sorted(MODEL_PATHS))
def test_without_the_role_every_model_path_refuses_the_same_way(name, isolated):
    built, sent = isolated
    try:
        result = MODEL_PATHS[name]()
    except BedrockRoleUnavailable:
        result = UNAVAILABLE
    assert result == UNAVAILABLE, f"{name}: {result!r}"
    assert built == [], f"{name} built Bedrock clients {built}"
    assert sent == [], f"{name} sent {sent}"


def test_every_bedrock_client_site_in_serve_is_listed_with_its_model_paths():
    root = Path(coa_serve.__file__).parent
    counts = {str(path.relative_to(root)): _sites(ast.parse(path.read_text())) for path in sorted(root.rglob("*.py"))}
    found = {site: count for site, count in counts.items() if count}
    assert found == {site: count for site, (count, _paths) in SITES.items()}
    covered = {p.strip() for _count, paths in SITES.values() for p in paths.split(",") if p.strip() in MODEL_PATHS}
    assert covered == set(MODEL_PATHS)
