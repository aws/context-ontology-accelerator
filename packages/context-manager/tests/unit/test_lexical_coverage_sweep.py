# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Cross-cutting unit coverage for the lexical retriever seams."""

from __future__ import annotations

import importlib
from unittest.mock import AsyncMock, patch

import pytest

from .lexical_helpers import (
    EXPECTED_GRAPHRAG_LEXICAL_GRAPH_VERSION,
    make_baseline_retriever,
    make_strategy_spec,
    make_synthesizer,
)

# Each design property maps to the co-located module(s) (and optionally ``module::ClassName``) that
# provide its unit-level coverage. The test below asserts every referent exists.
PROPERTY_TEST_MAPPING: dict[str, list[str]] = {
    "Property 1": [
        "test_lexical_baseline::TestGraphStoreUri",
        "test_lexical_baseline::TestBuildLexicalRetrieverStrategy",
        "test_lexical_coverage_sweep::TestGraphStoreUriSeams",
    ],
    "Property 2": [
        "test_strategies::TestResolveStrategyPrecedence",
        "test_models::TestRetrieverStrategyValidation",
        "test_strategy_wiring::TestRunTier3StrategyPrecedence",
    ],
    "Property 3": [
        "test_lexical_baseline::TestGetEngineTenantAndCaching",
    ],
    "Property 4": [
        "test_lexical_baseline::TestBaselineLexicalRetrieverRetrieve",
        "test_lexical_coverage_sweep::TestResolveBoundaryDegradation",
    ],
    "Property 5": [
        "test_lexical_baseline::TestMapResults",
    ],
    "Property 6": [
        "test_strategy_wiring::TestRunTier3HandRolledParity",
        "test_strategy_wiring::TestKnowledgeRetrieverHandRolledParity",
        "test_lexical_baseline::TestBuildLexicalRetriever",
    ],
    "Property 7": [
        "test_strategies::TestLazyImportInvariant",
        "test_lexical_coverage_sweep::TestVersionPinInvariant",
    ],
    "Property 8": [
        "test_strategies::TestStrategyRegistry",
        "test_config::TestLexicalRetrieverStrategyConfig",
    ],
}


@pytest.mark.unit
class TestDesignPropertyCoverageMapping:
    """Assert each design property has at least one existing unit-test
    referent, and that every referent (``module`` or ``module::Class``) actually
    resolves. This converts the coverage-tracking mapping into a live check so a
    renamed/removed test surfaces as a failure rather than silent rot."""

    def test_all_eight_properties_present(self):
        assert set(PROPERTY_TEST_MAPPING) == {f"Property {i}" for i in range(1, 9)}

    @pytest.mark.parametrize("prop", [f"Property {i}" for i in range(1, 9)])
    def test_property_has_at_least_one_referent(self, prop):
        assert PROPERTY_TEST_MAPPING[prop], f"{prop} has no unit-test referent"

    def test_every_referent_resolves(self):
        package = __name__.rsplit(".", 1)[0]  # tests.unit
        missing: list[str] = []
        for prop, referents in PROPERTY_TEST_MAPPING.items():
            for referent in referents:
                module_name, _, class_name = referent.partition("::")
                try:
                    module = importlib.import_module(f"{package}.{module_name}")
                except ModuleNotFoundError:
                    missing.append(f"{prop}: module {module_name} not found")
                    continue
                if class_name and not hasattr(module, class_name):
                    missing.append(f"{prop}: {module_name} has no {class_name}")
        assert not missing, "Stale property→test mapping referents:\n" + "\n".join(missing)


