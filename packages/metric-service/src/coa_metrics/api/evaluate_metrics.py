# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""EvaluateMetrics: one structured Tier 1 call over the governed store, through the tier1 seam (Part B).

The body is checked against the Smithy-generated ``EvaluateMetricsRequestContent``; the raw body then
goes to ``tier1.metric_evaluate``, whose binder refuses any key the model does not declare.
The namespace's governed catalog is read from the Neptune envelope store. The answering source is the
one main registered for the entity's dataset, mapped by ``source_from_record``: its dialect
picks the firewall's parser and its id routes the one execution. A refusal is a typed 200 and never
falls back to another tier.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import tempfile
import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import structlog
from coa_common import request_validation
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.entities import RdfIriIdentity, SqlKeyIdentity
from coa_common.governed_model.metrics import SqlStatementMeasure
from coa_common.governed_model.refusals import INVALID_DATASET, UNSUPPORTED_KIND, ModelError
from coa_common.governed_model.sources import DEFAULT_MAX_ROWS, MAX_ROWS, Source, source_from_record
from coa_common.read_deadline import check_read_deadline, read_deadline
from coa_common.refusal_registry import SERVED_PROFILE_VERSION, public_code, refusal_meaning, refusal_message
from coa_common.response import api_response
from coa_common.settings import (
    DEFAULT_QUERY_INTEGRATION_TIMEOUT_S,
    QUERY_BUDGET_HEADER,
    env_seconds,
    gateway_elapsed_s,
    query_integration_timeout_s,
)
from coa_control_plane_server.models.compile_metrics_request_content import (  # type: ignore[import-untyped]
    CompileMetricsRequestContent,
)
from coa_control_plane_server.models.evaluate_metrics_request_content import (  # type: ignore[import-untyped]
    EvaluateMetricsRequestContent,
)
from coa_serve.clients.athena import AthenaQueryExecutor
from coa_serve.clients.base import QueryResult
from coa_serve.clients.composite_executor import CompositeQueryExecutor
from coa_serve.clients.sources_registry import SourcesRegistry
from coa_serve.deadline import Deadline
from coa_serve.tier1.governed_catalog import measure_catalog
from coa_serve.tier1.metric_evaluate import EvaluateResult, answer_to_wire, compile_metrics, evaluate_metrics
from coa_serve.tier1.metric_types import Op, RefusalReason, ResultTruncatedError
from coa_serve.tier1.value_index import typed_rows
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError
from coa_serve.tier2.table_columns import request_columns_scope

from coa_metrics import metric_grant, readable_catalog
from coa_metrics.api import filters as filter_rules
from coa_metrics.api import graph_source, graph_timing, sql_members, tabular
from coa_metrics.api.definition_refusals import validate_request
from coa_metrics.api.schema_visibility import visibility_from_event, withhold_evaluated_query
from coa_metrics.data_grant import graph_source_restricted
from coa_metrics.governed_store import NeptuneEnvelopeStore
from coa_metrics.neptune_client import MetricNeptuneClient

MAX_GROUPS = 1000
REST_BUDGET_S = DEFAULT_QUERY_INTEGRATION_TIMEOUT_S
MCP_BUDGET_S = 140.0
"""A direct invocation's budget unless ``METRIC_MCP_BUDGET_S`` sets it (the deployment keeps it 5 s under the
function's timeout): the default is 10 s under the 150 s timeout."""
RETURN_MARGIN_S = 2.0
MIN_CALLER_BUDGET_MS = 1000
"""The REST integration ceiling: ``timeoutMs`` may ask for less, never more."""
DEADLINE_EXHAUSTED = {
    "status": "refused",
    "code": "deadline_exhausted",
    "message": "the call's time budget was spent before a statement could be submitted; nothing ran. Retry, or narrow "
    "the call (fewer segments, a smaller read)",
    "answerExecutions": 0,
}
_ENGINE_TYPES = frozenset(
    {"tinyint", "smallint", "integer", "int", "bigint", "real", "float", "double", "decimal", "boolean"}
    | {"varchar", "char", "string", "date", "timestamp", "time"}
)
"""Engine column types whose string cells type exactly (``value_index.typed_rows``) or stay strings."""
DECODE_MARGIN_S = 0.25
# Most of this Lambda's budget belongs to the warehouse query, so the scan-column
# load gets a small slice of it; past that the firewall denies the names it could
# not check rather than the request overrunning its deadline.
COLUMNS_LOAD_BUDGET_S = 5.0
"""Kept back from tier1's execution bound for decoding and the response."""
DEFAULT_MAX_SEGMENTS = 8
"""The segment limit of one call; ``COA_MAX_SEGMENTS`` raises or lowers it per deployment."""
_HANDLER_ONLY = ("timeoutMs", "expectedMetricRevisions")
"""Members the handler reads itself; the shared request validator never sees them."""
_COMPILE_HANDLER_ONLY = ("expectedMetricRevisions",)
"""CompileMetrics executes nothing, so it declares no ``timeoutMs``: one sent is ``undeclared_field``."""
_COMPILE_MEMBERS = ("status", "code", "message", "profileVersion", "language", "dialect", "dataSourceId", "query")
"""The members of a CompileMetrics answer: no rows and no execution counters, as nothing runs."""
REVISION_MISMATCH = {
    "status": "refused",
    "code": "revision_mismatch",
    "message": "a named segment or metric is no longer at the revision the call expects; read it again and repeat "
    "the call with its current revision",
    "answerExecutions": 0,
}
GRAPH_SOURCE_UNUSABLE = "graph_source_unusable"  # refusal_codes.json; the refusal carries a plain `message`
GRAPH_GRANT_REFUSED = {"status": "refused", "code": "guard_denied", "answerExecutions": 0}
Pins = tuple[list[tuple[object, object]], dict[str, object]]
MAX_SAFE_INTEGER = 2**53 - 1
_OP_VALUES = frozenset(op.value for op in Op)
PROFILE_LIMITS = frozenset({"unsupported_read", "unsupported_composition"})
"""Refusals that say what this profile serves, not what is wrong with the call."""
_LOOP = asyncio.new_event_loop()
"""One event loop for every invocation of a warm container, so pooled async connections stay usable."""
_LOOP_LOCK = threading.Lock()
logger = structlog.get_logger(__name__)
_SQLGLOT_DIALECTS = {
    "POSTGRESQL": "postgres",
    "TRINO": "trino",
    "REDSHIFT": "redshift",
    "MYSQL": "mysql",
    "SNOWFLAKE": "snowflake",
    "DATABRICKS": "databricks",
}

_registry: SourcesRegistry | None = None
_executor: CompositeQueryExecutor | None = None


def _sources_registry() -> SourcesRegistry:
    global _registry
    if _registry is None:
        _registry = SourcesRegistry(
            table_name=os.environ.get("DATA_SOURCES_TABLE", ""), namespaces_table=os.environ.get("NAMESPACES_TABLE", "")
        )
    return _registry


