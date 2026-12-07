# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""First-use toolkit setup retains dedicated credentials and failure retry."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
from coa_serve.clients.bedrock_role import BedrockRoleUnavailable
from coa_serve.lexical import baseline_retriever as baseline

pytestmark = pytest.mark.unit


@pytest.fixture
def toolkit(monkeypatch):
    config_module = ModuleType("graphrag_toolkit.lexical_graph.config")
    config = SimpleNamespace()
    lexical_module = ModuleType("graphrag_toolkit.lexical_graph")
    lexical_module.GraphRAGConfig = config
    parent = ModuleType("graphrag_toolkit")
    parent.lexical_graph = lexical_module
    lexical_module.config = config_module
    monkeypatch.setitem(sys.modules, "graphrag_toolkit", parent)
    monkeypatch.setitem(sys.modules, "graphrag_toolkit.lexical_graph", lexical_module)
    monkeypatch.setitem(sys.modules, "graphrag_toolkit.lexical_graph.config", config_module)
    monkeypatch.setattr(baseline, "_graphrag_configured", False)
    # Stand in for main's former adapter, so the regression detects its use.
    fallback = Mock(return_value=object())
    monkeypatch.setattr(baseline, "make_llama_index_embedding", fallback, raising=False)
    return config, config_module, fallback


def test_first_use_configures_dedicated_models_once(toolkit, monkeypatch):
    config, module, fallback = toolkit
    role = Mock()
    monkeypatch.setattr(baseline, "_use_bedrock_role", role)
    baseline.BaselineLexicalRetriever(
        graph_store_uri="neptune-graph://g-test", vector_store_uri="aoss://https://test.aoss.amazonaws.com"
    )
    role.assert_not_called()
    baseline.ensure_graphrag_configured()
    baseline.ensure_graphrag_configured()
    role.assert_called_once_with(config)
    fallback.assert_not_called()
    assert config.embed_dimensions == 1024
    assert module.DEFAULT_RESPONSE_MODEL == baseline._ACTIVE_MODEL
    assert module.DEFAULT_EXTRACTION_MODEL == baseline._ACTIVE_MODEL


def test_unavailable_role_leaves_setup_retryable_and_never_uses_default_credentials(toolkit, monkeypatch):
    config, _, fallback = toolkit
    role = Mock(side_effect=BedrockRoleUnavailable("dedicated role unavailable"))
    monkeypatch.setattr(baseline, "_use_bedrock_role", role)
    with pytest.raises(BedrockRoleUnavailable, match="dedicated role unavailable"):
        baseline.ensure_graphrag_configured()
    assert baseline._graphrag_configured is False
    fallback.assert_not_called()
    role.side_effect = None
    baseline.ensure_graphrag_configured()
    assert baseline._graphrag_configured is True
    assert role.call_count == 2
    role.assert_called_with(config)
