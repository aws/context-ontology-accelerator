# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compile and evaluate governed metrics on a graph source, or the explicitly enabled local demo."""

from __future__ import annotations

import importlib
import json
import os
from typing import Any

import structlog
from coa_common.governed_model.refusals import (
    UNSUPPORTED_KIND,
)

from coa_metrics.api import graph_timing
from coa_metrics.api.graph_catalog import (
    entity_name as entity_name,
)
from coa_metrics.api.graph_catalog import (
    graph_metric_entities as graph_metric_entities,
)
from coa_metrics.api.graph_catalog import (
    graph_request as graph_request,
)
from coa_metrics.api.graph_catalog import (
    metric_filters as metric_filters,
)
from coa_metrics.api.graph_catalog import (
    named_metrics as named_metrics,
)
from coa_metrics.api.graph_catalog import (
    named_segments as named_segments,
)
from coa_metrics.api.graph_catalog import (
    prototype_measures as prototype_measures,
)
from coa_metrics.api.graph_catalog import (
    refuse_another_member_space as refuse_another_member_space,
)
from coa_metrics.api.graph_catalog import (
    registered_files as registered_files,
)
from coa_metrics.api.graph_catalog import (
    registered_max_rows as registered_max_rows,
)
from coa_metrics.api.graph_catalog import (
    stored_catalog_text as stored_catalog_text,
)
from coa_metrics.api.graph_catalog import (
    stored_files as stored_files,
)
from coa_metrics.api.graph_catalog import (
    to_wire as to_wire,
)
from coa_metrics.api.graph_catalog import (
    with_metric_names as with_metric_names,
)
from coa_metrics.api.graph_contract import (
    _BINDINGS as _BINDINGS,
)
from coa_metrics.api.graph_contract import (
    _EXECUTED_STAGES as _EXECUTED_STAGES,
)
from coa_metrics.api.graph_contract import (
    _GRAPH_DATATYPES as _GRAPH_DATATYPES,
)
from coa_metrics.api.graph_contract import (
    _XSD as _XSD,
)
from coa_metrics.api.graph_contract import (
    CATALOG_FILES as CATALOG_FILES,
)
from coa_metrics.api.graph_contract import (
    CATALOG_GRAPH_BASE as CATALOG_GRAPH_BASE,
)
from coa_metrics.api.graph_contract import (
    DEFAULT_MAX_MEMBERS as DEFAULT_MAX_MEMBERS,
)
from coa_metrics.api.graph_contract import (
    DEMO_ENV as DEMO_ENV,
)
from coa_metrics.api.graph_contract import (
    DEMO_FLAG as DEMO_FLAG,
)
from coa_metrics.api.graph_contract import (
    ENGINE_CONNECTION as ENGINE_CONNECTION,
)
from coa_metrics.api.graph_contract import (
    ENGINE_HTTP as ENGINE_HTTP,
)
from coa_metrics.api.graph_contract import EXECUTOR_FILE
from coa_metrics.api.graph_contract import (
    INCOHERENT_METADATA as INCOHERENT_METADATA,
)
from coa_metrics.api.graph_contract import (
    INCOMPATIBLE_MEMBER as INCOMPATIBLE_MEMBER,
)
from coa_metrics.api.graph_contract import (
    MAX_MEMBERS_SETTING as MAX_MEMBERS_SETTING,
)
from coa_metrics.api.graph_contract import (
    MISSING_DECLARATION as MISSING_DECLARATION,
)
from coa_metrics.api.graph_contract import (
    NEPTUNE_ENDPOINT_ENV as NEPTUNE_ENDPOINT_ENV,
)
from coa_metrics.api.graph_contract import (
    PLATFORM_ENDPOINT_ENV as PLATFORM_ENDPOINT_ENV,
)
from coa_metrics.api.graph_contract import (
    PROFILE as PROFILE,
)
from coa_metrics.api.graph_contract import (
    REGISTERED_MAX_SEGMENTS as REGISTERED_MAX_SEGMENTS,
)
from coa_metrics.api.graph_contract import (
    REGISTERED_TIMEOUT_SECONDS as REGISTERED_TIMEOUT_SECONDS,
)
from coa_metrics.api.graph_contract import (
    RENDERABLE_DIRECTION as RENDERABLE_DIRECTION,
)
from coa_metrics.api.graph_contract import (
    XSD as XSD,
)
from coa_metrics.api.graph_contract import (
    GraphFiles as GraphFiles,
)
from coa_metrics.api.graph_contract import (
    GraphRouteUnavailable as GraphRouteUnavailable,
)
from coa_metrics.api.graph_contract import (
    GraphSourceUnusable as GraphSourceUnusable,
)
from coa_metrics.api.graph_demo import (
    _definition_refusal as _definition_refusal,
)
from coa_metrics.api.graph_demo import (
    _runtime as _runtime,
)
from coa_metrics.api.graph_demo import (
    demo_files as demo_files,
)
from coa_metrics.api.graph_demo import (
    enabled as enabled,
)
from coa_metrics.api.graph_demo import (
    in_lambda as in_lambda,
)
from coa_metrics.api.graph_source_config import (
    cluster_claim_pk as cluster_claim_pk,
)
from coa_metrics.api.graph_source_config import (
    compilable_config as compilable_config,
)
from coa_metrics.api.graph_source_config import (
    require_claim as require_claim,
)
from coa_metrics.api.graph_source_config import (
    require_endpoint as require_endpoint,
)
from coa_metrics.api.graph_source_config import (
    usable_config as usable_config,
)