def _query_executor() -> CompositeQueryExecutor:
    """The executor serve uses (Athena, with the direct-JDBC fast path when a sources table is configured)."""
    global _executor
    if _executor is None:
        registry = _sources_registry()
        source_db = None
        table = os.environ.get("DATA_SOURCES_TABLE", "")
        if table and os.environ.get("SCL_DISABLE_JDBC_DISPATCH", "").lower() != "true":
            from coa_serve.clients.source_db import SourceDBQueryExecutor  # noqa: PLC0415  (optional driver stack)

            source_db = SourceDBQueryExecutor(data_sources_table=table, sources_registry=registry)
        _executor = CompositeQueryExecutor(
            athena_executor=AthenaQueryExecutor(sources_registry=registry, stop_on_timeout=True),
            source_db_executor=source_db,
            firewall=SQLFirewall(),
            sources_registry=registry,
        )
    return _executor


def _firewall() -> SQLFirewall:
    """The SQL firewall's safety and table/column rules; the API's authorizer authorizes the namespace's action."""
    return SQLFirewall(NullCedarAuthorizer())


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """POST /namespaces/{namespaceId}/evaluate-metrics."""
    deadline = _channel_deadline(event, context)
    body, error = _exact_json_body(event)
    # JSON decimals are Decimal; only the parser's NaN and infinity extensions are floats.
    if isinstance(body, dict) and isinstance(body.get("timeoutMs"), float):
        body, error = None, api_response(400, {"message": "Invalid JSON in request body"})
    return _handle(
        event,
        "EvaluateMetrics",
        lambda body: validate_request(_schema_view(body), EvaluateMetricsRequestContent),
        _caller_deadline(deadline, body),
        body,
        error,
        compile_only=False,
    )


def channel_budget_s(event: dict[str, Any], context: Any) -> float:
    """A direct MCP evaluation's budget; API Gateway requests retain the REST ceiling."""
    request_context = (event or {}).get("requestContext") or {}
    budget = float(query_integration_timeout_s())
    if request_context.get("stage") == "mcp" and not request_context.get("apiId"):
        budget = env_seconds("METRIC_MCP_BUDGET_S", MCP_BUDGET_S)
    return _lambda_budget_s(context, budget)


def _lambda_budget_s(context: Any, budget: float, elapsed: float = 0.0) -> float:
    remaining = getattr(context, "get_remaining_time_in_millis", None)
    if callable(remaining):
        budget = min(budget, max(0.0, remaining() / 1000 - RETURN_MARGIN_S) + elapsed)
    return budget


def _hop_budget_s(event: dict[str, Any], ceiling: float) -> float:
    for name, value in (event.get("headers") or {}).items():
        if (
            name.lower() == QUERY_BUDGET_HEADER.lower()
            and isinstance(value, str)
            and value.isascii()
            and value.isdigit()
            and len(value) <= 6
        ):
            return min(ceiling, int(value) / 1000)
    return ceiling


def _channel_deadline(event: dict[str, Any], context: Any) -> Deadline:
    """Start the channel clock before admission and retain the Lambda return margin even below one second."""
    request_context = event.get("requestContext") or {}
    if request_context.get("apiId") and "requestTimeEpoch" in request_context:
        elapsed = gateway_elapsed_s(request_context)
        budget = _lambda_budget_s(context, query_integration_timeout_s() - 1.0, elapsed)
        return Deadline(budget_s=_hop_budget_s(event, budget), _start=time.monotonic() - elapsed)
    return Deadline(budget_s=_hop_budget_s(event, channel_budget_s(event, context)))


def _caller_deadline(deadline: Deadline, body: Any) -> Deadline:
    timeout_ms = body.get("timeoutMs") if isinstance(body, dict) else None
    if isinstance(timeout_ms, (int, float, Decimal)) and not isinstance(timeout_ms, bool):
        return replace(deadline, budget_s=float(_caller_budget_ms(timeout_ms, deadline.budget_s)) / 1000)
    return deadline


def compile_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """POST /namespaces/{namespaceId}/evaluate-metrics/compile: the statement an EvaluateMetrics call would run.

    The call is read, authorized, validated, bound, compiled and guarded exactly as EvaluateMetrics does it, then
    returned (SQL or SPARQL) without being executed. A call EvaluateMetrics refuses before execution is refused here
    with the same code.
    """
    deadline = _channel_deadline(event, context)
    body, error = _exact_json_body(event)
    return _handle(
        event,
        "CompileMetrics",
        lambda body: validate_request(_schema_view(body), CompileMetricsRequestContent),
        deadline,
        body,
        error,
        compile_only=True,
    )


def _handle(
    event: dict[str, Any],
    surface: str,
    validate: Callable[[Any], Any],
    deadline: Deadline,
    body: Any,
    error: dict[str, Any] | None,
    *,
    compile_only: bool,
) -> dict[str, Any]:
    """The shared EvaluateMetrics/CompileMetrics flow, timed: a graph call logs ``graph_evaluate_timing`` once."""
    opened = graph_timing.begin(surface, (event.get("pathParameters") or {}).get("namespaceId", ""))
    status: int | None = None
    try:
        response = _handle_call(event, surface, validate, deadline, body, error, compile_only=compile_only)
        status = response.get("statusCode")
        return response
    finally:
        graph_timing.finish(opened, status)


def _handle_call(
    event: dict[str, Any],
    surface: str,
    validate: Callable[[Any], Any],
    deadline: Deadline,
    body: Any,
    error: dict[str, Any] | None,
    *,
    compile_only: bool,
) -> dict[str, Any]:
    """The shared EvaluateMetrics/CompileMetrics flow.

    The channel deadline starts before authorization and validation.
    """
    namespace = (event.get("pathParameters") or {}).get("namespaceId", "")
    if not namespace:
        return api_response(400, {"message": "namespace is required"})
    try:
        with graph_timing.phase("authorize"), _LOOP_LOCK:
            grant = _LOOP.run_until_complete(_caller_grant(event, namespace, surface, deadline))
    except metric_grant.GrantRefusedError as refused:
        return refused.response
    except TimeoutError:
        return metric_grant.unresolved_read(event).response
    if error is not None:
        return error
    if _names_a_nul(body):  # no object name holds NUL; the compiler's private keys do
        return api_response(400, {"message": "a name in the request contains a NUL character"})
    checked = validate(body)
    if isinstance(checked, dict):
        return checked
    handler_only = _COMPILE_HANDLER_ONLY if compile_only else _HANDLER_ONLY
    try:
        with _LOOP_LOCK:
            answer = _LOOP.run_until_complete(
                _evaluate(
                    namespace,
                    _seam_request(body),
                    deadline,
                    _pins(body),
                    lambda serves: _shape_refusal(body, serves_groups=serves, handler_only=handler_only),
                    body.get("filters"),
                    grant,
                    compile_only=compile_only,
                )
            )
    except _UnknownNamespace:
        return api_response(404, {"message": f"namespace {namespace!r} was not found"})
    except _Unavailable:
        return api_response(503, {"message": "the metric catalog is unavailable; retry later"})
    with graph_timing.phase("decode"):
        if compile_only:  # SQL needs viewSource, SPARQL viewOntology, as for EvaluateMetrics' query
            return api_response(
                200, withhold_evaluated_query(_compile_wire(_public_codes(answer)), visibility_from_event(event))
            )
        return api_response(
            200, _exact_numbers(withhold_evaluated_query(_public_codes(answer), visibility_from_event(event)))
        )


