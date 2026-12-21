# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for execution tools (query, translate_sparql, rag_retrieval, graph_traversal).

Execution tools invoke the Context Manager via ContextManagerClient.invoke().
These tests mock the CM client to verify correct payload construction.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from coa_mcp.tools.execution import QUERY_TIMEOUT_MS_MAX, RequestValidationError
from coa_mcp.tools.execution import execute_graph_traversal as _execute_graph_traversal
from coa_mcp.tools.execution import execute_query as _execute_query
from coa_mcp.tools.execution import execute_rag_retrieval as _execute_rag_retrieval
from coa_mcp.tools.execution import execute_translate_sparql as _execute_translate_sparql

_REQUEST_ID = "req-test"


async def execute_query(*args, request_id: str = _REQUEST_ID, **kwargs):
    return await _execute_query(*args, request_id=request_id, **kwargs)


async def execute_translate_sparql(*args, request_id: str = _REQUEST_ID, **kwargs):
    return await _execute_translate_sparql(*args, request_id=request_id, **kwargs)


async def execute_rag_retrieval(*args, request_id: str = _REQUEST_ID, **kwargs):
    return await _execute_rag_retrieval(*args, request_id=request_id, **kwargs)


async def execute_graph_traversal(*args, request_id: str = _REQUEST_ID, **kwargs):
    return await _execute_graph_traversal(*args, request_id=request_id, **kwargs)


@pytest.fixture
def mock_cm():
    """Mock ContextManagerClient with async invoke."""
    cm = AsyncMock()
    cm.invoke = AsyncMock(
        return_value={
            "result": {
                "tier": 2,
                "confidence": {"score": 0.85, "rationale": "ontology match"},
                "resultRows": [{"region": "us-east-1", "revenue": "1234567"}],
                "trace": [
                    {"step": "vector_search", "status": "success", "durationMs": 45},
                    {"step": "nl_to_sparql", "status": "success", "durationMs": 1200},
                ],
            }
        }
    )
    return cm


@pytest.fixture
def profile():
    return {"namespace": "sales", "userId": "user1", "globalRoles": ["viewer"]}


