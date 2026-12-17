# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Schema visibility for metric reads.

A metric's SQL ``expression`` and ``sourceTable`` disclose table/column names
(``viewSource``), and its ``ontologyConcepts`` disclose ontology IRIs
(``viewOntology``). A schema-blind caller (``data-analyst``) may still list and
read metrics by name, description and AI context, but those fields are withheld.

The rights arrive as ``canViewSource`` / ``canViewOntology`` in the authorizer
context. Deployed handlers withhold each field unless the authorizer grants its
schema permission. The local API accepts legacy events that omit both flags.
"""

from __future__ import annotations

import os
from typing import Any

from coa_authorization.schema_visibility import SchemaVisibility, from_authorizer_context


def visibility_from_event(event: dict[str, Any]) -> SchemaVisibility:
    """Read schema rights from the authorizer context, failing closed in Lambda."""
    ctx = (event.get("requestContext") or {}).get("authorizer") or {}
    return from_authorizer_context(ctx, missing="blind" if os.environ.get("AWS_LAMBDA_FUNCTION_NAME") else "full")


def withhold_metric_schema(metric: dict[str, Any], vis: SchemaVisibility) -> dict[str, Any]:
    """Blank the schema-bearing fields of one serialized metric (returns a new dict).

    ``expression`` and ``sourceTable`` are required by the Smithy output shape,
    so they are emptied rather than dropped.
    """
    out = dict(metric)
    if not vis.source:
        if "expression" in out:
            out["expression"] = {"dialects": []}
        if "sourceTable" in out:
            out["sourceTable"] = ""
    if not vis.ontology:
        out.pop("ontologyConcepts", None)
    return out


_SQL_MEASURES = ("sqlStatement", "fragment")


def _withheld_measure(measure: Any, vis: SchemaVisibility, graph: bool) -> Any:
    if not isinstance(measure, dict):
        return measure
    if "agg" in measure and "field" in measure and not (vis.ontology if graph else vis.source):
        return {k: v for k, v in measure.items() if k != "field"}  # the function stays; the field names schema
    if not vis.source and any(k in measure for k in _SQL_MEASURES):
        return {"bodyKind": "sql"}
    if not vis.ontology and "sparqlStatement" in measure:
        return {"bodyKind": "sparql"}
    return measure


def _withheld_governed_metric(metric: dict[str, Any], vis: SchemaVisibility, graph: bool) -> dict[str, Any]:
    measure = metric.get("measure")
    out = {**metric, "measure": _withheld_measure(measure, vis, graph)} if "measure" in metric else dict(metric)
    if not vis.source:
        out.pop("dataset", None)
    if not vis.ontology:
        out.pop("ontologyConcepts", None)
    return out


def _withheld_segment(segment: dict[str, Any], vis: SchemaVisibility) -> dict[str, Any]:
    out = dict(segment)
    body = segment.get("body")
    language = next((k for k in ("sql", "sparql") if isinstance(body, dict) and k in body), None)
    if (language == "sql" and not vis.source) or (language == "sparql" and not vis.ontology):
        out.pop("body")
        out["bodyKind"] = language
    scope = segment.get("scope")
    if not vis.source and isinstance(scope, dict) and "dataset" in scope:
        out["scope"] = {k: v for k, v in scope.items() if k != "dataset"}
    return out


def _dataset_visible(dataset: dict[str, Any], vis: SchemaVisibility) -> bool:
    """A table names source schema, a graph class ontology schema."""
    source = dataset.get("source")
    graph = isinstance(source, dict) and "graphClass" in source
    return vis.ontology if graph else vis.source


def _withheld_entity(entity: dict[str, Any], vis: SchemaVisibility) -> dict[str, Any]:
    """An entity's identity names its key table and columns (SQL) or its class (graph)."""
    identity = entity.get("identity")
    if not isinstance(identity, dict):
        return entity
    if vis.ontology if identity.get("kind") == "RDF_IRI" else vis.source:
        return entity
    return {k: v for k, v in entity.items() if k != "identity"}


def withhold_catalog_schema(
    view: dict[str, Any], vis: SchemaVisibility, graph_metric_ids: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """The Evaluate catalog with the schema the caller may not read withheld (returns a new dict).

    Without ``viewSource``: SQL and fragment measures, segment SQL bodies, datasets (a metric's, a segment scope's),
    the table datasets listed and a SQL entity's identity. Without ``viewOntology``: SPARQL statements, segment SPARQL
    bodies, ontology concepts, the graph datasets and graph relationships listed and a graph entity's identity. A
    relationship is listed only while both its datasets are. A withheld body leaves
    ``bodyKind`` (``sql`` or ``sparql``). An aggregate keeps its function (``agg``) and loses its ``field``, which
    names a table and column (or, for a metric in ``graph_metric_ids``, a graph field): without ``viewSource`` for a
    SQL metric, without ``viewOntology`` for a graph one. Ids, names, parameters, presets, the entities and
    ``metricFilterFields`` stay, so the caller still sees what it may evaluate.
    """
    if vis.full:
        return view
    out = dict(view)
    datasets = [d for d in view.get("datasets", []) if isinstance(d, dict) and _dataset_visible(d, vis)]
    kept = {d.get("name") for d in datasets}
    if "datasets" in view:
        out["datasets"] = datasets
    if "relationships" in view:
        out["relationships"] = [
            r
            for r in view["relationships"]
            if isinstance(r, dict)
            and r.get("from") in kept
            and r.get("to") in kept
            and (vis.ontology or "graph" not in r)
        ]
    out["entities"] = [_withheld_entity(e, vis) if isinstance(e, dict) else e for e in view.get("entities", [])]
    out["segments"] = [_withheld_segment(s, vis) if isinstance(s, dict) else s for s in view.get("segments", [])]
    out["metrics"] = [
        _withheld_governed_metric(m, vis, m.get("metricId") in graph_metric_ids) if isinstance(m, dict) else m
        for m in view.get("metrics", [])
    ]
    return out


def _query_language(query: str) -> str:
    """``sparql`` when the statement parses as SPARQL 1.1, ``sql`` when it does not, ``unknown`` otherwise."""
    from pyparsing import ParseException  # noqa: PLC0415  the evaluate routes' parser: not loaded by main's routes
    from rdflib.plugins.sparql import prepareQuery  # noqa: PLC0415

    try:
        prepareQuery(query)
    except ParseException:
        return "sql"
    except Exception:  # noqa: BLE001  a statement rdflib parsed but cannot prepare is evidence of neither
        return "unknown"
    return "sparql"


def withhold_evaluated_query(answer: dict[str, Any], vis: SchemaVisibility) -> dict[str, Any]:
    """An EvaluateMetrics answer without its compiled ``query`` unless the caller may see that language's schema.

    SQL needs ``viewSource``, SPARQL ``viewOntology``; a statement whose language can't be told needs both.
    """
    query = answer.get("query")
    if not isinstance(query, str) or vis.full:
        return answer
    language = _query_language(query)
    allowed = {"sql": vis.source, "sparql": vis.ontology}.get(language, False)
    return answer if allowed else {k: v for k, v in answer.items() if k != "query"}