async def _caller_grant(
    event: dict[str, Any], namespace: str, surface: str, deadline: Deadline
) -> metric_grant.MetricGrant:
    with read_deadline(deadline.remaining_s):
        if deadline.expired():
            # A pre-resolved grant needs no I/O. for_caller checks the clock before any new read.
            return metric_grant.for_caller(event, namespace, surface)
        async with asyncio.timeout(deadline.remaining_s()):
            return await asyncio.to_thread(metric_grant.for_caller, event, namespace, surface)


def _compile_wire(answer: dict[str, Any]) -> dict[str, Any]:
    """CompileMetrics' output: nothing ran, so no answer and no execution counters; a refusal never shows a query."""
    out = {k: answer[k] for k in _COMPILE_MEMBERS if k in answer}
    if out.get("status") != "ok":
        out.pop("query", None)
    if answer.get("warnings"):
        out["warnings"] = answer["warnings"]
    return out


def _names_a_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_names_a_nul(k) or _names_a_nul(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_names_a_nul(v) for v in value)
    return False


def _caller_budget_ms(timeout_ms: Any, budget_s: float = REST_BUDGET_S) -> Any:
    """Clamp ``timeoutMs`` between one second and the channel ceiling."""
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int | float | Decimal):
        return timeout_ms
    return min(max(timeout_ms, MIN_CALLER_BUDGET_MS), budget_s * 1000)


def _public_codes(answer: dict[str, Any]) -> dict[str, Any]:
    """The public error mapper, plus the profile version on a profile-limit refusal and a refusal's ``message``.

    A refusal always says why: the route's own reason when it gave one, else what the public code means.
    """
    if answer.get("status") != "refused":
        return answer
    code = public_code(str(answer.get("code", "")))
    limit = {"profileVersion": SERVED_PROFILE_VERSION} if code in PROFILE_LIMITS else {}
    own = answer.get("message") if code == answer.get("code") else None  # an internal code never carries detail
    return {**answer, "code": code, "message": own or refusal_meaning(code), **limit}


def run_sync[T](awaitable: Coroutine[Any, Any, T]) -> T:
    """Run ``awaitable`` on the container's one event loop."""
    with _LOOP_LOCK:
        return _LOOP.run_until_complete(awaitable)


def with_namespace_catalog(
    namespace: str,
    read: Callable[[Catalog], tuple[int, Any]],
    grant: metric_grant.MetricGrant | None = None,
) -> dict[str, Any]:
    """A read handler's response over the namespace's governed catalog, with EvaluateMetrics' 404 and 503.

    The catalog is the one ``grant`` lets its caller read (``readable_catalog``); None reads it unrestricted.
    """
    try:
        with _LOOP_LOCK:
            catalog = _LOOP.run_until_complete(_namespace_catalog(namespace, grant))
        status, body = read(catalog)
    except _UnknownNamespace:
        return api_response(404, {"message": f"namespace {namespace!r} was not found"})
    except _Unavailable:
        return api_response(503, {"message": "the metric catalog is unavailable; retry later"})
    return api_response(status, body)


def _exact_json_body(event: dict[str, Any]) -> tuple[Any, dict[str, Any] | None]:
    """The body with every JSON number with a fraction or exponent read as a Decimal, never a float."""
    try:
        body = json.loads(event.get("body") or "null", parse_float=Decimal)
    except (ValueError, TypeError, RecursionError, InvalidOperation):  # malformed or unrepresentable JSON
        return None, api_response(400, {"message": "Invalid JSON in request body"})
    if body is None:
        return None, api_response(400, {"message": "Request body is required"})
    return body, None


# Each route serves segmentGroups only once its compiler does; until then the shared validator refuses it.
SQL_SERVES_SEGMENT_GROUPS = True  # tier1's SQL compiler renders them
GRAPH_SERVES_SEGMENT_GROUPS = True  # the graph compiler serves them (C1)


def _shape_refusal(
    body: dict[str, Any], *, serves_groups: bool = False, handler_only: tuple[str, ...] = _HANDLER_ONLY
) -> dict[str, Any] | None:
    """Step 1 of the one request validator, whose order is canonical, on the call as sent.

    The handler's own members (the deadline and the revision pins) are not the validator's. Each route checks its
    own member bound later (the SQL source's max_rows, the graph policy's), so the shape step's is the ceiling.
    ``serves_groups`` is the target route's flag: groups refused exactly where that route does not serve them.
    """
    view = {k: v for k, v in body.items() if k not in handler_only}
    if isinstance(view.get("segments"), list):
        view["segments"] = [_without(s, "expectedRevision") if isinstance(s, dict) else s for s in view["segments"]]
    view = _in_groups(view, lambda s: _without(s, "expectedRevision"))
    refusal = request_validation.shape_refusal(
        view, max_segments=_max_segments(), max_members=MAX_ROWS, serves_groups=serves_groups
    )
    if refusal is not None:
        return _validator_refusal(refusal.code, refusal.detail)
    segments, metrics = _pins(body)
    revisions = [revision for _, revision in segments] + list(metrics.values())
    if not all(map(_valid_revision, revisions)):
        return _validator_refusal("invalid_shape", "a revision pin is not a whole number")
    return None


def _refused(code: str, message: str) -> dict[str, Any]:
    """A refusal before anything ran: its typed code and the plain reason, with no execution."""
    return {"status": "refused", "code": code, "message": message, "answerExecutions": 0}


def _validator_refusal(code: str, detail: str) -> dict[str, Any]:
    """A refusal by the shared request validator: the rule it names, then what the code means."""
    return _refused(code, refusal_message(code, detail))


def _valid_revision(revision: object) -> bool:
    """Accept an integer pin, including forms such as 1.0 read exactly as Decimal."""
    return type(revision) is int or (
        isinstance(revision, Decimal) and revision.is_finite() and revision == revision.to_integral_value()
    )


def _schema_view(body: Any) -> Any:
    """The body the schema check sees: never segmentLogic, polarity, filters or maxMembers.

    The shared parser, which follows the Smithy source (test_wire_enums_follow_smithy), alone judges the first
    three, so a generated model that lags the source cannot answer a valid call with an untyped 400; each route's
    members checks judge maxMembers (typed invalid_type or out_of_bounds).
    """
    if not isinstance(body, dict):
        return body
    view = {k: v for k, v in body.items() if k not in _ROUTE_JUDGED}
    if isinstance(body.get("segments"), list):
        view["segments"] = [_without(s, "polarity") if isinstance(s, dict) else s for s in body["segments"]]
    return view


_ROUTE_JUDGED = frozenset({"segmentLogic", "segmentGroups", "filters", "maxMembers"})  # filters: filter_options