@pytest.mark.unit
class TestExecuteQuery:
    """Tests for the query execution tool."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", [None, False, True])
    async def test_name_catalog_does_not_change_identity_or_runtime_session(self, mock_cm, profile, value):
        await execute_query(
            mock_cm, "which names?", "sales", profile, "token", name_catalog=value, runtime_session_id="scoped-session"
        )
        payload, token = mock_cm.invoke.call_args.args
        assert token == "token"
        assert payload["profile"]["userId"] == profile["userId"]
        assert mock_cm.invoke.call_args.kwargs["runtime_session_id"] == "scoped-session"
        if value is None:
            assert "nameCatalog" not in payload["options"]
        else:
            assert payload["options"]["nameCatalog"] is value

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", ["false", 0, 1, [], {}])
    async def test_invalid_name_catalog_never_invokes_context_manager(self, mock_cm, profile, value):
        with pytest.raises(ValueError, match="nameCatalog"):
            await execute_query(mock_cm, "q", "sales", profile, "token", name_catalog=value)
        mock_cm.invoke.assert_not_called()

    @pytest.mark.asyncio
    async def test_invokes_cm_with_correct_payload(self, mock_cm, profile):
        await execute_query(mock_cm, "what is revenue by region?", "sales", profile, "my-token")
        mock_cm.invoke.assert_called_once()
        payload, token = mock_cm.invoke.call_args[0]
        assert payload["query"] == "what is revenue by region?"
        assert payload["namespace"] == "sales"
        assert payload["requestId"] == _REQUEST_ID
        assert token == "my-token"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("kwargs", "options"),
        [
            ({}, {}),
            ({"allow_clarification": False}, {"allowClarification": False}),
            ({"allow_clarification": True}, {"allowClarification": True}),
            ({"answers_clarification": {"id": "clr_1"}}, {"answersClarification": {"id": "clr_1"}}),
            (
                {"answers_clarification": {"id": "clr_1", "text": "the net one"}},
                {"answersClarification": {"id": "clr_1", "text": "the net one"}},
            ),
        ],
    )
    async def test_forwards_clarification_options_only_when_given(self, mock_cm, profile, kwargs, options):
        await execute_query(mock_cm, "revenue?", "sales", profile, "tok", **kwargs)
        sent = mock_cm.invoke.call_args[0][0]["options"]
        assert {k: v for k, v in sent.items() if "larification" in k} == options

    @pytest.mark.asyncio
    async def test_returns_a_clarification_unchanged(self, mock_cm, profile):
        clarification = {
            "clarificationId": "clr_1",
            "question": "Which revenue?",
            "options": [{"id": "1", "label": "Net", "query": "net?"}, {"id": "2", "label": "Gross", "query": "gross?"}],
        }
        mock_cm.invoke.return_value = {"result": {"tier": 0, "clarification": clarification}, "requestId": "r"}
        result = await execute_query(mock_cm, "revenue?", "sales", profile, "tok")
        assert result["result"]["clarification"] == clarification

    @pytest.mark.asyncio
    async def test_returns_query_result_envelope(self, mock_cm, profile):
        """Response is the Smithy ``Query`` envelope ``{result, requestId, sessionId}``."""
        mock_cm.invoke.return_value = {
            "result": {
                "tier": 2,
                "confidence": {"score": 0.85, "rationale": "ontology match"},
                "resultRows": [{"region": "us-east-1", "revenue": "1234567"}],
                "trace": [
                    {"step": "vector_search", "status": "success", "durationMs": 45},
                    {"step": "nl_to_sparql", "status": "success", "durationMs": 1200},
                ],
            },
            "requestId": "req-abc",
            "sessionId": "sess-xyz",
        }
        result = await execute_query(mock_cm, "revenue", "sales", profile, "tok")
        assert result["result"]["tier"] == 2
        assert result["result"]["confidence"]["score"] == 0.85
        assert len(result["result"]["trace"]) == 2
        assert result["requestId"] == "req-abc"
        assert result["sessionId"] == "sess-xyz"

    @pytest.mark.asyncio
    async def test_flat_cm_response_wrapped_into_envelope(self, mock_cm, profile):
        """A flat CM dict is wrapped in the envelope; missing ids are ``None``."""
        mock_cm.invoke.return_value = {
            "tier": 1,
            "confidence": {"score": 1.0, "rationale": "metric"},
            "resultRows": [],
        }
        result = await execute_query(mock_cm, "test", "ns", profile, "tok")
        assert result["result"]["tier"] == 1
        assert result["requestId"] is None
        assert result["sessionId"] is None

    @pytest.mark.asyncio
    async def test_tier_override_passed(self, mock_cm, profile):
        await execute_query(mock_cm, "test", "ns", profile, "tok", tier_override=1)
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["options"]["tierOverride"] == 1

    @pytest.mark.asyncio
    async def test_max_results_capped_at_10000(self, mock_cm, profile):
        await execute_query(mock_cm, "test", "ns", profile, "tok", max_results=99999)
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["options"]["maxResults"] == 10000

    @pytest.mark.asyncio
    async def test_include_supporting_false(self, mock_cm, profile):
        await execute_query(mock_cm, "test", "ns", profile, "tok", include_supporting=False)
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["options"]["includeSupporting"] is False

    @pytest.mark.asyncio
    async def test_execute_false_translates_only(self, mock_cm, profile):
        """Smithy input parity: ``execute=False`` short-circuits to translate-only,
        matching data-layer's Query operation behavior."""
        await execute_query(mock_cm, "test", "ns", profile, "tok", execute=False)
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["options"]["execute"] is False

    @pytest.mark.asyncio
    async def test_dimensions_and_mode_forwarded(self, mock_cm, profile):
        """``dimensions`` and ``mode`` reach the CM payload. ``dimensions`` is normalized from
        the Smithy list-of-DimensionFilter wire shape into the ``{name: value}``
        mapping CM's Tier-1 resolver expects — reverting this normalization
        500s every dimensioned Tier-1 query with ``AttributeError`` on
        ``.items()``.
        """
        await execute_query(
            mock_cm,
            "test",
            "ns",
            profile,
            "tok",
            mode="deep-reasoning",
            dimensions=[{"name": "region", "value": "us-east"}],
        )
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["options"]["mode"] == "deep-reasoning"
        assert payload["options"]["dimensions"] == {"region": "us-east"}
        # timeoutMs is absent when the caller does not supply it (default None).
        assert "timeoutMs" not in payload["options"]

    @pytest.mark.asyncio
    async def test_dimensions_operator_field_is_dropped(self, mock_cm, profile):
        """CM's Tier-1 ``substitute_dimensions`` supports equality only. The
        Smithy DimensionFilter may carry an ``operator`` field; it must be
        dropped rather than forwarded, or the resolver silently applies the
        wrong filter."""
        await execute_query(
            mock_cm,
            "test",
            "ns",
            profile,
            "tok",
            dimensions=[{"name": "region", "value": "us-east", "operator": "!="}],
        )
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["options"]["dimensions"] == {"region": "us-east"}

    @pytest.mark.asyncio
    async def test_empty_dimensions_list_is_not_forwarded(self, mock_cm, profile):
        """An empty list normalises to an empty dict; forwarding that would
        add a useless ``options.dimensions`` key. Skip it instead."""
        await execute_query(
            mock_cm,
            "test",
            "ns",
            profile,
            "tok",
            dimensions=[],
        )
        payload = mock_cm.invoke.call_args[0][0]
        assert "dimensions" not in payload["options"]

    # ── timeoutMs forwarding ──
    @pytest.mark.asyncio
    async def test_positive_timeout_ms_forwarded(self, mock_cm, profile):
        """A positive int ``timeoutMs`` reaches ``options.timeoutMs``."""
        await execute_query(mock_cm, "test", "ns", profile, "tok", timeout_ms=5000)
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["options"]["timeoutMs"] == 5000

    @pytest.mark.asyncio
    async def test_name_catalog_forwarded_only_as_a_boolean(self, mock_cm, profile):
        """``nameCatalog`` (experimental, opt in) reaches ``options`` when it is a bool, and only then."""
        await execute_query(mock_cm, "test", "ns", profile, "tok", name_catalog=True)
        assert mock_cm.invoke.call_args[0][0]["options"]["nameCatalog"] is True
        await execute_query(mock_cm, "test", "ns", profile, "tok", name_catalog=False)
        assert mock_cm.invoke.call_args[0][0]["options"]["nameCatalog"] is False  # an explicit opt out is sent
        await execute_query(mock_cm, "test", "ns", profile, "tok")
        assert "nameCatalog" not in mock_cm.invoke.call_args[0][0]["options"]
        calls_before = mock_cm.invoke.call_count
        with pytest.raises(RequestValidationError):
            await execute_query(mock_cm, "test", "ns", profile, "tok", name_catalog="yes")  # type: ignore[arg-type]
        assert mock_cm.invoke.call_count == calls_before  # refused before any Context Manager call

    @pytest.mark.asyncio
    async def test_absent_timeout_ms_not_forwarded(self, mock_cm, profile):
        """Default (None) leaves ``timeoutMs`` off the payload so the caller gets
        the deployment's transport budget unchanged."""
        await execute_query(mock_cm, "test", "ns", profile, "tok")
        payload = mock_cm.invoke.call_args[0][0]
        assert "timeoutMs" not in payload["options"]

    @pytest.mark.parametrize("bad", [0, -5, QUERY_TIMEOUT_MS_MAX + 1, "abc", "5000", 1.5, 2.0, True, False])
    @pytest.mark.asyncio
    async def test_invalid_timeout_ms_rejected(self, mock_cm, profile, bad):
        """An out-of-contract budget is a tool error, as it is a 400 on the REST
        surface — never dropped (the caller would silently get the full budget) or
        coerced (``int(1.5) == 1`` would smuggle a 1ms budget). ``2.0`` and ``bool``
        are rejected too: only a genuine ``int`` is valid."""
        with pytest.raises(ValueError, match="timeoutMs"):
            await execute_query(mock_cm, "test", "ns", profile, "tok", timeout_ms=bad)
        mock_cm.invoke.assert_not_called()

    @pytest.mark.parametrize("edge", [1, 29_000, 29_001, QUERY_TIMEOUT_MS_MAX])
    @pytest.mark.asyncio
    async def test_timeout_ms_bounds_are_inclusive(self, mock_cm, profile, edge):
        await execute_query(mock_cm, "test", "ns", profile, "tok", timeout_ms=edge)
        assert mock_cm.invoke.call_args[0][0]["options"]["timeoutMs"] == edge

    def test_timeout_ms_bound_derives_from_transport_timeout(self):
        """The MCP bound is the CM transport timeout, not the model's REST bound.

        MCP calls the Context Manager directly, so the API Gateway limit behind
        ``serve.smithy``'s ``Query.timeoutMs`` @range does not apply; the minimum
        still matches the model.
        """
        import re
        from pathlib import Path

        from coa_mcp.clients import context_manager
        from coa_mcp.tools import execution

        assert execution.QUERY_TIMEOUT_MS_MAX == context_manager._INVOKE_TIMEOUT_S * 1000

        model = Path(__file__).resolve().parents[4] / "models" / "src" / "main" / "smithy" / "serve.smithy"
        op = re.search(r"operation Query \{(.*?)\n\}", model.read_text(), re.DOTALL)
        assert op, "operation Query not found in serve.smithy"
        declared = re.search(r"@range\(min:\s*(\d+),\s*max:\s*(\d+)\)\s*timeoutMs:", op.group(1))
        assert declared, "Query.timeoutMs @range not found"
        assert int(declared.group(1)) == execution.QUERY_TIMEOUT_MS_MIN
        assert int(declared.group(2)) <= execution.QUERY_TIMEOUT_MS_MAX

    @pytest.mark.asyncio
    async def test_include_debug_info_forwarded_when_true(self, mock_cm, profile):
        await execute_query(mock_cm, "test", "ns", profile, "tok", include_debug_info=True)
        assert mock_cm.invoke.call_args[0][0]["options"]["includeDebugInfo"] is True

    @pytest.mark.parametrize("kwargs", [{}, {"include_debug_info": False}])
    @pytest.mark.asyncio
    async def test_include_debug_info_absent_when_unset_or_false(self, mock_cm, profile, kwargs):
        """Existing callers send the same payload as before: no ``includeDebugInfo`` key."""
        await execute_query(mock_cm, "test", "ns", profile, "tok", **kwargs)
        assert "includeDebugInfo" not in mock_cm.invoke.call_args[0][0]["options"]

    @pytest.mark.parametrize("bad", ["true", 1, None])
    @pytest.mark.asyncio
    async def test_include_debug_info_non_bool_rejected(self, mock_cm, profile, bad):
        """A non-bool is refused, not silently read as 'not requested'."""
        with pytest.raises(ValueError, match="includeDebugInfo"):
            await execute_query(mock_cm, "test", "ns", profile, "tok", include_debug_info=bad)
        mock_cm.invoke.assert_not_called()