@pytest.mark.unit
class TestGraphStoreUriSeams:
    """Edge cases at the URI-derivation seam not covered by TestGraphStoreUri.

    TestGraphStoreUri already covers the happy NDB/NA/wss/host/prefix shapes;
    these target the *fallback* branches in ``_graph_store_uri`` /
    ``_is_neptune_analytics`` (an unrecognized NA endpoint falls back to the NDB
    form) and host-normalization edges.
    """

    def test_na_prefix_without_extractable_graph_id_falls_back_to_cleaned(self):
        """A ``neptune-graph://`` URI whose tail is not a ``g-…`` id still yields
        a well-formed ``neptune-graph://<cleaned>`` rather than crashing — the
        defensive fallback branch in ``_graph_store_uri``."""
        from coa_serve.clients.factory import _graph_store_uri

        uri = _graph_store_uri("neptune-graph://my-custom-graph-name")
        assert uri == "neptune-graph://my-custom-graph-name"

    def test_unrecognized_endpoint_falls_back_to_ndb_form(self):
        """An endpoint matching no NA signal degrades to the NDB URI form."""
        from coa_serve.clients.factory import _graph_store_uri

        uri = _graph_store_uri("some-internal-host.example.com")
        assert uri == "neptune-db://some-internal-host.example.com:8182"

    def test_ndb_host_trailing_slash_is_normalized(self):
        """A trailing slash on an NDB endpoint is stripped before the host:port
        is assembled (no empty path segment leaks into the URI)."""
        from coa_serve.clients.factory import _graph_store_uri

        uri = _graph_store_uri("https://cluster.us-east-1.neptune.amazonaws.com/")
        assert uri == "neptune-db://cluster.us-east-1.neptune.amazonaws.com:8182"

    def test_ndb_endpoint_with_port_8182_is_not_neptune_analytics(self):
        """An endpoint carrying an explicit ``:8182`` NDB port is treated as NDB
        even when a valid ``g-…`` graph-id substring is present — the port
        disambiguates it away from the NA branch."""
        from coa_serve.clients.factory import _is_neptune_analytics

        assert _is_neptune_analytics("g-abc1234567.host.example.com:8182") is False

    def test_bare_na_graph_id_detected(self):
        """A bare ``g-…`` id (no host, no scheme, no port) is detected as NA."""
        from coa_serve.clients.factory import _is_neptune_analytics

        assert _is_neptune_analytics("g-abc1234567") is True

    @pytest.mark.parametrize(
        "endpoint",
        [
            "g-abc1234567.us-east-1.neptune-graph.amazonaws.com",
            "https://g-abc1234567.us-east-1.neptune-graph.amazonaws.com",
            "neptune-graph.amazonaws.com",
        ],
    )
    def test_real_na_hosts_detected(self, endpoint):
        from coa_serve.clients.factory import _is_neptune_analytics

        assert _is_neptune_analytics(endpoint) is True

    @pytest.mark.parametrize(
        "endpoint",
        [
            # Suffix-extension look-alike: the real host is other.test.
            "https://neptune-graph.amazonaws.com.other.test/graph",
            # Service host present only in the path.
            "https://other.test/neptune-graph.amazonaws.com",
            # Label-boundary look-alike (not a ".neptune-graph…" subdomain).
            "https://evilneptune-graph.amazonaws.com/graph",
        ],
    )
    def test_na_host_match_is_anchored_to_the_host(self, endpoint):
        """A substring test would route these to the Neptune Analytics client.

        These carry no ``g-…`` graph-id, so with a host-anchored check they fall
        through to the NDB branch instead of selecting the wrong backend.
        """
        from coa_serve.clients.factory import _is_neptune_analytics

        assert _is_neptune_analytics(endpoint) is False


@pytest.mark.unit
class TestResolveBoundaryDegradation:
    """The defensive ``try/except`` seam in ``_resolve_via_lexical``.

    The retriever-level timeout/degradation is covered in test_lexical_baseline.
    This covers the second layer: even if the lexical retriever
    raises an *unhandled* exception (rather than returning an empty result), the
    Tier-3 resolve must still succeed with empties + an error trace step, never
    propagating the failure out of Tier 3.
    """

    async def test_unexpected_raise_from_retrieve_degrades_to_empties(self):
        from coa_serve.lexical.strategies import RetrieverStrategy
        from coa_serve.tier3.knowledge_retriever import (
            KnowledgeRetriever,
            Tier3Result,
        )

        mock_lexical = AsyncMock()
        mock_lexical.retrieve.side_effect = RuntimeError("toolkit blew up")

        retriever = KnowledgeRetriever(
            vector_retriever=None,
            graph_traverser=None,
            synthesizer=make_synthesizer(answer="degraded answer"),
            lexical_retriever=mock_lexical,
        )

        result = await retriever.resolve("q", "ns", retriever_strategy=RetrieverStrategy.CHUNK_BASED_SEMANTIC)

        # Tier 3 still resolved (did not raise) with empty supporting content.
        assert isinstance(result, Tier3Result)
        assert result.supporting_content == ()
        assert result.graph_context == ()
        assert result.synthesized_answer == "degraded answer"
        # An error trace step attributes the lexical failure.
        lexical_steps = [s for s in result.trace_steps if s["step"] == "lexical_baseline_retrieve"]
        assert lexical_steps
        assert lexical_steps[0]["status"] == "error"

    async def test_unexpected_raise_records_strategy_in_error_detail(self):
        """When a strategy was resolved, the resolve-boundary error trace detail
        attributes it (so logs/eval can still attribute the failed attempt)."""
        from coa_serve.lexical.strategies import RetrieverStrategy
        from coa_serve.tier3.knowledge_retriever import KnowledgeRetriever

        mock_lexical = AsyncMock()
        mock_lexical.retrieve.side_effect = RuntimeError("boom")

        retriever = KnowledgeRetriever(
            vector_retriever=None,
            graph_traverser=None,
            synthesizer=make_synthesizer(),
            lexical_retriever=mock_lexical,
        )

        result = await retriever.resolve("q", "ns", retriever_strategy=RetrieverStrategy.TRAVERSAL)

        lexical_steps = [s for s in result.trace_steps if s["step"] == "lexical_baseline_retrieve"]
        assert lexical_steps[0]["status"] == "error"
        assert "strategy=traversal" in lexical_steps[0]["detail"]


