# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared test fixtures for serve unit tests."""

from __future__ import annotations

SEED_METRICS_FINANCE = [
    {
        "metric_id": "m-revenue",
        "name": "total_revenue",
        "display_name": "Total Revenue",
        "description": "Total revenue across all channels",
        "sql_template": "SELECT SUM(amount) AS total_revenue FROM orders",
        "dimensions": ["channel", "region"],
        "synonyms": ["revenue", "sales total"],
        "namespace": "finance",
        "data_source_id": "ds-orders",
        "columns": ["total_revenue"],
    },
    {
        "metric_id": "m-cost",
        "name": "total_cost",
        "display_name": "Total Cost",
        "description": "Total cost from all expense categories",
        "sql_template": "SELECT SUM(cost) FROM expenses",
        "dimensions": [],
        "synonyms": ["cost", "expenses"],
        "namespace": "finance",
        "data_source_id": "ds-expenses",
        "columns": ["total_cost"],
    },
]

SEED_METRICS_INSURANCE = [
    {
        "metric_id": "m-claims",
        "name": "claims_count",
        "display_name": "Claims Count",
        "description": "Number of insurance claims filed",
        "sql_template": "SELECT COUNT(*) AS claims_count FROM claims",
        "dimensions": ["status", "type"],
        "synonyms": ["number of claims", "claim count"],
        "namespace": "insurance",
        "data_source_id": "ds-claims",
        "columns": ["claims_count"],
    },
    {
        "metric_id": "m-premium",
        "name": "total_premium",
        "display_name": "Total Premium",
        "description": "Total premium collected",
        "sql_template": "SELECT SUM(premium) AS total_premium FROM policies",
        "dimensions": ["risk_tier"],
        "synonyms": ["premium amount", "premium total"],
        "namespace": "insurance",
        "data_source_id": "ds-policies",
        "columns": ["total_premium"],
    },
]

SEED_METRICS_ALL = SEED_METRICS_FINANCE + SEED_METRICS_INSURANCE


# ── Lexical-baseline shared fixtures (tasks 1.a–9) ──────────────────
#
# Thin pytest-fixture wrappers over ``tests/unit/lexical_helpers.py`` so the
# co-located lexical suites can inject one source of truth for the StrategySpec
# factory, NDB/NA endpoint constants, and the fake toolkit-node builder. The
# helpers remain importable as plain functions for inline use; these fixtures
# are provided for ergonomic injection. Importing the helpers does NOT import
# graphrag_toolkit (botocore sync-only invariant).

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from graphrag_toolkit.lexical_graph import GraphRAGConfig

from .lexical_helpers import (  # noqa: E402
    AOSS_ENDPOINT,
    AOSS_VECTOR_STORE_URI,
    NA_ENDPOINT,
    NA_GRAPH_ID,
    NA_GRAPH_STORE_URI,
    NDB_ENDPOINT,
    NDB_GRAPH_STORE_URI,
)
from .lexical_helpers import entity_contexts as _entity_contexts  # noqa: E402
from .lexical_helpers import make_strategy_spec as _make_strategy_spec  # noqa: E402
from .lexical_helpers import make_toolkit_node as _make_toolkit_node  # noqa: E402
from .lexical_helpers import source_metadata as _source_metadata  # noqa: E402


class StubTableColumnCatalog:
    """A scan-column catalog with fixed lists, recording which tables were asked for.

    ``load_blocking`` mirrors production: on a running event loop with nothing
    published for the request it returns ``{}`` rather than its lists, because the
    real catalog refuses to fetch on the loop thread (``table_columns_unpublished_on_loop``).
    An async test that relies on the lists therefore has to publish a scope, the
    same way every request path does — otherwise it would pass whether or not the
    path under test publishes one.
    """

    def __init__(self, columns: dict[str, set[str] | frozenset[str]] | None = None) -> None:
        self.columns = {key.lower(): frozenset(value) for key, value in (columns or {}).items()}
        self.requests: list[frozenset[str]] = []

    def _select(self, tables: frozenset[str]) -> dict[str, frozenset[str]]:
        self.requests.append(frozenset(tables))
        return {key: cols for key, cols in self.columns.items() if key.rsplit(".", 1)[-1] in tables}

    async def load(
        self, namespace: str, tables: frozenset[str], timeout_s: float | None = None
    ) -> dict[str, frozenset[str]]:
        return self._select(tables) if tables else {}

    def load_blocking(self, namespace: str, tables: frozenset[str]) -> dict[str, frozenset[str]]:
        import asyncio

        from coa_serve.tier2.table_columns import request_table_columns

        if not tables:
            return {}
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return self._select(tables)
        published = request_table_columns(namespace)
        return dict(published) if published is not None else {}


@pytest.fixture(autouse=True)
def _no_scan_columns(monkeypatch: pytest.MonkeyPatch) -> StubTableColumnCatalog:
    """No unit test reaches DataZone: the scan-column catalog is empty unless a test installs lists."""
    from coa_serve.tier2 import table_columns

    stub = StubTableColumnCatalog()
    monkeypatch.setattr(table_columns, "_catalog", stub)
    return stub


@pytest.fixture
def scan_columns(monkeypatch: pytest.MonkeyPatch):
    """Install scan-column lists (``{"schema.table": {cols}}``) for the test; returns the stub catalog."""
    from coa_serve.tier2 import table_columns

    def install(columns: dict[str, set[str] | frozenset[str]]) -> StubTableColumnCatalog:
        stub = StubTableColumnCatalog(columns)
        monkeypatch.setattr(table_columns, "_catalog", stub)
        return stub

    return install