@pytest.mark.unit
class TestExecuteTranslateSparql:
    """Tests for the translate_sparql tool."""

    @pytest.mark.asyncio
    async def test_invokes_translate_action(self, mock_cm, profile):
        mock_cm.invoke.return_value = {
            "result": {
                "sparql_generated": "SELECT ?x WHERE { ?x a :Thing }",
                "confidence": {"score": 0.9, "rationale": "ontology"},
                "trace": [],
            }
        }
        await execute_translate_sparql(mock_cm, "revenue by region", "sales", profile, "tok")
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["action"] == "translate"
        assert payload["query"] == "revenue by region"
        assert payload["namespace"] == "sales"
        assert payload["requestId"] == _REQUEST_ID

    @pytest.mark.asyncio
    async def test_returns_sparql_query(self, mock_cm, profile):
        mock_cm.invoke.return_value = {
            "result": {
                "sparql_generated": "SELECT ?x WHERE { ?x a :Thing }",
                "confidence": {"score": 0.9, "rationale": "ontology"},
                "trace": [],
            }
        }
        result = await execute_translate_sparql(mock_cm, "test", "ns", profile, "tok")
        assert result["sparqlQuery"] == "SELECT ?x WHERE { ?x a :Thing }"
        assert result["confidence"]["score"] == 0.9


