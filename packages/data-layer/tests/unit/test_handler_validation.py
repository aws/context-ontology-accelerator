# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for data-layer handler input validation."""

from __future__ import annotations

import io
import json
import logging
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest
from botocore.exceptions import ClientError

# The handler module reads env vars at import time.
with patch.dict(
    "os.environ",
    {
        "AGENTCORE_RUNTIME_ARN": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/test",
        "AWS_REGION": "us-east-1",
        "ALLOWED_ORIGIN": "https://app.example.com",
        "ONTOLOGY_PROXY_LAMBDA_ARN": "arn:aws:lambda:us-east-1:123456789012:function:test-ontology-proxy",
    },
):
    from coa_data_layer import handler as handler_module
    from coa_data_layer.handler import handler


def _api_event(
    method: str, resource: str, body: dict | None = None, namespace: str = "22222222-2222-4222-8222-222222222222"
) -> dict:
    """Build a minimal API Gateway proxy event."""
    return {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": namespace},
        "body": json.dumps(body) if body else None,
        "headers": {"Authorization": "Bearer test-token"},
        "requestContext": {
            "authorizer": {
                "principalId": "user@example.com",
                "email": "user@example.com",
                "groups": "",
                "globalRoles": "",
            }
        },
    }


@pytest.mark.unit
class TestQueryValidation:
    """Validate that the /query endpoint rejects invalid inputs before invoking AgentCore."""

    def test_missing_body_returns_400(self):
        event = _api_event("POST", "/namespaces/{namespaceId}/query", body=None)
        result = handler(event, None)
        assert result["statusCode"] == 400
        assert "Missing required field: query" in result["body"]

    def test_empty_query_returns_400(self):
        """A present-but-empty field reports blankness, not absence."""
        event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": ""})
        result = handler(event, None)
        assert result["statusCode"] == 400
        assert "must not be blank" in result["body"]

    def test_whitespace_only_query_returns_400(self):
        event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "   "})
        result = handler(event, None)
        assert result["statusCode"] == 400
        assert "must not be blank" in result["body"]

    def test_tabs_newlines_only_query_returns_400(self):
        event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "\t\n  "})
        result = handler(event, None)
        assert result["statusCode"] == 400
        assert "must not be blank" in result["body"]

    def test_missing_namespace_returns_400(self):
        event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hello"})
        event["pathParameters"] = {}
        result = handler(event, None)
        assert result["statusCode"] == 400
        assert "namespace" in result["body"].lower()


@pytest.mark.unit
class TestTranslateValidation:
    """Validate that the /translate endpoint rejects invalid inputs."""

    def test_whitespace_only_query_returns_400(self):
        event = _api_event("POST", "/namespaces/{namespaceId}/translate", body={"query": "   "})
        result = handler(event, None)
        assert result["statusCode"] == 400
        assert "must not be blank" in result["body"]


@pytest.mark.unit
class TestKbSearchValidation:
    """Validate that the /kb/search endpoint rejects invalid inputs."""

    def test_whitespace_only_query_returns_400(self):
        event = _api_event("POST", "/namespaces/{namespaceId}/kb/search", body={"query": "   "})
        result = handler(event, None)
        assert result["statusCode"] == 400
        assert "must not be blank" in result["body"]


@pytest.mark.unit
class TestNaturalLanguageQueryBoundary:
    """All query-bearing routes reject invalid input before AgentCore I/O."""

    @pytest.mark.parametrize(
        "resource",
        [
            "/namespaces/{namespaceId}/query",
            "/namespaces/{namespaceId}/translate",
            "/namespaces/{namespaceId}/kb/search",
        ],
    )
    @pytest.mark.parametrize("query", [42, "   ", "x" * 4001])
    def test_invalid_query_returns_400_without_backend_call(self, resource, query):
        with patch.object(handler_module, "_invoke_context_manager") as invoke_context_manager:
            event = _api_event("POST", resource, body={"query": query})
            result = handler(event, None)

        assert result["statusCode"] == 400
        invoke_context_manager.assert_not_called()


@pytest.mark.unit
class TestCorsHeaders:
    """Test that CORS headers are set from ALLOWED_ORIGIN environment variable."""

    def test_cors_header_in_error_response(self):
        event = _api_event("POST", "/namespaces/{namespaceId}/query", body=None)
        result = handler(event, None)
        assert result["statusCode"] == 400
        assert result["headers"]["Access-Control-Allow-Origin"] == "https://app.example.com"

    def test_cors_header_content_type(self):
        """Ensure CORS_HEADERS includes both CORS and Content-Type."""
        event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": ""})
        result = handler(event, None)
        assert result["headers"]["Access-Control-Allow-Origin"] == "https://app.example.com"
        assert result["headers"]["Content-Type"] == "application/json"

    def test_handler_any_answer_carries_security_headers(self) -> None:
        """API Gateway sends this proxy response as written: the handler writes them."""
        event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": ""})
        headers = handler(event, None)["headers"]
        assert headers["Strict-Transport-Security"] == "max-age=63072000; includeSubDomains; preload"
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["X-Frame-Options"] == "DENY"
        assert headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
        assert headers["Cache-Control"] == "no-store"

    def test_missing_allowed_origin_defaults_to_empty(self):
        """Missing ALLOWED_ORIGIN defaults to empty string (doesn't crash at import)."""
        env = {
            "AGENTCORE_RUNTIME_ARN": "arn:test",
            "AWS_REGION": "us-east-1",
            "ONTOLOGY_PROXY_LAMBDA_ARN": "arn:aws:lambda:us-east-1:123456789012:function:test-ontology-proxy",
        }
        with patch.dict("os.environ", env, clear=True):
            import importlib

            from coa_data_layer import handler as h

            importlib.reload(h)
            try:
                assert h.CORS_HEADERS["Access-Control-Allow-Origin"] == ""
            finally:
                # Restore import-time constants for other tests.
                importlib.reload(h)


def _fake_urlopen(response_body: dict):
    """Build a urlopen replacement whose context-manager yields JSON bytes."""
    payload = json.dumps(response_body).encode("utf-8")

    def open_(*_args, **_kwargs):
        cm = MagicMock()
        cm.__enter__.return_value.read1.side_effect = [payload, b""]
        cm.__exit__.return_value = False
        return cm

    return MagicMock(side_effect=open_)


