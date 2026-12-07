# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Strict MCP result contracts and bounded result builders."""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal, TypeAlias

from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, ConfigDict

ResultState: TypeAlias = Literal["OK", "EMPTY"]  # noqa: UP040 - Pydantic resolves this alias at runtime.
ErrorCode: TypeAlias = Literal[  # noqa: UP040 - Pydantic resolves this alias at runtime.
    "NAMESPACE_UNAVAILABLE",
    "AUTHENTICATION_REQUIRED",
    "INVALID_REQUEST",
    "SERVICE_UNAVAILABLE",
    "INTERNAL_ERROR",
]

_ERROR_MESSAGES: dict[ErrorCode, str] = {
    "NAMESPACE_UNAVAILABLE": "The namespace is unavailable.",
    "AUTHENTICATION_REQUIRED": "Authentication is required.",
    "INVALID_REQUEST": "The request is invalid.",
    "SERVICE_UNAVAILABLE": "The service is unavailable.",
    "INTERNAL_ERROR": "The request could not be completed.",
}


class ResultNormalizationError(ValueError):
    """A successful backend response did not match the tool's result contract."""


class SemanticErrorModel(BaseModel):
    """Caller-safe semantic failure with no undeclared fields."""

    model_config = ConfigDict(extra="forbid")

    code: ErrorCode
    message: str
    correlationId: str | None = None


class ListMetricsSuccessModel(BaseModel):
    """Successful ``list_metrics`` payload."""

    model_config = ConfigDict(extra="allow")

    state: ResultState
    metrics: list[dict[str, Any]] | None = None
    models: list[dict[str, Any]] | None = None
    namespace: str | None = None
    nextToken: str | None = None


class ListNamespacesSuccessModel(BaseModel):
    """Successful ``list_namespaces`` payload."""

    model_config = ConfigDict(extra="forbid")

    state: ResultState
    namespaces: list[NamespaceSummaryModel]
    nextToken: str | None = None


class NamespaceSummaryModel(BaseModel):
    """Namespace summary projected by the authoritative namespace list handler."""

    model_config = ConfigDict(extra="forbid")

    namespaceId: str
    name: str
    displayName: str | None = None
    status: Literal["ACTIVE", "ARCHIVED", "DELETING", "DELETED", "DELETE_FAILED"]
    language: str
    sourceCount: int | None = None
    createdAt: str | None = None
    updatedAt: str | None = None


class DescribeSchemaSuccessModel(BaseModel):
    """Successful ``describe_schema`` payload."""

    model_config = ConfigDict(extra="allow")

    state: ResultState
    classes: list[dict[str, Any]]
    ontologyVersion: str | None = None


class QuerySuccessModel(BaseModel):
    """Successful ``query`` payload."""

    model_config = ConfigDict(extra="allow")

    state: ResultState
    result: dict[str, Any]
    requestId: str | None = None
    sessionId: str | None = None


class TranslateSparqlSuccessModel(BaseModel):
    """Successful ``translate_sparql`` payload."""

    model_config = ConfigDict(extra="allow")

    state: ResultState
    sparqlQuery: str


class RagRetrievalSuccessModel(BaseModel):
    """Successful ``rag_retrieval`` payload."""

    model_config = ConfigDict(extra="allow")

    state: ResultState
    chunks: list[dict[str, Any]]


class GraphTraversalSuccessModel(BaseModel):
    """Successful ``graph_traversal`` payload."""

    model_config = ConfigDict(extra="allow")

    state: ResultState
    entities: list[dict[str, Any]]
    relationships: list[dict[str, Any]]


ListMetricsToolResult: TypeAlias = Annotated[  # noqa: UP040 - FastMCP reads Annotated metadata at runtime.
    CallToolResult,
    ListMetricsSuccessModel | SemanticErrorModel,
]
ListNamespacesToolResult: TypeAlias = Annotated[  # noqa: UP040
    CallToolResult,
    ListNamespacesSuccessModel | SemanticErrorModel,
]
DescribeSchemaToolResult: TypeAlias = Annotated[  # noqa: UP040 - FastMCP reads Annotated metadata at runtime.
    CallToolResult,
    DescribeSchemaSuccessModel | SemanticErrorModel,
]
QueryToolResult: TypeAlias = Annotated[  # noqa: UP040
    CallToolResult, QuerySuccessModel | SemanticErrorModel
]
TranslateSparqlToolResult: TypeAlias = Annotated[  # noqa: UP040
    CallToolResult, TranslateSparqlSuccessModel | SemanticErrorModel
]
RagRetrievalToolResult: TypeAlias = Annotated[  # noqa: UP040
    CallToolResult, RagRetrievalSuccessModel | SemanticErrorModel
]
GraphTraversalToolResult: TypeAlias = Annotated[  # noqa: UP040
    CallToolResult, GraphTraversalSuccessModel | SemanticErrorModel
]