@pytest.mark.unit
class TestExecuteRagRetrieval:
    """Tests for the rag_retrieval tool."""

    @pytest.mark.asyncio
    async def test_invokes_kb_search_action(self, mock_cm, profile):
        mock_cm.invoke.return_value = {"result": {"supportingContent": [{"text": "chunk1"}], "trace": []}}
        await execute_rag_retrieval(mock_cm, "revenue growth", "sales", profile, "tok")
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["action"] == "kbSearch"
        assert payload["query"] == "revenue growth"
        assert payload["namespace"] == "sales"
        assert payload["requestId"] == _REQUEST_ID

    @pytest.mark.asyncio
    async def test_top_k_capped_at_100(self, mock_cm, profile):
        mock_cm.invoke.return_value = {"result": {"supportingContent": [], "trace": []}}
        await execute_rag_retrieval(mock_cm, "test", "ns", profile, "tok", top_k=999)
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["options"]["topK"] == 100

    @pytest.mark.asyncio
    async def test_min_score_passed(self, mock_cm, profile):
        mock_cm.invoke.return_value = {"result": {"supportingContent": [], "trace": []}}
        await execute_rag_retrieval(mock_cm, "test", "ns", profile, "tok", min_score=0.7)
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["options"]["minScore"] == 0.7

    @pytest.mark.asyncio
    async def test_returns_chunks(self, mock_cm, profile):
        mock_cm.invoke.return_value = {
            "result": {"supportingContent": [{"text": "Revenue grew 15%", "relevanceScore": 0.92}], "trace": []}
        }
        result = await execute_rag_retrieval(mock_cm, "revenue", "sales", profile, "tok")
        assert len(result["chunks"]) == 1
        assert result["chunks"][0]["text"] == "Revenue grew 15%"