@pytest.fixture(autouse=True)
def _empty_metric_identity_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shared graph index is empty in boundary tests unless a test supplies its own transport."""
    from coa_serve import main

    graph = MagicMock()
    graph.query = AsyncMock(return_value=[])
    monkeypatch.setattr(main, "_metric_grant_graph", graph)


@pytest.fixture
def strategy_spec_factory():
    """Factory fixture returning ``StrategySpec`` instances (registry-backed)."""
    return _make_strategy_spec


@pytest.fixture
def toolkit_node_factory():
    """Factory fixture for fake toolkit ``NodeWithScore`` objects."""
    return _make_toolkit_node


@pytest.fixture
def source_metadata_factory():
    """Factory fixture for the nested toolkit ``Source`` metadata shape."""
    return _source_metadata


@pytest.fixture
def entity_contexts_factory():
    """Factory fixture for the nested toolkit ``EntityContexts`` metadata shape."""
    return _entity_contexts


@pytest.fixture
def ndb_endpoint():
    """A representative Neptune Database endpoint + its derived graph-store URI."""
    return {"endpoint": NDB_ENDPOINT, "graph_store_uri": NDB_GRAPH_STORE_URI}


@pytest.fixture
def na_endpoint():
    """A representative Neptune Analytics endpoint + its derived graph-store URI."""
    return {
        "endpoint": NA_ENDPOINT,
        "graph_id": NA_GRAPH_ID,
        "graph_store_uri": NA_GRAPH_STORE_URI,
    }


@pytest.fixture
def aoss_endpoint():
    """A representative AOSS endpoint + its derived vector-store URI."""
    return {"endpoint": AOSS_ENDPOINT, "vector_store_uri": AOSS_VECTOR_STORE_URI}


@pytest.fixture(autouse=True)
def _platform_catalog_cluster(monkeypatch):
    """Serve refuses graph sources on COA's own catalog cluster and reads none when it is not named. Unit tests
    name one that no test source uses; a test that checks the refusal sets its own."""
    if not os.environ.get("NEPTUNE_ENDPOINT"):
        monkeypatch.setenv("NEPTUNE_ENDPOINT", "coa-unit-platform.cluster-unit0.us-east-1.neptune.amazonaws.com")


@pytest.fixture
def bind_run_view():
    """Bind a request scope whose committed-run view is ``view``; unbound after the test.

    Usage: ``bind_run_view(view, namespace=NS)``. Returns the list of namespaces
    the scope was asked to read, so a test can check the view was read once.
    """
    from coa_serve.run_scope import bind_run_scope, unbind_run_scope

    reads: list[str] = []

    def bind(view, *, namespace: str):
        async def read(requested: str):
            reads.append(requested)
            return view

        bind_run_scope(namespace, read)
        return reads

    yield bind
    unbind_run_scope()


@pytest.fixture
def on_demand_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """For tests of the checks a deployment may switch on: on-demand catalogs and the counted checks."""
    monkeypatch.setenv("SERVE_SPARQL_CATALOG_SCHEDULED", "false")
    monkeypatch.setenv("SERVE_SPARQL_RESTATED_CHECK", "true")
    monkeypatch.setenv("SERVE_SPARQL_SELECTIVITY_ENABLED", "true")


# The lexical retriever refuses without its dedicated Bedrock role. The modules
# that build one test its retrieval, not its credentials: give them a role and a stand-in session (never AWS), and
# put the toolkit's global config back afterwards. test_lexical_bedrock_role tests the role itself, so is not listed.
_LEXICAL_ROLE_MODULES = frozenset(
    {
        "test_lexical_baseline",
        "test_lexical_coverage_sweep",
        "test_lexical_e2e",
        "test_lexical_engine_cache",
        "test_strategy_wiring",
        "test_tier3_agentic_factory",
        "test_tier3_knowledge_retriever",
    }
)


@pytest.fixture(autouse=True)
def _body_identity_for_unit_tests(monkeypatch):
    """Unit tests call the entrypoint as a local run does, naming the caller in ``profile``:
    serve trusts the body only with ALLOW_BODY_IDENTITY=true. A test of the refusal unsets it.
    A local run has none of the platform variables that make serve refuse the switch at startup,
    nor the serve image's COA_SERVE_LISTEN_ALL, so they are cleared too (a CI runner on ECS or
    Lambda, or a shell that exported the marker, would otherwise trip the import)."""
    from coa_serve import identity

    monkeypatch.setenv("ALLOW_BODY_IDENTITY", "true")
    for name in ("AWS_EXECUTION_ENV", identity.IMAGE_MARKER, *identity._DEPLOYED_RUNTIME_MARKERS):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _platform_catalog_cluster(monkeypatch):
    """Serve refuses graph sources on COA's own catalog cluster and reads none when it is not named. Unit tests
    name one that no test source uses; a test that checks the refusal sets its own."""
    if not os.environ.get("NEPTUNE_ENDPOINT"):
        monkeypatch.setenv("NEPTUNE_ENDPOINT", "coa-unit-platform.cluster-unit0.us-east-1.neptune.amazonaws.com")


@pytest.fixture(autouse=True)
def _lexical_bedrock_role(request, monkeypatch):
    if request.module.__name__.rsplit(".", 1)[-1] not in _LEXICAL_ROLE_MODULES:
        yield
        return
    saved = (GraphRAGConfig._response_llm, GraphRAGConfig._extraction_llm, GraphRAGConfig._embed_model)
    monkeypatch.setenv("COA_BEDROCK_ROLE_ARN", "arn:aws:iam::123456789012:role/coa-test-serve-bedrock")
    with patch("coa_serve.lexical.baseline_retriever.bedrock_session", return_value=MagicMock()):
        yield
    GraphRAGConfig._response_llm, GraphRAGConfig._extraction_llm, GraphRAGConfig._embed_model = saved
