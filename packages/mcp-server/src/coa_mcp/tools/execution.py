# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Execution tools — query, translate_sparql, rag_retrieval, graph_traversal via the Context Manager.

Every helper takes an optional ``runtime_session_id``, the AgentCore runtime session the call is routed to
(``clients.context_manager``): it picks the CM microVM, never changes the payload.
"""

from __future__ import annotations

import re
from typing import Any

import structlog
from coa_common.smithy_shapes import normalize_dimensions

from ..clients.context_manager import _INVOKE_TIMEOUT_S, ContextManagerClient, ContextManagerError

logger = structlog.get_logger(__name__)

# MCP calls the Context Manager directly, so the upper bound is the transport
# read timeout, not the REST 29000 ms API Gateway limit.
QUERY_TIMEOUT_MS_MIN = 1
QUERY_TIMEOUT_MS_MAX = _INVOKE_TIMEOUT_S * 1000

# ``sessionId`` accepted on the MCP ``query`` surface so an agent client can
# continue a conversation. Serve loads the last turns of a session only when
# the request carries a ``sessionId``; a call that sets ``start_session`` asks
# serve to start a session (``startSession``), and the envelope returns its id for
# the next call. A call with neither stays stateless.
# Serve issues session ids as ULIDs and keys AgentCore Memory on
# them, so validate the same bounded, conservative identifier shape serve's own
# fields use (e.g. ``namespace``) and reject anything else before the Context
# Manager is called, rather than forward a value the session layer would choke
# on. Ownership of a supplied session id stays enforced in serve, not here.
SESSION_ID_MAX_LENGTH = 128
_SESSION_ID_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")


def _validate_session_id(session_id: str) -> None:
    """Reject a session id that is not a bounded, conservative identifier.

    A serve-issued ULID satisfies this (non-empty, at most
    ``SESSION_ID_MAX_LENGTH`` characters, ``[a-zA-Z0-9][a-zA-Z0-9_-]*``).
    Anything else — a non-string, an empty string, an over-long value, or one
    carrying stray characters — raises ``ValueError`` before the Context
    Manager is called, the same posture ``timeoutMs`` takes, instead of being
    handed to the session layer.
    """
    if (
        not isinstance(session_id, str)
        or not 1 <= len(session_id) <= SESSION_ID_MAX_LENGTH
        or not _SESSION_ID_PATTERN.fullmatch(session_id)
    ):
        raise RequestValidationError(
            f"Invalid sessionId. Must be a string of 1 to {SESSION_ID_MAX_LENGTH} "
            "characters matching [a-zA-Z0-9][a-zA-Z0-9_-]*."
        )


class RequestValidationError(ValueError):
    """Caller input is invalid before a Context Manager request is sent."""


def _build_cm_profile(profile: dict) -> dict:
    """Build the profile dict the CM entrypoint expects.

    The CM strips globalRoles/resourceRoles (security) but reads userId
    and groups to resolve roles authoritatively from its own RRM table.
    We pass the original IdP groups (not the already-resolved globalRoles)
    so the CM can query Group::<idp_group> in the RRM table.
    """
    return {
        "userId": profile.get("userId", ""),
        "groups": profile.get("idpGroups") or profile.get("globalRoles", []),
        "namespace": profile.get("namespace", ""),
    }


def _raise_for_cm_error(response: dict) -> None:
    """Raise ContextManagerError if CM signalled a >=400 status, or failed with no status at all.

    Data-layer's handler forwards CM's ``statusCode`` verbatim; the MCP tool
    layer must not silently downgrade every failure to a 500. Callers that
    catch ``ContextManagerError`` can preserve the code, and tell two errors with
    one code apart by ``error_type`` (a 404 ``NoResultError`` is not a missing namespace).

    An exception that escapes serve's entrypoint comes as bedrock-agentcore's own event, which has
    no ``statusCode``, as a successful answer has none, and no ``result``, but an ``error_type`` and
    a string ``error``, the exception's text. That shape alone tells it apart, whatever the SDK's
    ``message`` says, and its text is not passed on.
    """
    if (
        "statusCode" not in response
        and "result" not in response
        and "error_type" in response
        and isinstance(response.get("error"), str)
    ):
        raise ContextManagerError(500, "Context Manager failed while answering")
    status_code = response.get("statusCode")
    if isinstance(status_code, int) and status_code >= 400:
        message = response.get("message") or response.get("error") or "Context Manager error"
        rejection_code = response.get("rejectionCode")
        error_type = response.get("error")
        raise ContextManagerError(
            status_code,
            str(message),
            rejection_code=rejection_code if isinstance(rejection_code, str) else None,
            error_type=error_type if isinstance(error_type, str) else None,
        )


async def execute_query(
    cm_client: ContextManagerClient,
    query: str,
    namespace_id: str,
    profile: dict,
    bearer_token: str,
    *,
    execute: bool | None = None,
    tier_override: int | None = None,
    mode: str | None = None,
    strategy: str | None = None,
    dimensions: list[dict] | None = None,
    include_supporting: bool = True,
    include_debug_info: bool = False,
    max_results: int = 1000,
    timeout_ms: int | float | None = None,
    name_catalog: bool | None = None,
    runtime_session_id: str | None = None,
    allow_clarification: bool | None = None,
    answers_clarification: dict | None = None,
    session_id: str | None = None,
    start_session: bool = False,
    request_id: str,
) -> dict[str, Any]:
    """End-to-end NL query with tiered resolution.

    Mirrors the Smithy ``Query`` operation on the data-layer service — the
    payload keys and response envelope match one-for-one so a client can call
    either surface identically. Options mapped from Smithy input fields:
    ``execute``, ``tierOverride``, ``mode``, ``strategy``, ``dimensions``,
    ``includeSupporting``, ``maxResults``, ``timeoutMs``, ``nameCatalog``, ``allowClarification``,
    ``answersClarification``.

    ``strategy`` pins the resolution path (the only way to reach Ontop/VKG
    deliberately). ``timeout_ms`` may request a shorter budget than the transport
    allows; it must be an int in range (bools, floats and strings are rejected,
    since ``int(1.5)`` would smuggle a 1ms budget).

    ``allowClarification`` and ``answersClarification`` are forwarded as given;
    the Context Manager validates them against the Smithy contract (a real
    boolean; ``{id}`` or ``{id, text}`` with the ``ClarificationAnswer`` bounds)
    and rejects anything else with a 400, which surfaces as a tool error.

    Returns the ``{result, requestId, sessionId}`` envelope. Raises
    :class:`ContextManagerError` on CM >=400 and :class:`RequestValidationError` on invalid
    ``timeout_ms`` or a non-bool ``include_debug_info``.

    ``session_id`` continues an earlier conversation: serve loads the last turns
    of a session only for a request that carries ``sessionId``. ``start_session``
    asks serve to start a session (``startSession``) and returns its id, so a
    follow-up resolves against the previous turn when the caller passes it back;
    with neither, the call is stateless and nothing of it is stored. ``session_id`` is
    forwarded at the payload top level (where serve reads it), validated with
    :func:`_validate_session_id`, and rejected with ``ValueError`` if malformed.
    Serve validates that the caller owns a supplied session id; this tool does
    not weaken that check.
    """
    if not isinstance(include_debug_info, bool):
        raise RequestValidationError("Invalid includeDebugInfo. Must be a boolean.")
    if timeout_ms is not None and (
        isinstance(timeout_ms, bool)
        or not isinstance(timeout_ms, int)
        or not QUERY_TIMEOUT_MS_MIN <= timeout_ms <= QUERY_TIMEOUT_MS_MAX
    ):
        raise RequestValidationError(
            f"Invalid timeoutMs. Must be an integer from {QUERY_TIMEOUT_MS_MIN} to {QUERY_TIMEOUT_MS_MAX}."
        )
    if name_catalog is not None and not isinstance(name_catalog, bool):
        raise RequestValidationError("Invalid nameCatalog. Must be a boolean.")
    if session_id is not None:
        _validate_session_id(session_id)
    payload: dict[str, Any] = {
        "query": query,
        "namespace": namespace_id,
        "profile": _build_cm_profile(profile),
        "options": {"maxResults": min(max_results, 10000)},
        "requestId": request_id,
    }
    if execute is False:
        payload["options"]["execute"] = False
    if tier_override is not None:
        payload["options"]["tierOverride"] = tier_override
    if mode is not None:
        payload["options"]["mode"] = mode
    if strategy is not None:
        payload["options"]["strategy"] = strategy
    if dimensions:
        # Smithy DimensionFilterList arrives as ``[{name, value}, ...]``; CM's
        # Tier-1 ``substitute_dimensions`` calls ``.items()`` and expects a
        # mapping. Normalize here so a Tier-1 metric query with dimensions does
        # not 500 with ``AttributeError``.
        normalized = normalize_dimensions(dimensions)
        if normalized:
            payload["options"]["dimensions"] = normalized
    if not include_supporting:
        payload["options"]["includeSupporting"] = False
    if include_debug_info:
        payload["options"]["includeDebugInfo"] = True
    if timeout_ms is not None:
        payload["options"]["timeoutMs"] = timeout_ms
    if name_catalog is not None:
        payload["options"]["nameCatalog"] = name_catalog
    if allow_clarification is not None:
        payload["options"]["allowClarification"] = allow_clarification
    if answers_clarification is not None:
        payload["options"]["answersClarification"] = answers_clarification
    if session_id is not None:
        # Top level, not inside ``options``: serve reads ``payload["sessionId"]``
        # to resume the session's history.
        payload["sessionId"] = session_id
    elif start_session:
        # Only on request: a one-shot agent call stays stateless (no stored turn,
        # no session in the user's session list); the caller asks for a session on
        # the first question of a conversation it will follow up on.
        payload["startSession"] = True

    response = await cm_client.invoke(payload, bearer_token, runtime_session_id=runtime_session_id)
    _raise_for_cm_error(response)
    return {
        "result": response.get("result", _strip_envelope(response)),
        "requestId": response.get("requestId"),
        "sessionId": response.get("sessionId"),
    }


async def execute_translate_sparql(
    cm_client: ContextManagerClient,
    query: str,
    namespace_id: str,
    profile: dict,
    bearer_token: str,
    *,
    runtime_session_id: str | None = None,
    request_id: str,
) -> dict[str, Any]:
    """Translate NL to SPARQL using the published ontology.

    Response shape matches the Smithy ``TranslateSPARQL`` output:
    ``{sparqlQuery, confidence, trace, ontologyVersion}``.
    """
    payload: dict[str, Any] = {
        "action": "translate",
        "query": query,
        "namespace": namespace_id,
        "profile": _build_cm_profile(profile),
        "requestId": request_id,
    }

    response = await cm_client.invoke(payload, bearer_token, runtime_session_id=runtime_session_id)
    _raise_for_cm_error(response)
    unwrapped = _strip_envelope(response)

    sparql = unwrapped.get("sparqlQuery") or unwrapped.get("sparql_generated") or unwrapped.get("queryUsed", "")
    return {
        "sparqlQuery": sparql,
        "confidence": unwrapped.get("confidence", {"score": 0.0, "rationale": ""}),
        "trace": unwrapped.get("trace", []),
        "ontologyVersion": unwrapped.get("ontologyVersion"),
    }


async def execute_rag_retrieval(
    cm_client: ContextManagerClient,
    query: str,
    namespace_id: str,
    profile: dict,
    bearer_token: str,
    *,
    top_k: int = 10,
    min_score: float | None = None,
    source_filter: list[str] | None = None,
    entity_filter: list[str] | None = None,
    runtime_session_id: str | None = None,
    request_id: str,
) -> dict[str, Any]:
    """Retrieve semantically similar document chunks from the knowledge base.

    Response shape matches the Smithy ``KBSearch`` output:
    ``{chunks, trace, queryEmbeddingModel}``.
    """
    payload: dict[str, Any] = {
        "action": "kbSearch",
        "query": query,
        "namespace": namespace_id,
        "profile": _build_cm_profile(profile),
        "options": {"topK": min(top_k, 100)},
        "requestId": request_id,
    }
    if min_score is not None:
        payload["options"]["minScore"] = min_score
    if source_filter:
        payload["options"]["sourceFilter"] = source_filter
    if entity_filter:
        payload["options"]["entityFilter"] = entity_filter

    response = await cm_client.invoke(payload, bearer_token, runtime_session_id=runtime_session_id)
    _raise_for_cm_error(response)
    unwrapped = _strip_envelope(response)

    return {
        "chunks": unwrapped.get("chunks") or unwrapped.get("supportingContent") or [],
        "trace": unwrapped.get("trace", []),
        "queryEmbeddingModel": unwrapped.get("queryEmbeddingModel"),
    }


async def execute_graph_traversal(
    cm_client: ContextManagerClient,
    start_uri: str,
    namespace_id: str,
    profile: dict,
    bearer_token: str,
    *,
    max_depth: int = 2,
    direction: str = "both",
    max_results: int = 100,
    relationship_filter: list[str] | None = None,
    runtime_session_id: str | None = None,
    request_id: str,
) -> dict[str, Any]:
    """Traverse the semantic graph for entity relationships and context.

    Response shape matches the Smithy ``GraphTraverse`` output:
    ``{entities, relationships, trace}``.
    """
    _VALID_DIRECTIONS = ("outgoing", "incoming", "both")
    if direction not in _VALID_DIRECTIONS:
        raise RequestValidationError(f"Invalid direction '{direction}': must be one of {_VALID_DIRECTIONS}")

    options: dict[str, Any] = {
        "startUri": start_uri,
        "maxDepth": min(max_depth, 5),
        "direction": direction,
        "maxResults": min(max_results, 1000),
    }
    if relationship_filter:
        options["relationshipFilter"] = relationship_filter

    payload: dict[str, Any] = {
        "action": "graphTraverse",
        "namespace": namespace_id,
        "profile": _build_cm_profile(profile),
        "options": options,
        "requestId": request_id,
    }

    response = await cm_client.invoke(payload, bearer_token, runtime_session_id=runtime_session_id)
    _raise_for_cm_error(response)
    unwrapped = _strip_envelope(response)

    graph_context = unwrapped.get("graphContext") or unwrapped.get("graph_context") or {}
    return {
        "entities": graph_context.get("entities") or unwrapped.get("entities", []),
        "relationships": graph_context.get("relationships") or unwrapped.get("relationships", []),
        "trace": unwrapped.get("trace", []),
    }


def _strip_envelope(response: dict) -> dict[str, Any]:
    """Return the inner CM result body, whether or not it was wrapped.

    The CM ``@app.entrypoint`` sometimes returns ``{"result": {...}, ...}``
    and sometimes returns the operation body flat; the operation-specific
    helpers above tolerate both.
    """
    if isinstance(response.get("result"), dict):
        return response["result"]
    return response