def _in_groups(body: dict[str, Any], change: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    """``body`` with ``change`` applied to each segment of each group.

    Anything malformed is left as sent, for the shared validator to refuse.
    """
    groups = body.get("segmentGroups")
    if not isinstance(groups, list):
        return body
    changed = [
        {**g, "segments": [change(s) if isinstance(s, dict) else s for s in g["segments"]]}
        if isinstance(g, dict) and isinstance(g.get("segments"), list)
        else g
        for g in groups
    ]
    return {**body, "segmentGroups": changed}


def _without(item: dict[str, Any], key: str) -> dict[str, Any]:
    return {k: v for k, v in item.items() if k != key}


def _seam_segment(segment: Any) -> Any:
    """One segment for the seams: no handler members; the Smithy ``exclude`` as sent, ``include`` the default."""
    if not isinstance(segment, dict):
        return segment
    out = {k: v for k, v in segment.items() if k not in ("expectedRevision", "polarity")}
    return {**out, "polarity": "exclude"} if segment.get("polarity") == "exclude" else out


def _max_segments() -> int:
    """The configured segment limit; an unreadable setting keeps the default, and is logged."""
    value = os.environ.get("COA_MAX_SEGMENTS", str(DEFAULT_MAX_SEGMENTS))
    try:
        return max(1, int(value))
    except ValueError:
        logger.warning("max_segments_unreadable", value=value, default=DEFAULT_MAX_SEGMENTS)
        return DEFAULT_MAX_SEGMENTS


def _seam_request(body: dict[str, Any]) -> dict[str, Any]:
    """The seam's spelling: Smithy's wire values become the seams' names (``Op`` names, ``OR`` as sent).

    AND is every seam's default segment logic, so it is not sent.
    """
    logic = body.get("segmentLogic")
    body = {k: v for k, v in body.items() if k not in ("timeoutMs", "expectedMetricRevisions", "segmentLogic")}
    if logic == "OR":
        body["segmentLogic"] = "OR"
    if isinstance(body.get("segments"), list):
        body["segments"] = [_seam_segment(s) for s in body["segments"]]
    body = _in_groups(body, _seam_segment)
    filters = body.get("filters")
    return {**body, "filters": filter_rules.seam_filters(filters)} if isinstance(filters, list) else body


def _exact_numbers(answer: dict[str, Any]) -> dict[str, Any]:
    """Integers a JavaScript client cannot hold exactly (beyond 2**53 - 1) travel as strings."""
    out = dict(answer)
    if "value" in out:
        out["value"] = _safe_number(out["value"])
    if isinstance(out.get("groups"), list):
        out["groups"] = [_safe_group(g) for g in out["groups"]]
    return out


def _safe_group(group: Any) -> Any:
    """A group's key and value, each JavaScript-safe; other members unchanged."""
    if not isinstance(group, dict):
        return group
    return {k: _safe_number(v) if k in ("key", "value") else v for k, v in group.items()}


def _safe_number(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _safe_number(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_number(v) for v in value]
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) > MAX_SAFE_INTEGER:
        return str(value)
    return value


class _Unavailable(Exception):
    """The governed store or the sources registry could not be read (ServiceUnavailableError)."""


class _GraphSource(ModelError):
    """A source in a language only the demo graph seam serves (``unsupported_kind`` outside it)."""


class _UnknownNamespace(Exception):
    """The namespace does not exist (NotFoundError)."""


def _demo_files(namespace: str) -> tuple[graph_source.GraphFiles | None, bool]:
    """DEMO-ONLY: the graph seam's files for a demo namespace, and whether the seam is broken."""
    try:
        return graph_source.demo_files(namespace), False
    except graph_source.GraphRouteUnavailable as exc:
        logger.warning("evaluate_metrics_demo_manifest_unavailable", namespace=namespace, error=type(exc).__name__)
        return None, True


def _graph_entity_declared(catalog: Catalog, namespace: str, entity_name: object) -> bool:
    """Whether ``entity_name`` is an entity on one of the namespace's graph datasets."""
    try:
        classes = {d.source.graph_class for d in catalog.datasets(namespace) if d.source.graph_class is not None}
        entities = catalog.entities(namespace)
    except Exception as exc:
        logger.warning("evaluate_metrics_store_unavailable", namespace=namespace, error=type(exc).__name__)
        raise _Unavailable from exc
    return any(
        e.name == entity_name and isinstance(e.identity, RdfIriIdentity) and e.identity.class_iri in classes
        for e in entities
    )


def _graph_segment_refusal(catalog: Catalog, namespace: str, request: dict[str, Any]) -> str | None:
    """The member-space check on the graph route until the graph route checks one member identity itself.

    Every named segment the governed store resolves (by id, or by unique name) must be scoped on the call's
    entity, or the call is ``incompatible_member``; a reference the store does not resolve uniquely is
    ``unknown_metric`` in every shape, as on the SQL route.
    """
    try:
        entity = next(e for e in catalog.entities(namespace) if e.name == request.get("entity"))
        segments, datasets = catalog.segments(namespace), catalog.datasets(namespace)
    except Exception as exc:
        logger.warning("evaluate_metrics_store_unavailable", namespace=namespace, error=type(exc).__name__)
        raise _Unavailable from exc
    refs = [s.get("segment") for s in _requested_segments(request)]
    resolved = [[s for s in segments if s.segment_id == ref] or [s for s in segments if s.name == ref] for ref in refs]
    if any(len(named) == 1 and not _scoped_on(named[0].scope, entity, datasets) for named in resolved):
        return RefusalReason.INCOMPATIBLE_MEMBER.value
    if any(len(named) != 1 for named in resolved):
        return RefusalReason.UNKNOWN_METRIC.value
    return None


def _report_unlisted(catalog: Catalog, namespace: str, request: dict[str, Any]) -> None:
    """On graph, an entity value outside the segment's allowedValues is logged, still answered.

    Strict ``not_in_enum`` (as on the SQL route) waits until every served client body passes the lists.
    """
    segments = catalog.segments(namespace)
    for sent in _requested_segments(request):
        ref, params = sent.get("segment"), _params(sent)
        named = [s for s in segments if s.segment_id == ref] or [s for s in segments if s.name == ref]
        declared = named[0].parameters if len(named) == 1 else ()
        for p in (p for p in declared if p.type == "entity" and p.allowed_values and p.name in params):
            if str(params[p.name]) not in p.allowed_values:
                fields = {"segment": ref, "parameter": p.name, "value": str(params[p.name])}
                logger.warning("evaluate_metrics_unlisted_value", namespace=namespace, **fields)


def _params(segment: dict[str, Any]) -> dict[str, Any]:
    params = segment.get("params")
    return params if isinstance(params, dict) else {}


def _scoped_on(scope: Any, entity: Any, datasets: list[Any]) -> bool:
    if scope.entity_id is not None:
        return bool(scope.entity_id == entity.entity_id)
    classes = {d.source.graph_class for d in datasets if d.name == scope.dataset}
    return isinstance(entity.identity, RdfIriIdentity) and entity.identity.class_iri in classes


def _before_filters(
    catalog: Catalog,
    namespace: str,
    request: dict[str, Any],
    files: graph_source.GraphFiles | None,
    projected: Any,
    wire_filters: Any,
    max_members: int = DEFAULT_MAX_ROWS,
) -> dict[str, Any] | None:
    """The request-level refusal, on the route that answers it.

    The SQL route runs the one shared request validator on the call against tier1's projection of the namespace:
    shape, metric and entity, segments, groupBy, then the filters as sent. The graph route runs the validator's
    shape step, then binds the entity (undeclared is incompatible_member, as on SQL) and the segments here, until
    graph's catalog is passed in.
    """
    if files is not None:
        shape = request_validation.shape_refusal(  # step 1 shared
            request, max_segments=_max_segments(), serves_groups=GRAPH_SERVES_SEGMENT_GROUPS
        )
        if shape is not None:
            return _validator_refusal(shape.code, shape.detail)
        if not _graph_entity_declared(catalog, namespace, request.get("entity")):
            return _refused("incompatible_member", _GRAPH_REASONS["incompatible_member"])
        code = _graph_segment_refusal(catalog, namespace, request)
        return None if code is None else _refused(code, _GRAPH_REASONS.get(code, refusal_meaning(code)))
    if projected is None:
        return None
    call = request if wire_filters is None else {**request, "filters": wire_filters}
    refusal = request_validation.validate_request(
        call, projected, max_members=max_members, serves_groups=SQL_SERVES_SEGMENT_GROUPS
    )
    return None if refusal is None else _validator_refusal(refusal.code, refusal.detail)


_GRAPH_REASONS = {
    "incompatible_member": "the call names an entity or a segment that is not declared on this graph source's member "
    "space; name an entity declared on the graph dataset, and segments scoped on that entity",
    "unknown_metric": "a named segment is not stored in this namespace, or its name is shared by more than one "
    "segment; name it by its id",
}
"""Why the graph route's own binding step refuses a call (it checks the entity and segments itself)."""


def _projected(catalog: Catalog, namespace: str) -> Any:
    return readable_catalog.projected(
        catalog, lambda c: measure_catalog(c, namespace, max_groups=MAX_GROUPS, max_segments=_max_segments())
    )


def _demo_answer(
    catalog: Catalog, namespace: str, files: graph_source.GraphFiles, request: dict[str, Any], deadline: Deadline
) -> dict[str, Any]:
    """DEMO-ONLY: the graph seam's answer, once ``_before_filters`` has bound its entity and segments."""
    if deadline.expired():
        return dict(DEADLINE_EXHAUSTED)
    try:
        filtered, extra = graph_source.metric_filters(catalog, namespace, request)
        with graph_source.stored_files(catalog, namespace, files, request, extra) as stored:
            graph_source.refuse_another_member_space(catalog, namespace, request, stored[2])
            named = graph_source.with_metric_names(catalog, namespace, filtered)
            return graph_source.evaluate_graph(stored, named, budget_seconds=deadline.remaining_s() - DECODE_MARGIN_S)
    except ModelError as error:  # a named metric the graph measure cannot carry (e.g. AVG without a scale)
        return _refused(error.code, error.message)
    except graph_source.GraphRouteUnavailable as exc:
        logger.warning("evaluate_metrics_demo_graph_failed", namespace=namespace, error=type(exc).__name__)
        raise _Unavailable from exc


def _demo_statement(
    catalog: Catalog, namespace: str, files: graph_source.GraphFiles, request: dict[str, Any]
) -> dict[str, Any]:
    """CompileMetrics on the graph route: the SPARQL ``_demo_answer`` would send, never sent."""
    try:
        filtered, extra = graph_source.metric_filters(catalog, namespace, request)
        with graph_source.stored_files(catalog, namespace, files, request, extra) as stored:
            graph_source.refuse_another_member_space(catalog, namespace, request, stored[2])
            named = graph_source.with_metric_names(catalog, namespace, filtered)
            compiled = graph_source.compile_graph(stored, named)
    except ModelError as error:
        return {"status": "refused", "code": error.code, "message": error.message}
    except graph_source.GraphRouteUnavailable as exc:
        logger.warning("compile_metrics_graph_failed", namespace=namespace, error=type(exc).__name__)
        raise _Unavailable from exc
    return {**compiled, "language": "SPARQL"} if compiled.get("status") == "ok" else compiled


def _group_segments(body: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield segment entries from well-formed containers; shape validation handles malformed entries."""
    groups = body.get("segmentGroups")
    if not isinstance(groups, list):
        return
    for group in groups:
        if isinstance(group, dict) and isinstance(group.get("segments"), list):
            yield from (segment for segment in group["segments"] if isinstance(segment, dict))


def _requested_segments(body: dict[str, Any]) -> Iterator[dict[str, Any]]:
    segments = body.get("segments")
    if isinstance(segments, list):
        yield from (segment for segment in segments if isinstance(segment, dict))
    yield from _group_segments(body)


def _pins(body: dict[str, Any]) -> Pins:
    """The revisions the call expects: per segment at either level, and per metric name."""
    pinned = [
        (s.get("segment"), s["expectedRevision"])
        for s in _requested_segments(body)
        if s.get("expectedRevision") is not None
    ]
    metrics = body.get("expectedMetricRevisions")
    return pinned, dict(metrics) if isinstance(metrics, dict) else {}


def _revisions_differ(catalog: Catalog, namespace: str, pins: Pins) -> bool:
    """Whether a named object is not at its expected revision, in this request's one catalog read."""
    segment_pins, metric_pins = pins
    try:
        segments = catalog.segments(namespace)
        metrics = {m.name: m.revision for m in catalog.metrics(namespace)}
    except Exception as exc:
        logger.warning("evaluate_metrics_store_unavailable", namespace=namespace, error=type(exc).__name__)
        raise _Unavailable from exc
    for ref, revision in segment_pins:
        named = [s for s in segments if s.segment_id == ref] or [s for s in segments if s.name == ref]
        if len(named) == 1 and named[0].revision != revision:
            return True  # an unknown or ambiguous segment is the binder's refusal, not a mismatch
    return any(name in metrics and metrics[name] != revision for name, revision in metric_pins.items())


async def _evaluate(
    namespace: str,
    request: dict[str, Any],
    deadline: Deadline,
    pins: Pins,
    shape_for: Callable[[bool], dict[str, Any] | None],
    wire_filters: Any = None,
    grant: metric_grant.MetricGrant | None = None,
    *,
    compile_only: bool = False,
) -> dict[str, Any]:
    if deadline.expired():
        return dict(DEADLINE_EXHAUSTED)
    files, graph_down = _demo_files(namespace)
    profile = None if grant is None else grant.data_profile
    # The catalog materializes one pinned snapshot. A cancelled async lookup cannot start an answer query.
    try:
        with graph_timing.phase("catalog_load"), read_deadline(deadline.remaining_s):
            async with asyncio.timeout(deadline.remaining_s()):
                catalog = await _namespace_catalog(namespace, grant)
    except TimeoutError:
        return dict(DEADLINE_EXHAUSTED)
    if files is not None or (graph_source.in_lambda() and _registered_graph_source(catalog, namespace, request)):
        graph_timing.mark_graph()  # a graph call logs its timing however early it is refused
    if deadline.expired():
        return dict(DEADLINE_EXHAUSTED)
    shape = shape_for(_route_serves_groups(catalog, namespace, request, files))
    if shape is not None:
        return shape  # the namespace resolves first
    if files is None and _registered_source_restricted(catalog, namespace, request, profile):
        return dict(GRAPH_GRANT_REFUSED)  # before the source is read: its name and state stay unknown to the caller
    with tempfile.TemporaryDirectory(prefix="coa-graph-registered-") as folder:
        if files is None:
            try:
                with graph_timing.phase("source"):
                    async with asyncio.timeout(deadline.remaining_s()):
                        files = await _registered_graph_files(
                            catalog, namespace, request, Path(folder), deadline, compile_only=compile_only
                        )
            except TimeoutError:
                return dict(DEADLINE_EXHAUSTED)
            except graph_source.GraphSourceUnusable as unusable:  # refused by its reason, before compiling
                return {"status": "refused", "code": GRAPH_SOURCE_UNUSABLE, "message": str(unusable),
                        "answerExecutions": 0}  # fmt: skip
        if deadline.expired():
            return dict(DEADLINE_EXHAUSTED)
        answer = await _answer(
            namespace,
            request,
            deadline,
            pins,
            wire_filters,
            catalog,
            files,
            graph_down,
            profile,
            compile_only=compile_only,
        )
    return await _optional_shadow_warnings(answer, catalog, namespace, request, deadline, grant)


async def _optional_shadow_warnings(answer, catalog, namespace, request, deadline, grant):
    if answer.get("status") != "ok" or not request.get("metrics") or deadline.expired():
        return answer
    try:
        with read_deadline(deadline.remaining_s):
            async with asyncio.timeout(deadline.remaining_s()):
                return await asyncio.to_thread(
                    _with_shadow_warnings, answer, catalog, namespace, request, deadline, grant
                )
    except TimeoutError:
        return answer


SHADOWED_METRIC = "the metric store also holds a metric named {name!r}; GetMetric shows that copy"


def _with_shadow_warnings(
    answer: dict[str, Any],
    catalog: Catalog,
    namespace: str,
    request: dict[str, Any],
    deadline: Deadline | None = None,
    grant: metric_grant.MetricGrant | None = None,
) -> dict[str, Any]:
    """The answer, with a ``shadowed_metric`` warning for each named metric a metric-store metric of its name shadows.

    Such a pair is one an earlier build could store. EvaluateMetrics reads governed metrics only, so it answers the
    governed one, unchanged; GetMetric shows the metric store's copy. The check is best effort: one existence query
    per named metric, and none once the call's deadline is spent.
    """
    if answer.get("status") != "ok" or (deadline is not None and deadline.expired()):
        return answer
    names = [n for n in request.get("metrics") or [] if isinstance(n, str)]
    # A governed ID grant does not grant access to the metric-store copy of the same name.
    warnings = shadow_warnings(catalog, namespace, names if grant is None else [n for n in names if grant.permits(n)])
    return {**answer, "warnings": warnings} if warnings else answer


def shadow_warnings(catalog: Catalog, namespace: str, names: list[str]) -> list[dict[str, str]]:
    """Advisory notes for readable governed metrics whose names the metric store also holds; best effort."""
    governed = {m.name: m for m in catalog.metrics(namespace)}
    warnings = []
    for name in names:
        metric = governed.get(name)
        if metric is None or isinstance(metric.measure, SqlStatementMeasure):
            continue  # a SQL-statement metric's metric-store subject is its own projection
        try:
            check_read_deadline()
            held = MetricNeptuneClient().has_metric(namespace, name)
        except TimeoutError:
            break
        except Exception as exc:  # the answer stands without the note
            logger.warning("evaluate_shadow_check_failed", namespace=namespace, error=type(exc).__name__)
            continue
        if held:
            warnings.append(_shadow_warning(name))
    return warnings


def _shadow_warning(name: str) -> dict[str, str]:
    """The same advisory note on an evaluated answer and its readable catalog."""
    return {"code": "shadowed_metric", "metric": name, "message": SHADOWED_METRIC.format(name=name)}


def catalog_shadow_warnings(
    catalog: Catalog, namespace: str, grant: metric_grant.MetricGrant | None
) -> list[dict[str, str]]:
    """Discover copies in one read scoped to names the metric-store grant permits.

    A governed id can permit a catalog metric while its metric-store name remains denied.
    A SQL-statement metric's older subject is its own projection, rather than a second copy.
    """
    names = sorted(
        {
            metric.name
            for metric in catalog.metrics(namespace)
            if not isinstance(metric.measure, SqlStatementMeasure) and (grant is None or grant.permits(metric.name))
        }
    )
    if not names:
        return []
    try:
        held = {metric.name for metric in MetricNeptuneClient().get_metrics_bulk(namespace, names=names)}
    except Exception as exc:
        logger.warning("evaluate_shadow_check_failed", namespace=namespace, error=type(exc).__name__)
        return []
    return [_shadow_warning(name) for name in names if name in held]


def _route_serves_groups(catalog: Any, namespace: str, request: dict[str, Any], files: Any) -> bool:
    """The target route's 'serves groups' flag, read through the router's own route.

    That is the graph route for the demo files or a registered graph source, else the SQL route. With both flags
    off (or both on) the route does not matter, so no catalog is read for it.
    """
    if GRAPH_SERVES_SEGMENT_GROUPS == SQL_SERVES_SEGMENT_GROUPS:
        return GRAPH_SERVES_SEGMENT_GROUPS
    graph = files is not None or _registered_graph_source(catalog, namespace, request) is not None
    return GRAPH_SERVES_SEGMENT_GROUPS if graph else SQL_SERVES_SEGMENT_GROUPS


def _registered_graph_source(catalog: Any, namespace: str, request: dict[str, Any]) -> tuple[str, str] | None:
    """The router's registered graph route: in the Lambda, the call's RDF IRI entity and the source of its class.

    None outside a Lambda, for a SQL or ambiguous entity, and when no graph dataset carries the entity's class.
    """
    name = graph_source.entity_name(catalog, namespace, request.get("entity"))
    entity = next((e for e in catalog.entities(namespace) if e.name == name), None)
    if entity is None or not isinstance(entity.identity, RdfIriIdentity) or not graph_source.in_lambda():
        return None
    source_id = _entity_source_id(catalog, namespace, entity.identity)
    return (entity.name, source_id) if source_id else None


def _registered_source_restricted(
    catalog: Catalog, namespace: str, request: dict[str, Any], profile: dict[str, Any] | None
) -> bool:
    """Whether the call takes the registered graph route to a source the caller's grant keeps it from reading."""
    if not profile or not graph_source.in_lambda():
        return False  # no restriction to check, or not the registered route (outside a Lambda)
    target = _registered_graph_source(catalog, namespace, request)
    return target is not None and graph_source_restricted(target[1], profile)


async def _registered_graph_files(
    catalog: Catalog,
    namespace: str,
    request: dict[str, Any],
    folder: Path,
    deadline: Deadline,
    *,
    compile_only: bool = False,
) -> graph_source.GraphFiles | None:
    """In the Lambda, the deployed route's files from the entity's registered graph source once it is usable.

    Every graph entity goes through its registered source there (the demo seam no longer decides);
    an unusable one raises ``graph_source.GraphSourceUnusable``. An evaluation needs the source usable on its own
    cluster (``usable_config``, its cluster claim and endpoint); a compile only needs a query it can confine
    (``compilable_config``), since nothing is sent. Outside a Lambda only the local demo answers a graph
    source, so this is None as before.
    """
    target = _registered_graph_source(catalog, namespace, request)
    if target is None:
        return None  # not the registered graph route; with no graph dataset for the class, refused as before
    name, source_id = target
    try:
        item = await _sources_registry().lookup_source(namespace, source_id)
    except Exception as exc:
        logger.warning("evaluate_metrics_registry_unavailable", namespace=namespace, error=type(exc).__name__)
        raise _Unavailable from exc
    if compile_only:
        config = graph_source.compilable_config(item, source_id, namespace, request)
    else:
        config = graph_source.usable_config(item, source_id, namespace, request)
        graph_source.require_claim(item, source_id, await _cluster_claim(item, namespace))
        await asyncio.to_thread(graph_source.require_endpoint, config, item)
    remaining = deadline.remaining_s()
    if remaining <= 0:
        return None
    try:
        return graph_source.registered_files(item, config, catalog, namespace, name, folder, timeout_s=remaining)
    except graph_source.GraphRouteUnavailable as exc:  # e.g. an unreadable COA_GRAPH_ROW_CAP: unavailable, not a 500
        logger.warning("evaluate_metrics_demo_graph_failed", namespace=namespace, error=type(exc).__name__)
        raise _Unavailable from exc


async def _cluster_claim(item: dict[str, Any], namespace: str) -> dict[str, Any] | None:
    """The claim row of the source's cluster; None when the source notes no claim; unreadable is unavailable."""
    claim_pk = graph_source.cluster_claim_pk(item)
    if claim_pk is None:
        return None
    try:
        return await _sources_registry().get_graph_cluster_claim(claim_pk)
    except Exception as exc:
        logger.warning("evaluate_metrics_claim_unavailable", namespace=namespace, error=type(exc).__name__)
        raise _Unavailable from exc


async def _answer(
    namespace: str,
    request: dict[str, Any],
    deadline: Deadline,
    pins: Pins,
    wire_filters: Any,
    catalog: Catalog,
    files: graph_source.GraphFiles | None,
    graph_down: bool,
    profile: dict[str, Any] | None = None,
    *,
    compile_only: bool = False,
) -> dict[str, Any]:
    """The call's answer (or statement), a refusal of it saying why in a ``message``."""
    answer = await _answer_call(
        namespace, request, deadline, pins, wire_filters, catalog, files, graph_down, profile, compile_only=compile_only
    )
    return _universe_hint(answer, catalog, namespace, request)


def _universe_hint(answer: dict[str, Any], catalog: Catalog, namespace: str, request: dict[str, Any]) -> dict[str, Any]:
    """A call that names no segment is refused for what the entity lacks, in words that say what to add.

    A read of a member count or of members, or a call naming only metrics, takes its members from a segment. When the
    entity declares no universe segment (one with no parameter, over every member) there is none to start from, and
    the refusal says so; the engine's own wording stays when the entity has one.
    """
    if answer.get("status") != "refused" or answer.get("code") != "unsupported_composition":
        return answer
    if request.get("segments") or request.get("segmentGroups") or request.get("filters"):
        return answer
    entity = next((e for e in catalog.entities(namespace) if e.name == request.get("entity")), None)
    if entity is None or _universe_segment(catalog, namespace, entity) is not None:
        return answer
    message = (
        f"entity {entity.name!r} declares no universe segment, which a call that names only metrics needs; add a "
        "parameterless segment over every member, or name a segment in the call"
    )
    return {**answer, "message": message}


def _universe_segment(catalog: Catalog, namespace: str, entity: Any) -> Any:
    """The entity's universe segment: a parameterless one scoped to it or to its member dataset."""
    members = {entity.identity.dataset} if isinstance(entity.identity, SqlKeyIdentity) else set()
    if isinstance(entity.identity, RdfIriIdentity):
        members = {d.name for d in catalog.datasets(namespace) if d.source.graph_class == entity.identity.class_iri}
    return next(
        (
            s
            for s in catalog.segments(namespace)
            if not s.parameters and (s.scope.entity_id == entity.entity_id or s.scope.dataset in members)
        ),
        None,
    )


async def _answer_call(
    namespace: str,
    request: dict[str, Any],
    deadline: Deadline,
    pins: Pins,
    wire_filters: Any,
    catalog: Catalog,
    files: graph_source.GraphFiles | None,
    graph_down: bool,
    profile: dict[str, Any] | None = None,
    *,
    compile_only: bool = False,
) -> dict[str, Any]:
    """The call's answer (or statement) on its route."""
    source: Source | None = None
    if files is not None:
        graph_timing.mark_graph()  # the call took the graph route: its timing is logged
    if files is None:
        resolved = await _resolved_source(catalog, namespace, request, graph_down, deadline)
        if isinstance(resolved, dict):
            return resolved
        source = resolved  # the tier1 projection needs the registered source
    projected = None if files is not None else _projected(catalog, namespace)
    rows = DEFAULT_MAX_ROWS if source is None else source.max_rows
    unreadable = _before_filters(
        catalog, namespace, request, files, projected, wire_filters, rows
    ) or filter_rules.filter_refusal(
        catalog, namespace, wire_filters, request
    )  # shape, metric and entity, segments, then the filters (with the governed fields)
    if unreadable is not None:
        return unreadable
    if _revisions_differ(catalog, namespace, pins):
        return dict(REVISION_MISMATCH)
    filter_refusal = filter_rules.filter_only_refusal(catalog, namespace, request) or filter_rules.multi_value_refusal(
        request
    )
    if filter_refusal is not None:
        return filter_refusal
    if files is None:
        if compile_only:
            return _sql_statement(catalog, namespace, request, source, projected, profile)
        answer = await _sql_answer(catalog, namespace, request, source, deadline, projected, profile)
        return tabular.with_rows(catalog, namespace, request, answer)
    if graph_source_restricted(_graph_source_id(catalog, namespace, request), profile):
        return dict(GRAPH_GRANT_REFUSED)
    if compile_only:
        return _demo_statement(catalog, namespace, files, request)
    _report_unlisted(catalog, namespace, request)
    answer = _demo_answer(catalog, namespace, files, request, deadline)
    return tabular.with_rows(catalog, namespace, request, answer)


def _graph_source_id(catalog: Catalog, namespace: str, request: dict[str, Any]) -> str:
    """The id of the graph source that answers the call's entity; empty when none does."""
    entity = next((e for e in catalog.entities(namespace) if e.name == request.get("entity")), None)
    return "" if entity is None else _entity_source_id(catalog, namespace, entity.identity)


async def _resolved_source(
    catalog: Catalog, namespace: str, request: dict[str, Any], graph_down: bool, deadline: Deadline | None = None
) -> Source | None | dict[str, Any]:
    """The SQL source that answers the call, or its refusal; a broken graph seam is 503."""
    try:
        async with asyncio.timeout(deadline.remaining_s() if deadline else None):
            return await _answering_source(catalog, namespace, request.get("entity"))
    except TimeoutError:
        return dict(DEADLINE_EXHAUSTED)
    except _GraphSource as error:
        if graph_down:
            raise _Unavailable from error  # the seam is on but broken: graph sources only
        return _refused(error.code, error.message)
    except ModelError as error:
        return _refused(error.code, error.message)


async def _sql_answer(
    catalog: Catalog,
    namespace: str,
    request: dict[str, Any],
    source: Source | None,
    deadline: Deadline,
    projected: Any = None,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The tier1 seam's answer on the one source, within what is left of the deadline.

    Every statement runs only after the SQL firewall admits it, and for the caller's table and column grant
    (``profile``, from ``metric_grant.data_profile``) when one restricts them.
    """
    if deadline.expired():
        return dict(DEADLINE_EXHAUSTED)
    source_id, dialect = ("", "trino") if source is None else (source.data_source_id, source.dialect)
    submitted: list[str] = []

    # A grouped read's statement asks for the total row and one group past MAX_GROUPS, so the overflow is seen.
    async def execute(sql: str, max_rows: int = MAX_GROUPS + 2) -> list[dict[str, Any]]:
        submitted.append(sql)
        result = await _query_executor().execute(
            sql,
            namespace=namespace,
            data_source_id=source_id,
            max_rows=max_rows,
            timeout_seconds=max(1, math.ceil(deadline.remaining_s())),
        )
        if result.truncated:
            raise ResultTruncatedError(f"more than {max_rows} rows")
        return _typed_cells(result)

    guard = _sql_guard(dialect, profile, namespace)

    projected = projected or _projected(catalog, namespace)
    if deadline.remaining_s() - DECODE_MARGIN_S <= 0:
        return dict(DEADLINE_EXHAUSTED)  # no budget to submit with: nothing runs
    # Load and publish the caller's column-denylist scan columns for the firewall's
    # stored-name rule and the executors' live-column re-check, the same way the serve
    # query handlers do. This Lambda has no serve request scope of its own, so without
    # it the stored-name rule would fall back to a per-call load and the executors'
    # live-column check (keyed on the published restricted tables) would not run.
    # The load is given a slice of the budget and the remaining budget is taken
    # AFTER it, so a cold DataZone load cannot be spent twice (the members branch
    # recomputes it per call, which is the same property).
    load_budget = min(COLUMNS_LOAD_BUDGET_S, max(0.0, deadline.remaining_s() - DECODE_MARGIN_S))
    async with request_columns_scope(namespace, profile, load_budget):
        remaining = deadline.remaining_s() - DECODE_MARGIN_S
        if remaining <= 0:
            return dict(DEADLINE_EXHAUSTED)
        if sql_members.is_members_read(request):
            answer = await sql_members.members_answer(
                catalog, namespace, request, projected, execute, guard, lambda: deadline.remaining_s() - DECODE_MARGIN_S
            )
        else:
            answer = answer_to_wire(
                await evaluate_metrics(request, projected, execute, guard=guard, deadline_s=remaining)
            )
    return _with_query(answer, submitted)


def _sql_guard(dialect: str, profile: dict[str, Any] | None, namespace: str) -> Callable[[str], str | None]:
    """The SQL firewall for ``dialect``'s parser, with the caller's table and column grant: the deny reason, or None."""

    def guard(sql: str) -> str | None:
        firewall, read_dialect = _firewall(), _SQLGLOT_DIALECTS.get(dialect, "trino")
        try:
            firewall.validate(sql, dialect=read_dialect)
            verdict = None if profile is None else firewall.evaluate(sql, profile, namespace, dialect=read_dialect)
        except UnsafeSQLError as err:
            return str(err)
        return verdict.reason if verdict is not None and verdict.denied else None

    return guard


def _sql_statement(
    catalog: Catalog,
    namespace: str,
    request: dict[str, Any],
    source: Source | None,
    projected: Any = None,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """CompileMetrics on the SQL route: the guarded statement ``_sql_answer`` would submit, never executed.

    A refusal is returned as evaluate answers it; ``_compile_wire`` drops what only an execution reports.
    """
    guard = _sql_guard("trino" if source is None else source.dialect, profile, namespace)

    projected = projected or _projected(catalog, namespace)
    if sql_members.is_members_read(request):
        statement = sql_members.members_statement(catalog, namespace, request, projected, guard)
        if isinstance(statement, dict):
            return statement
        sql = statement
    else:
        compiled = compile_metrics(request, projected, guard=guard)
        if compiled.refusal is not None:  # evaluate's own wire refusal (e.g. its message)
            return answer_to_wire(EvaluateResult(None, compiled.refusal, 0))
        if compiled.sql is None:  # the compiler answers a refusal or a statement; never neither
            raise RuntimeError("compile_metrics returned neither a statement nor a refusal")
        sql = compiled.sql
    out = {"status": "ok", "language": "SQL", "query": sql}
    if source is not None:
        out |= {"dialect": source.dialect, "dataSourceId": source.data_source_id}
    return out


def _with_query(answer: dict[str, Any], submitted: list[str]) -> dict[str, Any]:
    """An answer reports the one statement that answered it, as the graph route does; a refusal never."""
    if answer.get("status") != "ok" or len(submitted) != 1:
        return answer
    return {**answer, "query": submitted[0]}


class _UntypedCells(Exception):
    """An executor reported column types, but not a known one for every column (fails closed)."""


def _typed_cells(result: QueryResult) -> list[dict[str, Any]]:
    """Cells typed by the engine's column types when the executor reports them (Athena: all strings).

    Natively typed results (direct JDBC) report none and pass unchanged; a column without a known type fails
    closed, so a string is never guessed into a number.
    """
    types = result.column_types
    if not types:
        return result.rows
    columns = set(result.columns).union(*(row.keys() for row in result.rows))
    unknown = sorted(c for c in columns if types.get(c, "").split("(", 1)[0].strip() not in _ENGINE_TYPES)
    if unknown:
        raise _UntypedCells(f"columns {unknown} have no known engine type")
    typed: list[dict[str, Any]] = typed_rows(result.rows, types)
    return typed


async def _namespace_catalog(namespace: str, grant: metric_grant.MetricGrant | None = None) -> Catalog:
    """The namespace's governed catalog; an unknown namespace is NotFound, an unreadable store Unavailable.

    It is the catalog ``grant`` lets its caller read (``readable_catalog``); None reads it unrestricted.
    """
    try:
        exists = await _sources_registry().namespace_exists(namespace)
        catalog = await asyncio.to_thread(_read_catalog, namespace, grant)
    except TimeoutError:
        raise
    except Exception as exc:
        logger.warning("evaluate_metrics_store_unavailable", namespace=namespace, error=type(exc).__name__)
        raise _Unavailable from exc
    if exists is False:
        raise _UnknownNamespace(namespace)
    return catalog


def _read_catalog(namespace: str, grant: metric_grant.MetricGrant | None) -> Catalog:
    store = NeptuneEnvelopeStore([namespace])
    check_read_deadline()
    return readable_catalog.readable(
        store, namespace, grant, require_time_declarations=True, require_segment_semantics=True
    )


async def _answering_source(catalog: Catalog, namespace: str, entity_name: object) -> Source | None:
    """The source main registered for the entity's dataset; None when there is no entity of that name.

    A graph source is served only by the demo graph seam, so outside it it is ``unsupported_kind``.
    """
    entity = next((e for e in catalog.entities(namespace) if e.name == entity_name), None)
    if entity is None:
        return None  # the binder refuses an entity the projection does not serve
    source_id = _entity_source_id(catalog, namespace, entity.identity)
    try:
        item = await _sources_registry().lookup_source(namespace, source_id)
    except Exception as exc:  # the registry could not be read: transient, so the caller may retry
        logger.warning("evaluate_metrics_registry_unavailable", namespace=namespace, error=type(exc).__name__)
        raise _Unavailable from exc
    if not item:
        raise ModelError(INVALID_DATASET, f"data source {source_id!r} is not registered in {namespace!r}")
    source = source_from_record(item)
    if source.language != "sql":
        raise _GraphSource(
            UNSUPPORTED_KIND, f"{source.language} source {source_id!r} is served only by the demo graph seam"
        )
    catalog.register_source(namespace, source)
    return source


def _entity_source_id(catalog: Catalog, namespace: str, identity: Any) -> str:
    if isinstance(identity, RdfIriIdentity):
        graphs = [d for d in catalog.datasets(namespace) if d.source.graph_class == identity.class_iri]
        return graphs[0].source.data_source_id if graphs else ""
    return str(catalog.get_dataset(namespace, identity.dataset).source.data_source_id)