@pytest.mark.unit
class TestRouting:
    """Routing behavior: unknown routes and missing namespace."""

    def test_missing_namespace_path_param_returns_400(self):
        event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hi"})
        event["pathParameters"] = None
        result = handler(event, None)
        assert result["statusCode"] == 400
        assert "Missing namespace path parameter" in result["body"]

    def test_unknown_route_returns_501(self):
        event = _api_event("DELETE", "/namespaces/{namespaceId}/query", body={"query": "hi"})
        result = handler(event, None)
        assert result["statusCode"] == 501
        assert "Not implemented" in result["body"]


@pytest.mark.unit
class TestQuerySuccess:
    """Query endpoint success path, option passthrough, and profile extraction."""

    def test_query_success_returns_200_with_result_shape(self):
        upstream = {
            "statusCode": 200,
            "result": {"answer": "42"},
            "requestId": "req-1",
            "sessionId": "sess-1",
        }
        with patch.object(handler_module, "urllib_request") as mock_req:
            mock_req.urlopen = _fake_urlopen(upstream)
            event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hello"})
            result = handler(event, None)
        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert body["result"] == {"answer": "42"}
        assert body["requestId"] == "req-1"
        assert body["sessionId"] == "sess-1"

    def test_query_forwards_all_options_including_timeout_ms(self):
        captured: dict = {}

        def _fake_invoke(payload: dict, token: str) -> dict:
            captured["payload"] = payload
            captured["token"] = token
            return {"statusCode": 200, "result": {}}

        body = {
            "query": "  spaced  ",
            "execute": False,
            "tierOverride": 2,
            "mode": "standard",
            # Wire shape is a list of DimensionFilter; it is forwarded as a name->value mapping.
            "dimensions": [{"name": "region", "value": "EMEA", "operator": "="}],
            "timeoutMs": 29_000,
            "strategy": "ontop",
            "includeSupporting": True,
            "maxResults": 5,
            "includeLlmUsage": True,
        }
        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            event = _api_event(
                "POST", "/namespaces/{namespaceId}/query", body=body, namespace="11111111-1111-4111-8111-111111111111"
            )
            event["requestContext"]["authorizer"].update(groups="g1,g2,g3", groupsJson='["g1,g2","g3"]')
            event["requestContext"]["authorizer"]["globalRoles"] = "admin"
            result = handler(event, None)

        assert result["statusCode"] == 200
        payload = captured["payload"]
        assert payload["query"] == "spaced"  # stripped
        assert payload["namespace"] == "11111111-1111-4111-8111-111111111111"
        assert payload["options"]["execute"] is False
        assert payload["options"]["tierOverride"] == 2
        assert payload["options"]["mode"] == "standard"
        assert payload["options"]["dimensions"] == {"region": "EMEA"}
        assert payload["options"]["timeoutMs"] == 29_000
        assert payload["options"]["strategy"] == "ontop"
        assert payload["options"]["includeSupporting"] is True
        assert payload["options"]["maxResults"] == 5
        assert payload["options"]["includeLlmUsage"] is True
        assert payload["profile"]["groups"] == ["g1,g2", "g3"]
        assert payload["profile"]["globalRoles"] == ["admin"]
        assert captured["token"] == "test-token"

    def test_ambiguous_legacy_groups_are_refused_before_invocation(self):
        event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hello"})
        event["requestContext"]["authorizer"]["groups"] = "g1,g2"
        with patch.object(handler_module, "_invoke_context_manager") as invoke:
            assert handler(event, None)["statusCode"] == 403
        invoke.assert_not_called()

    def test_query_forwards_clarification_members(self):
        captured: dict = {}

        def _fake_invoke(payload: dict, token: str) -> dict:
            captured["payload"] = payload
            return {"statusCode": 200, "result": {}}

        body = {
            "query": "What was revenue in Q3?",
            "allowClarification": False,
            "answersClarification": {"id": "clar-1", "text": "net revenue"},
        }
        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            result = handler(_api_event("POST", "/namespaces/{namespaceId}/query", body=body), None)

        assert result["statusCode"] == 200
        options = captured["payload"]["options"]
        assert options["allowClarification"] is False
        assert options["answersClarification"] == {"id": "clar-1", "text": "net revenue"}

    def test_query_accepts_clarification_text_at_the_length_limit(self):
        body = {"query": "q", "answersClarification": {"id": "clar-1", "text": "x" * 4000}}
        with patch.object(handler_module, "_invoke_context_manager", return_value={"statusCode": 200, "result": {}}):
            result = handler(_api_event("POST", "/namespaces/{namespaceId}/query", body=body), None)
        assert result["statusCode"] == 200

    def test_query_forwards_clarification_reply_without_text(self):
        captured: dict = {}

        def _fake_invoke(payload: dict, token: str) -> dict:
            captured["payload"] = payload
            return {"statusCode": 200, "result": {}}

        body = {"query": "What was net revenue in Q3?", "answersClarification": {"id": "clar-1"}}
        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            result = handler(_api_event("POST", "/namespaces/{namespaceId}/query", body=body), None)

        assert result["statusCode"] == 200
        assert captured["payload"]["options"]["answersClarification"] == {"id": "clar-1"}
        assert "allowClarification" not in captured["payload"]["options"]

    @pytest.mark.parametrize(
        ("member", "value"),
        [
            ("allowClarification", "false"),
            ("allowClarification", 0),
            ("answersClarification", "clar-1"),
            ("answersClarification", {}),
            ("answersClarification", {"id": ""}),
            ("answersClarification", {"id": "x" * 129}),
            ("answersClarification", {"id": "clar-1", "text": ""}),
            ("answersClarification", {"id": "clar-1", "text": "   "}),  # blank, as serve and query treat it
            ("answersClarification", {"id": "clar-1", "text": 5}),
            ("answersClarification", {"id": "clar-1", "text": "x" * 4001}),  # over the 4000-character limit
            ("answersClarification", {"id": "clar-1", "extra": "y"}),
        ],
    )
    def test_query_rejects_invalid_clarification_members_with_400(self, member, value):
        body = {"query": "q", member: value}
        with patch.object(handler_module, "_invoke_context_manager") as mock_invoke:
            result = handler(_api_event("POST", "/namespaces/{namespaceId}/query", body=body), None)

        assert result["statusCode"] == 400
        assert member in json.loads(result["body"])["message"]
        mock_invoke.assert_not_called()

    @pytest.mark.parametrize("bad_timeout", [0, -5, "abc", 1.5, True, 29_001])
    def test_query_rejects_invalid_timeout_ms_with_400(self, bad_timeout):
        # A zero/negative/non-integer/over-budget timeoutMs is outside the model's
        # @range(min: 1, max: 29000) and is REJECTED — previously it was silently
        # dropped, so a caller could not tell "my budget was ignored" from "I sent
        # no budget". Nothing reaches the Context Manager.
        body = {"query": "q", "timeoutMs": bad_timeout}
        with patch.object(handler_module, "_invoke_context_manager") as mock_invoke:
            event = _api_event(
                "POST", "/namespaces/{namespaceId}/query", body=body, namespace="11111111-1111-4111-8111-111111111111"
            )
            result = handler(event, None)

        assert result["statusCode"] == 400
        assert "timeoutMs" in json.loads(result["body"])["message"]
        mock_invoke.assert_not_called()

    def test_query_omits_strategy_when_not_supplied(self):
        """An unset ``strategy`` is absent from options, not forwarded as ``None``."""
        captured: dict = {}

        def _fake_invoke(payload: dict, token: str) -> dict:
            captured["payload"] = payload
            return {"statusCode": 200, "result": {}}

        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            event = _api_event(
                "POST",
                "/namespaces/{namespaceId}/query",
                body={"query": "revenue by region"},
                namespace="11111111-1111-4111-8111-111111111111",
            )
            result = handler(event, None)

        assert result["statusCode"] == 200
        assert "strategy" not in captured["payload"]["options"]

    def test_query_rejects_unknown_strategy_with_400(self):
        """An unrecognised strategy is rejected with 400, not forwarded."""
        called = {"n": 0}

        def _fake_invoke(payload: dict, token: str) -> dict:
            called["n"] += 1
            return {"statusCode": 200, "result": {}}

        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            event = _api_event(
                "POST",
                "/namespaces/{namespaceId}/query",
                body={"query": "revenue by region", "strategy": "ontopp"},
                namespace="11111111-1111-4111-8111-111111111111",
            )
            result = handler(event, None)

        assert result["statusCode"] == 400, result
        # Caller-controlled input is not echoed back.
        assert "ontopp" not in result["body"]
        # Names the valid values, so the caller can fix it without reading the model.
        assert "ontop_first" in result["body"]
        # Must fail before reaching CM — a rejected request costs nothing upstream.
        assert called["n"] == 0

    @pytest.mark.parametrize(
        "strategy",
        ["best", "ontop", "nl_to_sql", "ontop_first", "nl_to_sql_first", "deep-reasoning"],
    )
    def test_query_accepts_every_declared_strategy(self, strategy):
        """Every value the contract advertises must pass validation here.

        Parametrised so a set that drifts out of step with the Smithy enum names the
        offending value instead of failing as one opaque case.
        """
        captured: dict = {}

        def _fake_invoke(payload: dict, token: str) -> dict:
            captured["payload"] = payload
            return {"statusCode": 200, "result": {}}

        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            event = _api_event(
                "POST",
                "/namespaces/{namespaceId}/query",
                body={"query": "revenue by region", "strategy": strategy},
                namespace="11111111-1111-4111-8111-111111111111",
            )
            result = handler(event, None)

        assert result["statusCode"] == 200, result
        assert captured["payload"]["options"]["strategy"] == strategy

    def _query_with_strategy(self, strategy):
        captured: dict = {}

        def _fake_invoke(payload: dict, token: str) -> dict:
            captured["payload"] = payload
            return {"statusCode": 200, "result": {}}

        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            event = _api_event(
                "POST",
                "/namespaces/{namespaceId}/query",
                body={"query": "revenue by region", "strategy": strategy},
                namespace="11111111-1111-4111-8111-111111111111",
            )
            return handler(event, None), captured

    def test_nl_to_sparql_is_forwarded(self):
        result, captured = self._query_with_strategy("nl_to_sparql")
        assert result["statusCode"] == 200, result
        assert captured["payload"]["options"]["strategy"] == "nl_to_sparql"

    @pytest.mark.parametrize(
        ("value", "label"),
        [
            (["ontop"], "list"),
            ({"engine": "ontop"}, "dict"),
            (42, "int"),
            (True, "bool"),
        ],
    )
    def test_query_rejects_non_string_strategy_with_400(self, value, label):
        """A non-string strategy is a 400 (an unhashable one must not surface as a 502)."""
        called = {"n": 0}

        def _fake_invoke(payload: dict, token: str) -> dict:
            called["n"] += 1
            return {"statusCode": 200, "result": {}}

        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            event = _api_event(
                "POST",
                "/namespaces/{namespaceId}/query",
                body={"query": "revenue by region", "strategy": value},
                namespace="11111111-1111-4111-8111-111111111111",
            )
            result = handler(event, None)

        assert result["statusCode"] == 400, f"{label} gave {result['statusCode']}: {result}"
        assert "Context Manager" not in result["body"], f"{label} leaked an upstream error: {result['body']}"
        assert called["n"] == 0, f"{label} reached CM"

    def test_query_error_does_not_reflect_a_large_strategy_value(self):
        """A rejected strategy value is not echoed, so the 400 stays small."""
        huge = "x" * 100_000

        with patch.object(handler_module, "_invoke_context_manager", side_effect=AssertionError):
            event = _api_event(
                "POST",
                "/namespaces/{namespaceId}/query",
                body={"query": "revenue by region", "strategy": huge},
                namespace="11111111-1111-4111-8111-111111111111",
            )
            result = handler(event, None)

        assert result["statusCode"] == 400
        assert huge not in result["body"]
        # Bounded: the message is the fixed valid-values list, not a function of input.
        assert len(result["body"]) < 500, f"response grew to {len(result['body'])} bytes"

    @pytest.mark.parametrize("value", [True, False])
    def test_query_forwards_shacl_flags_to_context_manager(self, value):
        """``shaclBlocking`` / ``explainViolations`` reach CM's ``options`` verbatim.

        CM's ``Orchestrator._resolve_blocking`` / ``_resolve_explain`` read both from
        ``options``; dropped here, a REST caller could never opt in (or out) of SHACL
        blocking or denial explanations. ``False`` is forwarded too — it is an explicit
        override of a blocking service default, not the same as "unset".
        """
        captured: dict = {}

        def _fake_invoke(payload: dict, token: str) -> dict:
            captured["payload"] = payload
            return {"statusCode": 200, "result": {}}

        body = {"query": "q", "shaclBlocking": value, "explainViolations": value}
        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            event = _api_event(
                "POST", "/namespaces/{namespaceId}/query", body=body, namespace="11111111-1111-4111-8111-111111111111"
            )
            result = handler(event, None)

        assert result["statusCode"] == 200, result
        assert captured["payload"]["options"]["shaclBlocking"] is value
        assert captured["payload"]["options"]["explainViolations"] is value

    def test_query_omits_shacl_flags_when_not_supplied(self):
        """Unset flags must not appear, so CM falls back to the service default."""
        captured: dict = {}

        def _fake_invoke(payload: dict, token: str) -> dict:
            captured["payload"] = payload
            return {"statusCode": 200, "result": {}}

        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            event = _api_event(
                "POST",
                "/namespaces/{namespaceId}/query",
                body={"query": "q"},
                namespace="11111111-1111-4111-8111-111111111111",
            )
            result = handler(event, None)

        assert result["statusCode"] == 200, result
        assert "shaclBlocking" not in captured["payload"]["options"]
        assert "explainViolations" not in captured["payload"]["options"]

    @pytest.mark.parametrize("flag", ["shaclBlocking", "explainViolations"])
    @pytest.mark.parametrize("value", ["false", "true", 0, 1, ["x"], {"a": 1}])
    def test_query_rejects_non_boolean_shacl_flag_with_400(self, flag, value):
        """A non-boolean flag must 400 before reaching CM.

        CM coerces with ``bool()``, so forwarding ``"false"`` would silently turn
        blocking ON (withholding rows) or trigger a Bedrock explanation call.
        """
        called = {"n": 0}

        def _fake_invoke(payload: dict, token: str) -> dict:
            called["n"] += 1
            return {"statusCode": 200, "result": {}}

        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            event = _api_event(
                "POST",
                "/namespaces/{namespaceId}/query",
                body={"query": "q", flag: value},
                namespace="11111111-1111-4111-8111-111111111111",
            )
            result = handler(event, None)

        assert result["statusCode"] == 400, result
        assert flag in result["body"]
        assert called["n"] == 0

    def test_query_upstream_error_status_is_propagated(self):
        with patch.object(
            handler_module,
            "_invoke_context_manager",
            return_value={"statusCode": 503, "message": "downstream down"},
        ):
            event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hi"})
            result = handler(event, None)
        assert result["statusCode"] == 503
        assert "downstream down" in result["body"]