@pytest.mark.unit
class TestExecuteGraphTraversal:
    """Tests for the graph_traversal tool."""

    @pytest.mark.asyncio
    async def test_invokes_graph_traverse_action(self, mock_cm, profile):
        mock_cm.invoke.return_value = {"result": {"graphContext": {"entities": [], "relationships": []}, "trace": []}}
        await execute_graph_traversal(mock_cm, "urn:customer:1", "sales", profile, "tok")
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["action"] == "graphTraverse"
        # ``startUri`` lives inside ``options``, matching the data-layer handler.
        assert payload["options"]["startUri"] == "urn:customer:1"
        assert payload["namespace"] == "sales"
        assert payload["requestId"] == _REQUEST_ID

    @pytest.mark.asyncio
    async def test_relationship_filter_forwarded(self, mock_cm, profile):
        """relationship_filter is forwarded to CM."""
        mock_cm.invoke.return_value = {"result": {"graphContext": {"entities": [], "relationships": []}, "trace": []}}
        await execute_graph_traversal(
            mock_cm,
            "urn:customer:1",
            "sales",
            profile,
            "tok",
            relationship_filter=["skos:related", "rdfs:subClassOf"],
        )
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["options"]["relationshipFilter"] == ["skos:related", "rdfs:subClassOf"]

    @pytest.mark.asyncio
    async def test_max_depth_capped_at_5(self, mock_cm, profile):
        mock_cm.invoke.return_value = {"result": {"graphContext": {"entities": [], "relationships": []}, "trace": []}}
        await execute_graph_traversal(mock_cm, "urn:x", "ns", profile, "tok", max_depth=99)
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["options"]["maxDepth"] == 5

    @pytest.mark.asyncio
    async def test_max_results_capped_at_1000(self, mock_cm, profile):
        mock_cm.invoke.return_value = {"result": {"graphContext": {"entities": [], "relationships": []}, "trace": []}}
        await execute_graph_traversal(mock_cm, "urn:x", "ns", profile, "tok", max_results=9999)
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["options"]["maxResults"] == 1000

    @pytest.mark.asyncio
    async def test_invalid_direction_raises(self, mock_cm, profile):
        with pytest.raises(ValueError, match="Invalid direction"):
            await execute_graph_traversal(mock_cm, "urn:x", "ns", profile, "tok", direction="sideways")

    @pytest.mark.asyncio
    async def test_returns_entities_and_relationships(self, mock_cm, profile):
        mock_cm.invoke.return_value = {
            "result": {
                "graphContext": {
                    "entities": [{"uri": "urn:customer:1", "label": "Acme Corp"}],
                    "relationships": [{"sourceUri": "urn:customer:1", "targetUri": "urn:order:42"}],
                },
                "trace": [],
            }
        }
        result = await execute_graph_traversal(mock_cm, "urn:customer:1", "sales", profile, "tok")
        assert len(result["entities"]) == 1
        assert result["entities"][0]["label"] == "Acme Corp"
        assert len(result["relationships"]) == 1


