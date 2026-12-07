# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The deployed graph route's one entry point: our compiler and firewall, executed on Neptune.

The metric Lambda calls evaluate_graph with the catalog files and the request; every execution goes through the
executor (by default the Neptune executor its environment configures), never the local RDFLib operations, so the
sources file's dataset_path is not read. The executor is bound to the catalog's own source: a guarded query for any
other graph or predicate scope is refused before it is sent. The answer is
execute_measure's: a typed refusal, or the complete answer with the compiled SPARQL it executed.
"""

from __future__ import annotations

from pathlib import Path

from coa_metric_graph.admission import load_catalog, load_sources
from coa_metric_graph.compiler import selected_source
from coa_metric_graph.measure_models import MEASURE_PROFILE_VERSION
from coa_metric_graph.measure_runtime import compiled_query, execute_measure
from coa_metric_graph.models import AdmissionError, Source
from coa_metric_graph.neptune_executor import NeptuneExecutor
from coa_metric_graph.remote_engine import GuardedQuery, RemoteEngine


class SourceBound:
    """An engine that sends only guarded queries for one trusted source."""

    def __init__(self, engine: RemoteEngine, source: Source) -> None:
        """Bind the engine to the source."""
        self.engine = engine
        self.source = source

    @property
    def row_cap(self) -> int:
        """The engine's row cap."""
        return self.engine.row_cap

    def select(self, query: GuardedQuery, timeout_seconds: float) -> bytes:
        """Refuse a query issued for another graph or predicate scope; else send it."""
        # Fail closed on a caller that passes something other than its annotation; widen it to object (rps).
        issued = query.source if isinstance(query, GuardedQuery) else None  # type: ignore[redundant-expr]
        if issued is None or (issued.graph, issued.predicates) != (self.source.graph, self.source.predicates):  # type: ignore[redundant-expr]
            raise AdmissionError("guard", "graph_scope", "A query for another source than the catalog's")
        return self.engine.select(query, timeout_seconds)


def evaluate_graph(
    metrics_path: str | Path,
    sources_path: str | Path,
    measures_path: str | Path,
    request: object,
    *,
    executor: RemoteEngine | None = None,
    budget_seconds: float | None = None,
) -> dict[str, object]:
    """Answer one request with exactly one execution on the remote engine (none when refused)."""
    try:
        trusted = selected_source(load_catalog(metrics_path), load_sources(sources_path))
    except AdmissionError as error:
        return error.payload.model_dump(mode="json")
    engine = SourceBound(executor if executor is not None else NeptuneExecutor.from_env(), trusted)
    return execute_measure(
        metrics_path, sources_path, measures_path, request, engine=engine, budget_seconds=budget_seconds
    )


def compile_graph(
    metrics_path: str | Path,
    sources_path: str | Path,
    measures_path: str | Path,
    request: object,
    *,
    executor: RemoteEngine | None = None,
) -> dict[str, object]:
    """The SPARQL evaluate_graph would send to Neptune for ``request``, never sent; or its typed refusal.

    It reads what evaluate_graph reads before sending: the trusted source, the Neptune configuration (a missing one
    raises NeptuneConfigError, as evaluate_graph does) and SourceBound's scope check, so a query compiled here is
    one evaluate_graph would send. The engine is never called.
    """
    try:
        trusted = selected_source(load_catalog(metrics_path), load_sources(sources_path))
    except AdmissionError as error:
        return error.payload.model_dump(mode="json")
    if executor is None:
        NeptuneExecutor.from_env()  # configuration only: raises when evaluate_graph could not send either
    try:
        compiled = compiled_query(metrics_path, sources_path, measures_path, request, anchor=True)
        if (compiled.source.graph, compiled.source.predicates) != (trusted.graph, trusted.predicates):
            raise AdmissionError("guard", "graph_scope", "A query for another source than the catalog's")
    except AdmissionError as error:
        return error.payload.model_dump(mode="json")
    return {"status": "ok", "profile": MEASURE_PROFILE_VERSION, "query": compiled.query}