@pytest.mark.unit
class TestTranslateSuccess:
    """Translate endpoint success path shape."""

    def test_translate_success_returns_sparql_shape(self):
        upstream = {
            "statusCode": 200,
            "sparqlQuery": "SELECT ?s WHERE {}",
            "confidence": {"score": 0.9},
            "trace": ["step1"],
            "ontologyVersion": "v2",
        }
        with patch.object(handler_module, "_invoke_context_manager", return_value=upstream):
            event = _api_event("POST", "/namespaces/{namespaceId}/translate", body={"query": "hi"})
            result = handler(event, None)
        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert body["sparqlQuery"] == "SELECT ?s WHERE {}"
        assert body["confidence"] == {"score": 0.9}
        assert body["ontologyVersion"] == "v2"


@pytest.mark.unit
class TestSparqlQuery:
    """The VKG SPARQL route of the Ontology designer query console (RunSparqlQuery)."""

    RESOURCE = "/namespaces/{namespaceId}/sparql"

    @pytest.mark.parametrize("body", [None, {"sparql": ""}, {"sparql": "   "}, {"sparql": 3}, {"query": "SELECT"}])
    def test_a_missing_or_blank_query_is_400_without_a_backend_call(self, body):
        with patch.object(handler_module, "_invoke_context_manager") as invoke:
            result = handler(_api_event("POST", self.RESOURCE, body=body), None)
        assert result["statusCode"] == 400 and "sparql" in result["body"]
        invoke.assert_not_called()

    def test_an_oversized_query_is_400(self):
        body = {
            "sparql": "SELECT * WHERE { ?s ?p ?o }" + " " * handler_module.contract.RUN_SPARQL_QUERY_SPARQL_MAX_LENGTH
        }
        with patch.object(handler_module, "_invoke_context_manager") as invoke:
            assert handler(_api_event("POST", self.RESOURCE, body=body), None)["statusCode"] == 400
        invoke.assert_not_called()

    def test_the_query_goes_to_serve_with_the_caller_and_the_rows_come_back(self):
        upstream = {
            "statusCode": 200,
            "form": "SELECT",
            "columns": ["p"],
            "rows": [["http://e/p/1"]],
            "rowCount": 1,
            "truncated": False,
            "executedSql": "SELECT p FROM patients",
            "requestId": "r-1",
        }
        sparql = "SELECT ?p WHERE { ?p a <http://e/o#Patient> }"
        with patch.object(handler_module, "_invoke_context_manager", return_value=upstream) as invoke:
            result = handler(_api_event("POST", self.RESOURCE, body={"sparql": sparql}), None)
        assert result["statusCode"] == 200
        assert json.loads(result["body"]) == {
            "columns": ["p"],
            "rows": [["http://e/p/1"]],
            "rowCount": 1,
            "truncated": False,
            "executedSql": "SELECT p FROM patients",
        }
        payload, token = invoke.call_args.args
        assert (
            payload["action"] == "sparqlQuery"
            and payload["sparql"] == sparql
            and payload["namespace"] == "22222222-2222-4222-8222-222222222222"
        )
        assert payload["profile"]["userId"] == "user@example.com" and token == "test-token"

    def test_a_serve_error_keeps_its_status_and_type(self):
        upstream = {"statusCode": 400, "error": "ValidationError", "message": "GRAPH is not allowed"}
        with patch.object(handler_module, "_invoke_context_manager", return_value=upstream):
            result = handler(_api_event("POST", self.RESOURCE, body={"sparql": "SELECT * { GRAPH ?g {} }"}), None)
        assert result["statusCode"] == 400
        assert json.loads(result["body"]) == {"message": "GRAPH is not allowed", "error": "ValidationError"}