@pytest.mark.unit
class TestQueryStrategyForwarding:
    """``strategy`` must reach CM's ``options`` so callers can select the Ontop/VKG engine."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "strategy",
        ["best", "ontop", "nl_to_sql", "ontop_first", "nl_to_sql_first", "deep-reasoning"],
    )
    async def test_strategy_is_forwarded(self, mock_cm, profile, strategy):
        await execute_query(mock_cm, "revenue by region", "sales", profile, "tok", strategy=strategy)
        payload, _token = mock_cm.invoke.call_args[0]
        assert payload["options"]["strategy"] == strategy

    @pytest.mark.asyncio
    async def test_strategy_absent_by_default(self, mock_cm, profile):
        """No strategy supplied → the key must not appear, so the request stays
        byte-identical for every existing caller."""
        await execute_query(mock_cm, "revenue by region", "sales", profile, "tok")
        payload, _token = mock_cm.invoke.call_args[0]
        assert "strategy" not in payload["options"]


_EXECUTE_HELPERS = [
    pytest.param(execute_query, {"result": {"tier": 2, "trace": []}}, id="query"),
    pytest.param(execute_translate_sparql, {"result": {"sparql": "SELECT * {}"}}, id="translate_sparql"),
    pytest.param(execute_rag_retrieval, {"result": {"supportingContent": [], "trace": []}}, id="rag_retrieval"),
    pytest.param(
        execute_graph_traversal,
        {"result": {"graphContext": {"entities": [], "relationships": []}, "trace": []}},
        id="graph_traversal",
    ),
]


@pytest.mark.unit
class TestRuntimeSessionIdForwarding:
    """Every execution helper hands its ``runtime_session_id`` to ``cm_client.invoke``.

    Dropping it would silently cold-start a new Context Manager microVM per call.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("helper", "cm_response"), _EXECUTE_HELPERS)
    async def test_execute_helper_forwards_runtime_session_id(self, mock_cm, profile, helper, cm_response):
        mock_cm.invoke.return_value = cm_response
        await helper(mock_cm, "q", "sales", profile, "tok", runtime_session_id="coa-mcp-x")
        assert mock_cm.invoke.call_args.kwargs["runtime_session_id"] == "coa-mcp-x"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("helper", "cm_response"), _EXECUTE_HELPERS)
    async def test_execute_helper_without_runtime_session_id_forwards_none(self, mock_cm, profile, helper, cm_response):
        mock_cm.invoke.return_value = cm_response
        await helper(mock_cm, "q", "sales", profile, "tok")
        assert mock_cm.invoke.call_args.kwargs["runtime_session_id"] is None