logger = structlog.get_logger(__name__)


def _deployed_entry_point() -> Any:
    return importlib.import_module("coa_metric_graph.deployed")  # bundled in the metric Lambda


def _is_neptune_config_error(exc: Exception) -> bool:
    """Whether ``exc`` is neptune's NeptuneConfigError: the Lambda's Neptune configuration is missing or invalid."""
    try:
        config_error = importlib.import_module("coa_metric_graph.neptune_executor").NeptuneConfigError
    except ImportError:
        return False
    return isinstance(exc, config_error)


def _executor(files: GraphFiles) -> Any:
    """The registered source's executor, without changing the process environment; None for the legacy demo."""
    path = files[1].parent / EXECUTOR_FILE
    if not path.exists():
        return None
    config = json.loads(path.read_text())
    module = importlib.import_module("coa_metric_graph.neptune_executor")
    return module.NeptuneExecutor.from_env(
        {**os.environ, NEPTUNE_ENDPOINT_ENV: config["endpoint"], "COA_GRAPH_NEPTUNE_REGION": config["region"]}
    )


def evaluate_graph(files: GraphFiles, request: dict[str, Any], budget_seconds: float | None = None) -> dict[str, Any]:
    """Register the measure declarations (probes), then answer with exactly one execution.

    On the deployed route neptune's entry point answers on Neptune instead, as declared (no probes).
    """
    if in_lambda():  # in the Lambda, only Neptune answers
        return _evaluate_deployed(files, request, budget_seconds)
    try:
        runtime = _runtime()
    except ImportError:
        return {"status": "refused", "code": UNSUPPORTED_KIND, "answerExecutions": 0}
    try:
        registration = runtime.register_measures(*files)
        answer = runtime.execute_measure(*files, graph_request(request), registration=registration)
    except Exception as exc:
        if isinstance(exc, _definition_refusal()):  # a definition the graph catalog refuses: its typed refusal
            return to_wire(exc.payload.model_dump(mode="json"))
        raise GraphRouteUnavailable("the demo graph runtime failed") from exc
    return to_wire(answer)


def compile_graph(files: GraphFiles, request: dict[str, Any]) -> dict[str, Any]:
    """The SPARQL ``evaluate_graph`` would send for ``request``, never sent: ``{status, query}`` or a refusal.

    On the deployed route that is neptune's entry point's compile, with no Neptune call; on the demo seam the
    measures are registered (local probes) as they are before an answer, so the shape compiled is the one answered.
    """
    try:
        if in_lambda():
            with graph_timing.phase("engine"):
                compiled = _deployed_entry_point().compile_graph(
                    *files, request=graph_request(request), executor=_executor(files)
                )
        else:
            runtime = _runtime()
            registration = runtime.register_measures(*files)
            compiled = runtime.compile_query(*files, graph_request(request), registration=registration)
    except ImportError:
        return {"status": "refused", "code": UNSUPPORTED_KIND}
    except Exception as exc:
        if isinstance(exc, _definition_refusal()):  # a definition the graph catalog refuses: as evaluate_graph answers
            return {"status": "refused", "code": exc.payload.code, "message": exc.payload.message}
        if _is_neptune_config_error(exc):
            raise GraphRouteUnavailable("the deployed graph route is not configured") from exc
        raise GraphRouteUnavailable("the graph compiler failed") from exc
    if compiled.get("status") != "ok":
        message = compiled.get("message")
        reason = {"message": message} if isinstance(message, str) and message else {}
        return {"status": "refused", "code": compiled.get("code", ""), **reason}
    return {"status": "ok", "query": compiled["query"]}


def _evaluate_deployed(files: GraphFiles, request: dict[str, Any], budget_seconds: float | None) -> dict[str, Any]:
    try:
        entry = _deployed_entry_point()
    except ImportError as exc:
        logger.error("graph_route_unavailable", code=UNSUPPORTED_KIND, cause=type(exc).__name__, module=exc.name)
        return {"status": "refused", "code": UNSUPPORTED_KIND, "answerExecutions": 0}
    try:
        with graph_timing.phase("engine"):
            answer = entry.evaluate_graph(
                *files,
                request=graph_request(request),
                executor=graph_timing.timed_engine(_executor(files)),
                budget_seconds=budget_seconds,
            )
    except ValueError as exc:  # only a missing or invalid Neptune configuration; any other error is a fault
        if not _is_neptune_config_error(exc):
            raise
        logger.error("graph_route_not_configured", cause=type(exc).__name__)
        raise GraphRouteUnavailable("the deployed graph route is not configured") from exc
    if answer.get("status") != "ok":  # stage, code and the engine cause only: the message can carry the reply
        logger.warning(
            "graph_route_refused", stage=answer.get("stage"), code=answer.get("code"), **engine_cause(answer)
        )
    with graph_timing.phase("decode"):
        return to_wire(answer)


def engine_cause(answer: dict[str, Any]) -> dict[str, object]:
    """An engine_error refusal's HTTP status and Neptune code, or its connection failure's class, as log fields."""
    message = answer.get("message")
    if answer.get("code") != "engine_error" or not isinstance(message, str):
        return {}
    found = ENGINE_HTTP.search(message) or ENGINE_CONNECTION.search(message)
    if found is None:
        return {}
    fields: dict[str, object] = {key: value for key, value in found.groupdict().items() if value is not None}
    if "engine_status" in fields:
        fields["engine_status"] = int(found["engine_status"])
    return fields