@pytest.mark.unit
class TestVersionPinInvariant:
    """``graphrag-lexical-graph`` stays pinned to the version below (in sync
    with kg-build's requirements.txt, the root ``uv.lock``, and
    context-manager's own pin). No prior unit test asserted the pin; a silent
    bump would break reader/builder version parity."""

    def test_graphrag_lexical_graph_pinned_to_expected_version(self):
        from importlib.metadata import version

        assert version("graphrag-lexical-graph") == EXPECTED_GRAPHRAG_LEXICAL_GRAPH_VERSION


@pytest.mark.unit
class TestStrategyBuildEngineSeam:
    """The seam between the strategy registry's ``build_engine`` callable and the
    adapter's ``_get_engine`` cache: a custom spec's ``build_engine`` is invoked
    with the derived ``tenant_id`` and its return value is what gets cached.

    test_lexical_baseline covers this for the *registry* specs (via the toolkit
    factory mocks); this covers it for an arbitrary ``StrategySpec`` through the
    shared ``make_strategy_spec`` factory, proving the adapter is agnostic to how
    a spec builds its engine (no toolkit import needed)."""

    def test_get_engine_invokes_spec_build_engine_with_tenant_id(self):
        from coa_common.constants import to_graphrag_tenant_id

        calls: list[dict] = []

        def fake_build_engine(graph_store, vector_store, *, tenant_id, filter_config=None):
            calls.append(
                {
                    "graph_store": graph_store,
                    "vector_store": vector_store,
                    "tenant_id": tenant_id,
                    "filter_config": filter_config,
                }
            )
            return f"engine-for-{tenant_id}"

        spec = make_strategy_spec(build_engine=fake_build_engine)
        retriever = make_baseline_retriever(strategy=spec)
        namespace = "550e8400-e29b-41d4-a716-446655440000"

        # Patch only the storage factories (lazily imported inside _get_engine);
        # the spec's build_engine is our stub, so no graphrag engine is built.
        with (
            patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory"),
            patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
        ):
            engine = retriever._get_engine(namespace, spec)

        expected_tenant = to_graphrag_tenant_id(namespace)
        assert engine == f"engine-for-{expected_tenant}"
        assert len(calls) == 1
        assert calls[0]["tenant_id"] == expected_tenant
        # Without a committed-run view the engine is built unfiltered.
        assert calls[0]["filter_config"] is None
        # Cached under (tenant_id, strategy.name).
        assert (expected_tenant, spec.name) in retriever._engines

    def test_make_strategy_spec_defaults_to_registry_spec(self):
        """Sanity: the shared factory returns the real registry spec when not
        overridden (so suites reusing it exercise the shipping spec)."""
        from coa_serve.lexical.strategies import (
            DEFAULT_SPEC,
            RetrieverStrategy,
        )

        assert make_strategy_spec() is DEFAULT_SPEC
        assert make_strategy_spec(RetrieverStrategy.TRAVERSAL).name is RetrieverStrategy.TRAVERSAL


@pytest.mark.unit
class TestSharedHelperIntegrity:
    """Guard the shared helpers the co-located suites rely on."""

    def test_endpoint_constants_match_derived_uris(self):
        """The NDB/NA endpoint fixtures agree with the factory's actual output,
        so suites asserting against the constants stay truthful."""
        from coa_serve.clients.factory import _graph_store_uri

        from .lexical_helpers import (
            NA_ENDPOINT,
            NA_GRAPH_STORE_URI,
            NDB_ENDPOINT,
            NDB_GRAPH_STORE_URI,
        )

        assert _graph_store_uri(NDB_ENDPOINT) == NDB_GRAPH_STORE_URI
        assert _graph_store_uri(NA_ENDPOINT) == NA_GRAPH_STORE_URI