@pytest.mark.unit
class TestKbSearchSuccess:
    """KB search endpoint success path and topK passthrough."""

    def test_kb_search_success_returns_chunks(self):
        captured: dict = {}

        def _fake_invoke(payload: dict, token: str) -> dict:
            captured["payload"] = payload
            return {"statusCode": 200, "chunks": [{"id": "c1"}], "trace": [], "queryEmbeddingModel": "m1"}

        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            event = _api_event("POST", "/namespaces/{namespaceId}/kb/search", body={"query": "hi", "topK": 3})
            result = handler(event, None)
        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert body["chunks"] == [{"id": "c1"}]
        assert body["queryEmbeddingModel"] == "m1"
        assert captured["payload"]["options"]["topK"] == 3


@pytest.mark.unit
class TestGraphTraverse:
    """Graph traverse validation and success behavior."""

    def test_graph_traverse_success_forwards_options(self):
        captured: dict = {}

        def _fake_invoke(payload: dict, token: str) -> dict:
            captured["payload"] = payload
            return {"statusCode": 200, "entities": [{"uri": "x"}], "relationships": [], "trace": []}

        body = {
            "startUri": "urn:node:1",
            "maxDepth": 4,
            "direction": "outgoing",
            "maxResults": 50,
            "relationshipFilter": ["knows"],
        }
        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            event = _api_event("POST", "/namespaces/{namespaceId}/graph/traverse", body=body)
            result = handler(event, None)
        assert result["statusCode"] == 200
        opts = captured["payload"]["options"]
        assert opts["startUri"] == "urn:node:1"
        assert opts["maxDepth"] == 4
        assert opts["direction"] == "outgoing"
        assert opts["maxResults"] == 50
        assert opts["relationshipFilter"] == ["knows"]
        assert json.loads(result["body"])["entities"] == [{"uri": "x"}]