@pytest.mark.unit
class TestQuerySessionId:
    """``sessionId`` continues a conversation. It must reach serve at the payload
    top level, where ``_setup_streaming_session`` reads it to load the last turns;
    nested under ``options`` serve would never see it. Dropping it reinstates the
    defect — every MCP call starts a fresh session, so follow-ups lose history."""

    _ULID = "01HQ8XK7S9ABCDEF0123456789"

    @pytest.mark.asyncio
    async def test_session_id_forwarded_at_top_level(self, mock_cm, profile):
        await execute_query(mock_cm, "what about Fresno County?", "bird", profile, "tok", session_id=self._ULID)
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["sessionId"] == self._ULID
        assert "sessionId" not in payload["options"]

    @pytest.mark.asyncio
    async def test_session_id_absent_not_forwarded(self, mock_cm, profile):
        """A one-shot call sends neither key: it stays stateless, so serve stores
        nothing and creates no session."""
        await execute_query(mock_cm, "revenue?", "sales", profile, "tok")
        payload = mock_cm.invoke.call_args[0][0]
        assert "sessionId" not in payload
        assert "startSession" not in payload

    @pytest.mark.asyncio
    async def test_start_session_asks_serve_for_a_session(self, mock_cm, profile):
        await execute_query(mock_cm, "revenue?", "sales", profile, "tok", start_session=True)
        assert mock_cm.invoke.call_args[0][0]["startSession"] is True

    @pytest.mark.asyncio
    async def test_a_session_id_wins_over_start_session(self, mock_cm, profile):
        await execute_query(mock_cm, "q", "ns", profile, "tok", session_id=self._ULID, start_session=True)
        payload = mock_cm.invoke.call_args[0][0]
        assert payload["sessionId"] == self._ULID
        assert "startSession" not in payload

    @pytest.mark.parametrize("ok", [_ULID, "a", "A1_b-2", "x" * 128])
    @pytest.mark.asyncio
    async def test_valid_session_id_accepted(self, mock_cm, profile, ok):
        await execute_query(mock_cm, "q", "ns", profile, "tok", session_id=ok)
        assert mock_cm.invoke.call_args[0][0]["sessionId"] == ok

    @pytest.mark.parametrize(
        "bad",
        ["", "has space", "bad/char", "slash/", "bad!char", "-leading", "x" * 129, "abc\n", 123, True],
    )
    @pytest.mark.asyncio
    async def test_invalid_session_id_rejected(self, mock_cm, profile, bad):
        """A malformed session id is a tool error before the CM is called — never
        forwarded to the session layer (format/length mirror serve's identifier
        shape). ``bool`` and non-strings are rejected too."""
        with pytest.raises(ValueError, match="sessionId"):
            await execute_query(mock_cm, "revenue?", "sales", profile, "tok", session_id=bad)
        mock_cm.invoke.assert_not_called()


@pytest.mark.unit
class TestRejectionCode:
    def test_a_rejected_query_keeps_its_rejection_code(self):
        from coa_mcp.clients.context_manager import ContextManagerError
        from coa_mcp.tools.execution import _raise_for_cm_error

        with pytest.raises(ContextManagerError) as excinfo:
            _raise_for_cm_error({"statusCode": 400, "message": "not a question", "rejectionCode": "GIBBERISH"})
        assert excinfo.value.rejection_code == "GIBBERISH"
        assert excinfo.value.describe() == "CM 400: not a question [rejectionCode=GIBBERISH]"

    def test_the_cm_error_type_is_kept(self):
        from coa_mcp.clients.context_manager import ContextManagerError
        from coa_mcp.tools.execution import _raise_for_cm_error

        with pytest.raises(ContextManagerError) as excinfo:
            _raise_for_cm_error({"error": "NoResultError", "message": "No result", "statusCode": 404})
        assert (excinfo.value.status_code, excinfo.value.error_type) == (404, "NoResultError")

    @pytest.mark.parametrize(
        "message",
        ["An error occurred during streaming", "Streaming failed", None],
        ids=["the-sdk-wording", "a-reworded-message", "no-message"],
    )
    def test_the_sdk_event_for_an_escaped_exception_is_a_500_without_its_text(self, message):
        """bedrock-agentcore sends an exception that escapes serve as an event with no statusCode: its shape, not
        its wording, tells it apart, so an SDK upgrade that rewords the message changes nothing."""
        from coa_mcp.clients.context_manager import ContextManagerError
        from coa_mcp.tools.execution import _raise_for_cm_error

        event = {
            "error": "An error occurred (AccessDeniedException): arn:aws:bedrock-agentcore:us-east-1:1:memory/m-x",
            "error_type": "ClientError",
            **({"message": message} if message is not None else {}),
        }
        with pytest.raises(ContextManagerError) as excinfo:
            _raise_for_cm_error(event)
        assert excinfo.value.status_code == 500
        assert "memory/m-x" not in excinfo.value.describe() and "AccessDenied" not in str(excinfo.value)

    def test_an_answer_without_a_status_code_is_no_error(self):
        from coa_mcp.tools.execution import _raise_for_cm_error

        _raise_for_cm_error({"result": {"resultRows": []}, "requestId": "r1"})
        _raise_for_cm_error({"result": {"message": "An error occurred during streaming"}})
        # An answer has a result, so it is never taken for the SDK's event.
        _raise_for_cm_error({"result": {"resultRows": []}, "error_type": "Warning", "error": "partial"})

    def test_other_errors_describe_as_before(self):
        from coa_mcp.clients.context_manager import ContextManagerError

        assert ContextManagerError(500, "boom").describe() == "CM 500: boom"