class DeleteMetricResourceSuccessModel(BaseModel):
    """The empty JSON object returned after a metric or segment is deleted."""

    model_config = ConfigDict(extra="forbid")


class DeleteMetricResourceResultModel(BaseModel):
    """Structured result envelope for a successful metric or segment deletion."""

    model_config = ConfigDict(extra="forbid")

    result: DeleteMetricResourceSuccessModel


DeleteMetricResourceToolResult: TypeAlias = Annotated[CallToolResult, DeleteMetricResourceResultModel]  # noqa: UP040


def successful_result(payload: dict[str, Any]) -> CallToolResult:
    """Build matching text and structured success content."""
    return CallToolResult(
        isError=False,
        content=[TextContent(type="text", text=json.dumps(payload, indent=2, default=str))],
        structuredContent={"result": payload},
    )


def semantic_error_result(code: ErrorCode, *, correlation_id: str | None = None) -> CallToolResult:
    """Build a fixed, caller-safe semantic failure."""
    payload: dict[str, Any] = {"code": code, "message": _ERROR_MESSAGES[code]}
    if correlation_id is not None:
        payload["correlationId"] = correlation_id
    return CallToolResult(
        isError=True,
        content=[TextContent(type="text", text=json.dumps(payload, indent=2))],
        structuredContent={"result": payload},
    )


def normalize_list_metrics(payload: dict[str, Any]) -> dict[str, Any]:
    """Add the explicit state while preserving the current result shape.

    The backend answers ``metrics``, ``models`` or both, as the request's view asks; at least one must be a list.
    """
    if "metrics" not in payload and "models" not in payload:
        raise ValueError("list_metrics backend response has no metrics list")
    metrics, models = payload.get("metrics", []), payload.get("models", [])
    if not isinstance(metrics, list):
        raise ValueError("list_metrics backend response has no metrics list")
    if not isinstance(models, list):
        raise ValueError("list_metrics backend response has invalid models")
    normalized = dict(payload)
    normalized["state"] = "EMPTY" if not metrics and not models and not payload.get("nextToken") else "OK"
    return normalized


def normalize_list_namespaces(payload: dict[str, Any]) -> dict[str, Any]:
    """Add state while preserving backend-owned summaries and pagination."""
    namespaces = payload.get("namespaces")
    if not isinstance(namespaces, list):
        raise ResultNormalizationError("list_namespaces backend response has no namespaces list")
    normalized = dict(payload)
    normalized["state"] = "EMPTY" if not namespaces and not payload.get("nextToken") else "OK"
    return normalized


def normalize_describe_schema(payload: dict[str, Any]) -> dict[str, Any]:
    """Add the explicit state while preserving the current result shape."""
    classes = payload.get("classes")
    if not isinstance(classes, list):
        raise ValueError("describe_schema backend response has no classes list")
    normalized = dict(payload)
    normalized["state"] = "EMPTY" if not classes else "OK"
    return normalized


def normalize_query(payload: dict[str, Any]) -> dict[str, Any]:
    """Classify only an explicit row-shaped answer with no rows or evidence as empty."""
    result = payload.get("result")
    if not isinstance(result, dict):
        raise ResultNormalizationError("query backend response has no result object")
    rows = result.get("resultRows")
    evidence = result.get("supportingContent")
    normalized = dict(payload)
    normalized["state"] = "EMPTY" if rows == [] and evidence in (None, []) else "OK"
    return normalized


def normalize_translate_sparql(payload: dict[str, Any]) -> dict[str, Any]:
    """Translation success is always OK, including authorization-withheld SPARQL."""
    if not isinstance(payload.get("sparqlQuery"), str):
        raise ResultNormalizationError("translate_sparql backend response has no SPARQL string")
    return {**payload, "state": "OK"}


def normalize_rag_retrieval(payload: dict[str, Any]) -> dict[str, Any]:
    """Classify an authorized response with no chunks as empty."""
    chunks = payload.get("chunks")
    if not isinstance(chunks, list):
        raise ResultNormalizationError("rag_retrieval backend response has no chunks list")
    return {**payload, "state": "EMPTY" if not chunks else "OK"}


def normalize_graph_traversal(payload: dict[str, Any]) -> dict[str, Any]:
    """Classify the pre-suppression graph response."""
    entities = payload.get("entities")
    relationships = payload.get("relationships")
    if not isinstance(entities, list) or not isinstance(relationships, list):
        raise ResultNormalizationError("graph_traversal backend response has no graph lists")
    return {**payload, "state": "EMPTY" if not entities and not relationships else "OK"}