@pytest.mark.unit
class TestBodyParsing:
    """Malformed request bodies are treated as missing."""

    def test_invalid_json_body_returns_400(self):
        event = _api_event("POST", "/namespaces/{namespaceId}/query")
        event["body"] = "{not valid json"
        result = handler(event, None)
        assert result["statusCode"] == 400
        assert "Missing required field: query" in result["body"]


@pytest.mark.unit
class TestBearerToken:
    """Authorization header parsing forwards the correct raw token."""

    def test_non_bearer_authorization_forwarded_verbatim(self):
        captured: dict = {}

        def _fake_invoke(payload: dict, token: str) -> dict:
            captured["token"] = token
            return {"statusCode": 200, "result": {}}

        with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
            event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hi"})
            event["headers"] = {"authorization": "raw-token-value"}
            handler(event, None)
        assert captured["token"] == "raw-token-value"


@pytest.mark.unit
class TestUpstreamErrorHandling:
    """Downstream transport errors map to appropriate HTTP responses."""

    def test_http_error_maps_code_and_error_field(self):
        detail = json.dumps({"message": "boom", "error": "ValidationError"}).encode("utf-8")
        err = HTTPError(
            url="http://x",
            code=422,
            msg="Unprocessable",
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(detail),
        )
        with patch.object(handler_module, "_invoke_context_manager", side_effect=err):
            event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hi"})
            result = handler(event, None)
        assert result["statusCode"] == 422
        body = json.loads(result["body"])
        assert body["message"] == "boom"
        assert body["error"] == "ValidationError"

    @staticmethod
    def _http_error(code: int, body: bytes) -> dict:
        err = HTTPError(
            url="http://x",
            code=code,
            msg="Error",
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(body),
        )
        with patch.object(handler_module, "_invoke_context_manager", side_effect=err):
            event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hi"})
            return handler(event, None)

    def test_http_error_keeps_the_rejection_code(self):
        body = json.dumps({"message": "not a question", "error": "QueryRejectedError", "rejectionCode": "GIBBERISH"})
        result = self._http_error(400, body.encode("utf-8"))
        assert json.loads(result["body"]) == {
            "message": "not a question",
            "error": "QueryRejectedError",
            "rejectionCode": "GIBBERISH",
        }

    def test_http_error_non_json_body_is_not_forwarded(self):
        result = self._http_error(500, b"plain text failure at 10.0.3.7")
        assert result["statusCode"] == 500
        assert "plain text failure" not in result["body"]
        assert json.loads(result["body"]) == {"message": "Context Manager request failed (HTTP 500)"}

    def test_http_error_from_the_runtime_is_not_forwarded(self):
        """A JSON error that is not one of the Context Manager's own (e.g. the runtime's
        authorization failure naming a role ARN) is replaced by a fixed message."""
        secret = "User: arn:aws:sts::123456789012:assumed-role/x is not authorized"
        result = self._http_error(403, json.dumps({"message": secret}).encode())
        assert result["statusCode"] == 403
        assert "arn:aws" not in result["body"]
        result = self._http_error(403, json.dumps({"message": secret, "error": "AccessDeniedException"}).encode())
        assert "arn:aws" not in result["body"]
        assert "AccessDeniedException" not in result["body"]

    def test_http_error_message_is_truncated(self):
        body = json.dumps({"message": "x" * 5000, "error": "ValidationError"}).encode()
        message = json.loads(self._http_error(400, body)["body"])["message"]
        assert len(message) == 500

    def test_url_error_reason_is_not_forwarded(self):
        reason = "[Errno 8] nodename nor servname provided: vpce-0abc.internal"
        with patch.object(handler_module, "_invoke_context_manager", side_effect=URLError(reason)):
            event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hi"})
            result = handler(event, None)
        assert result["statusCode"] == 502
        assert "vpce" not in result["body"]

    def test_url_error_maps_to_502(self):
        with patch.object(handler_module, "_invoke_context_manager", side_effect=URLError("connection refused")):
            event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hi"})
            result = handler(event, None)
        assert result["statusCode"] == 502
        assert "Cannot reach Context Manager" in result["body"]

    def test_rest_timeout_maps_to_diagnosable_504(self):
        # The 29s urlopen budget surfaces as URLError whose .reason is a socket
        # timeout. It must NOT be reported as a 502 "cannot reach" (which reads as a
        # connectivity/down failure and sends builders chasing a phantom bug) --
        # the request reached the Context Manager and is likely still completing
        # server-side. Assert the diagnosable 504 that names the streaming path.
        timeout_err = URLError(TimeoutError("timed out"))
        with patch.object(handler_module, "_invoke_context_manager", side_effect=timeout_err):
            event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hi"})
            result = handler(event, None)
        assert result["statusCode"] == 504
        body = json.loads(result["body"])
        assert body["error"] == "rest_deadline_exceeded"
        assert body["limitMs"] == handler_module.REST_TIMEOUT_MS
        assert "streaming" in body["message"].lower()

    def test_rest_timeout_carries_the_gateway_request_id(self):
        # Serve's own requestId never comes back when the call is cut, so the 504
        # names API Gateway's request id, which the access and Lambda logs carry.
        timeout_err = URLError(TimeoutError("timed out"))
        with patch.object(handler_module, "_invoke_context_manager", side_effect=timeout_err):
            event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hi"})
            event["requestContext"]["requestId"] = "gw-req-123"
            body = json.loads(handler(event, None)["body"])
        assert body["error"] == "rest_deadline_exceeded"
        assert body["requestId"] == "gw-req-123"

    def test_connectivity_url_error_still_502_not_504(self):
        # Negative control for the 504 branch: a genuine connectivity failure
        # (reason is not a timeout) must remain a 502, not be misclassified as the
        # deadline-exceeded case.
        with patch.object(
            handler_module,
            "_invoke_context_manager",
            side_effect=URLError(ConnectionRefusedError("refused")),
        ):
            event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hi"})
            result = handler(event, None)
        assert result["statusCode"] == 502
        assert "Cannot reach Context Manager" in result["body"]
        assert "rest_deadline_exceeded" not in result["body"]

    def test_read_timeout_maps_to_diagnosable_504(self):
        # A read timeout (no response within the budget) is raised by urlopen as a
        # bare TimeoutError rather than URLError, and must also be the 504.
        with patch.object(handler_module, "_invoke_context_manager", side_effect=TimeoutError("timed out")):
            event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hi"})
            result = handler(event, None)
        assert result["statusCode"] == 504
        assert json.loads(result["body"])["error"] == "rest_deadline_exceeded"

    def test_unexpected_exception_maps_to_502(self, caplog):
        with (
            caplog.at_level(logging.ERROR, logger=handler_module.logger.name),
            patch.object(handler_module, "_invoke_context_manager", side_effect=ValueError("oops")),
        ):
            event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "hi"})
            result = handler(event, None)
        assert result["statusCode"] == 502
        assert "ValueError" in result["body"]
        assert "oops" not in result["body"]
        record = next(r for r in caplog.records if r.getMessage() == "context_manager_invocation_failed")
        assert record.exc_info is not None


@pytest.mark.unit
class TestDescribeSchema:
    """GET /namespaces/{ns}/schema proxies to the ontology-api-proxy Lambda."""

    def _fake_proxy_response(self, body: dict, status: int = 200) -> dict:
        """Shape a synthetic Lambda invoke response with an API GW proxy body."""
        return {
            "StatusCode": 200,
            "Payload": io.BytesIO(
                json.dumps(
                    {
                        "statusCode": status,
                        "body": json.dumps(body),
                        "headers": {},
                    }
                ).encode("utf-8")
            ),
        }

    def test_returns_classes_from_proxy(self):
        proxy_body = {
            "classes": [
                {"uri": "urn:c:1", "label": "Policy", "properties": []},
            ],
            "ontologyVersion": "2026-08-12",
        }
        mock_client = MagicMock()
        mock_client.invoke.return_value = self._fake_proxy_response(proxy_body)
        with patch.object(handler_module, "_get_lambda_client", return_value=mock_client):
            event = _api_event("GET", "/namespaces/{namespaceId}/schema", body=None)
            result = handler(event, None)
        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert body["classes"] == proxy_body["classes"]
        assert body["ontologyVersion"] == "2026-08-12"

    def test_forwards_camelcase_query_params_verbatim(self):
        """The ontology-api-proxy renames maxResults→max_results per path; the
        data layer must pass the camelCase form through unchanged so the alias
        is what runs."""
        mock_client = MagicMock()
        mock_client.invoke.return_value = self._fake_proxy_response({"classes": [], "ontologyVersion": ""})
        with patch.object(handler_module, "_get_lambda_client", return_value=mock_client):
            event = _api_event("GET", "/namespaces/{namespaceId}/schema", body=None)
            event["queryStringParameters"] = {"maxResults": "50", "includeProperties": "false"}
            handler(event, None)
        forwarded = json.loads(mock_client.invoke.call_args.kwargs["Payload"].decode())
        assert forwarded["queryStringParameters"] == {"maxResults": "50", "includeProperties": "false"}
        # Canonical Smithy path; api-proxy's alias table routes to /graph/schema.
        assert forwarded["resource"] == "/namespaces/{namespaceId}/schema"

    def test_bearer_token_forwarded(self):
        mock_client = MagicMock()
        mock_client.invoke.return_value = self._fake_proxy_response({"classes": [], "ontologyVersion": ""})
        with patch.object(handler_module, "_get_lambda_client", return_value=mock_client):
            event = _api_event("GET", "/namespaces/{namespaceId}/schema", body=None)
            event["headers"] = {"Authorization": "Bearer forwarded-token"}
            handler(event, None)
        forwarded = json.loads(mock_client.invoke.call_args.kwargs["Payload"].decode())
        assert forwarded["headers"]["Authorization"] == "Bearer forwarded-token"

    def test_the_caller_s_authorizer_context_is_forwarded(self):
        """The proxy reads the caller's metric grant from it: without it the data layer's DescribeSchema
        would be the one schema read past a restricted caller's grant."""
        mock_client = MagicMock()
        mock_client.invoke.return_value = self._fake_proxy_response({"classes": [], "ontologyVersion": ""})
        with patch.object(handler_module, "_get_lambda_client", return_value=mock_client):
            event = _api_event("GET", "/namespaces/{namespaceId}/schema", body=None)
            event["requestContext"]["apiId"] = "a1b2c3"
            handler(event, None)
        forwarded = json.loads(mock_client.invoke.call_args.kwargs["Payload"].decode())
        assert forwarded["requestContext"] == {
            "stage": "data-layer",
            "authorizer": event["requestContext"]["authorizer"],
        }

    def test_without_an_authorizer_context_none_is_forwarded(self):
        """A key with no value would read as an identity the proxy refuses; without one the invoke stays direct."""
        mock_client = MagicMock()
        mock_client.invoke.return_value = self._fake_proxy_response({"classes": [], "ontologyVersion": ""})
        with patch.object(handler_module, "_get_lambda_client", return_value=mock_client):
            event = _api_event("GET", "/namespaces/{namespaceId}/schema", body=None)
            event["requestContext"] = {}
            handler(event, None)
        forwarded = json.loads(mock_client.invoke.call_args.kwargs["Payload"].decode())
        assert forwarded["requestContext"] == {"stage": "data-layer"}

    def test_proxy_error_status_propagates(self):
        proxy_body = {"message": "namespace not found"}
        mock_client = MagicMock()
        mock_client.invoke.return_value = self._fake_proxy_response(proxy_body, status=404)
        with patch.object(handler_module, "_get_lambda_client", return_value=mock_client):
            event = _api_event("GET", "/namespaces/{namespaceId}/schema", body=None)
            result = handler(event, None)
        assert result["statusCode"] == 404
        assert "namespace not found" in result["body"]

    def test_missing_env_var_returns_501(self):
        with patch.object(handler_module, "ONTOLOGY_PROXY_LAMBDA_ARN", ""):
            event = _api_event("GET", "/namespaces/{namespaceId}/schema", body=None)
            result = handler(event, None)
        assert result["statusCode"] == 501
        assert "ONTOLOGY_PROXY_LAMBDA_ARN" in result["body"]

    def test_response_does_not_leak_extra_fields(self):
        """The Smithy output is `classes` + `ontologyVersion` only. A future
        backend change must not add fields to the customer response by accident."""
        proxy_body = {
            "classes": [],
            "ontologyVersion": "v1",
            "namespace": "9142f178-...",  # ontology-engine echoes this today
            "internal_debug": "should never surface",
        }
        mock_client = MagicMock()
        mock_client.invoke.return_value = self._fake_proxy_response(proxy_body)
        with patch.object(handler_module, "_get_lambda_client", return_value=mock_client):
            event = _api_event("GET", "/namespaces/{namespaceId}/schema", body=None)
            result = handler(event, None)
        body = json.loads(result["body"])
        assert set(body.keys()) == {"classes", "ontologyVersion"}

    def test_client_error_on_invoke_maps_to_502(self):
        """A boto3 ClientError from lambda:Invoke is a 502 naming the schema backend."""
        mock_client = MagicMock()
        mock_client.invoke.side_effect = ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}},
            "Invoke",
        )
        with patch.object(handler_module, "_get_lambda_client", return_value=mock_client):
            event = _api_event("GET", "/namespaces/{namespaceId}/schema", body=None)
            result = handler(event, None)
        assert result["statusCode"] == 502
        assert "Failed to invoke schema backend Lambda" in result["body"]
        # And crucially not misdiagnosed as a CM failure.
        assert "Context Manager" not in result["body"]

    def test_malformed_envelope_json_returns_502(self):
        """A non-JSON invoke payload is a 502, not an unhandled exception."""
        mock_client = MagicMock()
        mock_client.invoke.return_value = {
            "StatusCode": 200,
            "Payload": io.BytesIO(b"not-valid-json{{{"),
        }
        with patch.object(handler_module, "_get_lambda_client", return_value=mock_client):
            event = _api_event("GET", "/namespaces/{namespaceId}/schema", body=None)
            result = handler(event, None)
        assert result["statusCode"] == 502
        assert "Schema backend returned invalid JSON" in result["body"]

    def test_function_error_does_not_leak_lambda_internals(self):
        """The FunctionError payload is logged, never returned to the caller."""
        secret_payload = (
            b'{"errorMessage": "Traceback... at /var/task/handler.py line 42: '
            b'arn:aws:iam::123456789012:role/internal-role", "errorType": "RuntimeError"}'
        )
        mock_client = MagicMock()
        mock_client.invoke.return_value = {
            "StatusCode": 200,
            "FunctionError": "Unhandled",
            "Payload": io.BytesIO(secret_payload),
        }
        with patch.object(handler_module, "_get_lambda_client", return_value=mock_client):
            event = _api_event("GET", "/namespaces/{namespaceId}/schema", body=None)
            result = handler(event, None)
        assert result["statusCode"] == 502
        body_text = result["body"]
        assert "Schema backend failed" in body_text
        # Nothing from the Lambda error payload may reach the customer.
        assert "Traceback" not in body_text
        assert "arn:aws:iam" not in body_text
        assert "handler.py" not in body_text
        assert "RuntimeError" not in body_text


@pytest.mark.unit
class TestQueryLengthBoundReportsItsOwnReason:
    """An over-long query reports the length bound, not a missing field."""

    ROUTES = (
        "/namespaces/{namespaceId}/query",
        "/namespaces/{namespaceId}/translate",
        "/namespaces/{namespaceId}/kb/search",
    )

    @staticmethod
    def _limit() -> int:
        from coa_common.constants import MAX_QUERY_CODEPOINTS

        return MAX_QUERY_CODEPOINTS

    @pytest.mark.parametrize("route", ROUTES)
    @pytest.mark.parametrize(
        ("label", "char"),
        [("latin", "a"), ("cjk", "あ"), ("astral", "𠮷")],
    )
    def test_over_limit_query_reports_the_length_bound(self, route, label, char):
        event = _api_event("POST", route, body={"query": char * (self._limit() + 1)})
        result = handler(event, None)
        assert result["statusCode"] == 400
        assert "Missing required field" not in result["body"], (
            f"{label} over-limit query on {route} still reports the field as missing"
        )
        assert str(self._limit()) in result["body"], (
            "the message should name the limit so the caller knows what to trim to"
        )

    @pytest.mark.parametrize(
        ("label", "char"),
        [("latin", "a"), ("cjk", "あ"), ("astral", "𠮷")],
    )
    def test_at_the_limit_is_accepted_in_every_script(self, label, char):
        """The bound is in code points, so every script reaches it at the same count."""
        query = char * self._limit()
        event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": query})
        with patch.object(handler_module, "_invoke_context_manager") as invoke:
            invoke.return_value = {"result": {}, "requestId": "r", "sessionId": "s"}
            result = handler(event, None)
        assert result["statusCode"] == 200, f"{label} query of exactly {self._limit()} code points was rejected"
        assert invoke.call_args.args[0]["query"] == query

    def test_non_string_query_reports_the_type(self):
        event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"query": 42})
        result = handler(event, None)
        assert result["statusCode"] == 400
        assert "must be a string" in result["body"]

    def test_absent_field_still_reports_absence(self):
        """The original message must survive for the case it actually describes."""
        event = _api_event("POST", "/namespaces/{namespaceId}/query", body={"tierOverride": 2})
        result = handler(event, None)
        assert result["statusCode"] == 400
        assert "Missing required field: query" in result["body"]


@pytest.mark.unit
@pytest.mark.parametrize("namespace", ["not-a-uuid", "00000000-0000-0000-0000-000000000000", "oÂ\U00051bae)"])
@pytest.mark.parametrize(
    ("method", "resource"),
    [("POST", "/namespaces/{namespaceId}/query"), ("GET", "/namespaces/{namespaceId}/schema")],
)
def test_malformed_namespace_id_is_400_before_any_backend_call(namespace, method, resource):
    with (
        patch.object(handler_module, "_invoke_context_manager") as invoke,
        patch.object(handler_module, "boto3") as boto,
    ):
        result = handler(_api_event(method, resource, body={"query": "hi"}, namespace=namespace), None)
    assert result["statusCode"] == 400
    assert "UUID v4" in json.loads(result["body"])["message"]
    invoke.assert_not_called()
    boto.client.assert_not_called()


@pytest.mark.unit
def test_query_without_include_llm_usage_does_not_forward_it():
    captured: dict = {}

    def _fake_invoke(payload: dict, token: str) -> dict:
        captured["payload"] = payload
        return {"statusCode": 200, "result": {}}

    with patch.object(handler_module, "_invoke_context_manager", side_effect=_fake_invoke):
        handler(_api_event("POST", "/namespaces/{namespaceId}/query", body={"query": "q"}), None)

    assert "includeLlmUsage" not in captured["payload"]["options"]


_QUERY = "/namespaces/{namespaceId}/query"


def _smithy_error_shapes() -> set[str]:
    """Names of the ``@error`` structures in the serve and common Smithy models."""
    import re
    from pathlib import Path

    models = Path(__file__).resolve().parents[4] / "models" / "src" / "main" / "smithy"
    names: set[str] = set()
    for name in ("serve.smithy", "common.smithy"):
        text = (models / name).read_text()
        names.update(re.findall(r"@error\(\"(?:client|server)\"\)\s*(?:@\w+(?:\([^)]*\))?\s*)*structure (\w+)", text))
    return names


@pytest.mark.unit
class TestErrorTypeHeader:
    """Error responses name their contract error shape in ``X-Amzn-ErrorType``."""

    def test_every_typed_error_is_a_contract_error_shape(self):
        assert handler_module._MODELED_ERROR_TYPES.issubset(_smithy_error_shapes())

    def test_cors_exposes_the_error_type_header(self):
        result = handler(_api_event("POST", _QUERY, body={"query": ""}), None)
        assert result["headers"]["Access-Control-Expose-Headers"] == "x-amzn-ErrorType"

    def test_local_validation_failure_is_a_validation_error(self):
        result = handler(_api_event("POST", _QUERY, body={"query": "   "}), None)
        assert result["statusCode"] == 400
        assert result["headers"]["X-Amzn-ErrorType"] == "ValidationError"
        assert json.loads(result["body"])["error"] == "ValidationError"

    def test_invalid_pin_is_a_validation_error(self):
        result = handler(_api_event("POST", _QUERY, body={"query": "q", "tierOverride": 9}), None)
        assert result["statusCode"] == 400
        assert result["headers"]["X-Amzn-ErrorType"] == "ValidationError"

    @pytest.mark.parametrize(
        ("error", "status"),
        [("QueryRejectedError", 400), ("NamespaceNotFoundError", 404), ("QueryTranslationError", 400)],
    )
    def test_upstream_result_error_keeps_its_type(self, error, status):
        upstream = {"statusCode": status, "error": error, "message": "rejected"}
        with patch.object(handler_module, "_invoke_context_manager", return_value=upstream):
            result = handler(_api_event("POST", _QUERY, body={"query": "q"}), None)
        assert result["statusCode"] == status
        assert result["headers"]["X-Amzn-ErrorType"] == error

    @pytest.mark.parametrize(
        ("error", "status", "code"),
        [("QueryRejectedError", 400, "GIBBERISH"), ("NamespaceNotFoundError", 404, "UNKNOWN_NAMESPACE")],
    )
    def test_upstream_rejection_code_is_kept(self, error, status, code):
        upstream = {"statusCode": status, "error": error, "message": "rejected", "rejectionCode": code}
        with patch.object(handler_module, "_invoke_context_manager", return_value=upstream):
            result = handler(_api_event("POST", _QUERY, body={"query": "q"}), None)
        assert json.loads(result["body"])["rejectionCode"] == code

    @pytest.mark.parametrize(
        ("error", "code"),
        [
            ("QueryRejectedError", "UNKNOWN_NAMESPACE"),  # a code of another type
            ("QueryRejectedError", "arn:aws:iam::123:role/Leak"),  # not a contract value
            ("QueryTranslationError", "GIBBERISH"),  # a type that carries no code
        ],
    )
    def test_upstream_rejection_code_outside_the_contract_is_dropped(self, error, code):
        upstream = {"statusCode": 400, "error": error, "message": "rejected", "rejectionCode": code}
        with patch.object(handler_module, "_invoke_context_manager", return_value=upstream):
            result = handler(_api_event("POST", _QUERY, body={"query": "q"}), None)
        assert "rejectionCode" not in json.loads(result["body"])

    def test_upstream_type_outside_the_allowlist_is_not_forwarded(self):
        upstream = {"statusCode": 400, "error": "arn:aws:iam::123:role/Leak", "message": "x"}
        with patch.object(handler_module, "_invoke_context_manager", return_value=upstream):
            result = handler(_api_event("POST", _QUERY, body={"query": "q"}), None)
        assert "X-Amzn-ErrorType" not in result["headers"]
        assert "error" not in json.loads(result["body"])

    def test_unmodeled_upstream_type_stays_in_body_but_not_header(self):
        upstream = {"statusCode": 504, "error": "TimeoutError", "message": "slow"}
        with patch.object(handler_module, "_invoke_context_manager", return_value=upstream):
            result = handler(_api_event("POST", _QUERY, body={"query": "q"}), None)
        assert "X-Amzn-ErrorType" not in result["headers"]
        assert json.loads(result["body"])["error"] == "TimeoutError"

    def test_http_error_path_sends_the_type_header(self):
        body = json.dumps({"error": "NamespaceNotFoundError", "message": "Namespace not found"}).encode()
        err = HTTPError("https://x", 404, "Not Found", {}, io.BytesIO(body))
        with patch.object(handler_module, "_invoke_context_manager", side_effect=err):
            result = handler(_api_event("POST", _QUERY, body={"query": "q"}), None)
        assert result["statusCode"] == 404
        assert result["headers"]["X-Amzn-ErrorType"] == "NamespaceNotFoundError"

    def test_unreachable_backend_stays_untyped(self):
        with patch.object(handler_module, "_invoke_context_manager", side_effect=URLError("refused")):
            result = handler(_api_event("POST", _QUERY, body={"query": "q"}), None)
        assert result["statusCode"] == 502
        assert "X-Amzn-ErrorType" not in result["headers"]
