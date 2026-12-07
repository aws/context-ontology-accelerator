# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The metric-read worlds: namespaces on a local SPARQL store, read through the routes the console and the API use.

Each world in ``WORLDS`` seeds one namespace (metric-store OSI 1.0 metrics, the SQL demo's governed catalog, governed
SQL metrics, or the graph aggregate seed). ``built`` builds one on a fresh store with its sources registered,
``_send`` calls a metric route on it, and ``_caller`` nests a caller whose grant names only some metrics
(``restricted_names``) or none at all (unrestricted).
"""

from __future__ import annotations

import contextlib
import json
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

from coa_common.dao import DynamoDBDAO
from coa_metrics.api import evaluate_metrics
from coa_metrics.neptune_client import MetricDefinition, MetricDialect, MetricNeptuneClient
from coa_serve.clients.base import QueryResult
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from . import golden_compat as gc
from .interchange_fixtures import dispatch
from .test_affinity_sql_demo import _SqliteAthena

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
NS = gc.NAMESPACE
METRICS = "/namespaces/{namespaceId}/metrics"
METRIC = "/namespaces/{namespaceId}/metrics/{name}"
EVALUATE = "/namespaces/{namespaceId}/evaluate-metrics"
CATALOG = "/namespaces/{namespaceId}/evaluate-metrics/catalog"
T1A = json.loads(gc.T1A.read_text())
SOURCES = {  # the registry: the two demo sources, and the SQL sources the OSI 1.0 files' metrics name
    **gc._Sources.items,
    **{
        source_id: {"sourceId": source_id, "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}
        for source_id in ("ds-1", "ds-warehouse-prod", "f2f4304d-72e0-48ce-aa8a-20ec05fc15d6")
    },
}


class _Engine:
    """The SQL engine Evaluate submits to: the SQL demo's tables in SQLite, or none (every statement recorded)."""

    def __init__(self, tables: dict[str, list[list[str]]] | None = None) -> None:
        self.inner = _SqliteAthena(tables or {})
        self.statements = self.inner.statements

    async def execute(self, sql: str, **kw: Any) -> QueryResult:
        try:
            return await self.inner.execute(sql, **kw)
        except sqlite3.Error as exc:  # a world without data: the statement is recorded, the call fails as an engine
            raise RuntimeError(f"no such data here: {exc}") from exc


def _caller(allowed: list[str] | None) -> contextlib.AbstractContextManager[None]:
    return grant_row(**({} if allowed is None else {"allowedMetrics": list(allowed)}))


@contextlib.contextmanager
def grant_row(**fields: Any) -> Iterator[None]:
    """Serve one caller grant from the in-memory role mapping table."""
    row = {"resourceId": NS, "role": "data-analyst", **fields}
    with (
        patch.dict("os.environ", {"RRM_TABLE_NAME": "rrm-h2"}),
        patch.object(DynamoDBDAO, "__init__", lambda self, *a, **k: None),
        patch.object(DynamoDBDAO, "query_all", lambda self, params: [dict(row)]),
    ):
        yield


def _send(
    method: str,
    resource: str,
    body: object = None,
    name: str | None = None,
    engine: _Engine | None = None,
    query: dict[str, str] | None = None,
    authorizer: dict[str, str] | None = None,
) -> dict[str, Any]:
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": NS, **({"name": name} if name else {})},
        "queryStringParameters": query,
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": {"principalId": gc.PRINCIPAL, "email": gc.PRINCIPAL, **(authorizer or {})}},
    }
    with (
        patch.object(evaluate_metrics, "_query_executor", return_value=engine or _Engine()),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        response = dispatch(event, None)
    return {"status": response["statusCode"], "body": json.loads(response["body"] or "null")}


# -- worlds -------------------------------------------------------------------------------------


def _import_osi(path: Path) -> None:
    answer = _send("POST", gc.ROUTES["osi"], {"content": path.read_text()})
    assert answer["status"] == 200, answer


def _legacy_osi() -> None:
    """The metric store only: every OSI 1.0 file COA accepts today (SQL metrics with aiContext, and a fragment)."""
    for path in (
        EXAMPLES / "sample-osi-import.yaml",
        EXAMPLES / "pc-insurance-metrics.yaml",
        gc.INPUTS / "osi-1.0-fragments.yaml",
    ):
        _import_osi(path)


HOUSEHOLD_TOTAL = MetricDefinition(
    name="household_total",
    description="Every household",
    expression_dialects=[MetricDialect(dialect="POSTGRESQL", expression="SELECT COUNT(*) FROM households")],
    data_source_id=gc.SQL_SOURCE["sourceId"],
    source_table="households",
    effective_from="2026-01-15",
    defined_by="console-user",
)


def _sql_demo_mixed() -> None:
    """The SQL demo's governed catalog, plus a metric-store SQL metric over the same tables."""
    gc._sql_demo()
    MetricNeptuneClient().create_metric(NS, HOUSEHOLD_TOTAL)


def _sql_metrics_mixed() -> None:
    """Governed SQL metrics next to metric-store SQL metrics in one namespace."""
    gc._sql_metrics()
    _import_osi(EXAMPLES / "sample-osi-import.yaml")


WORLDS: dict[str, Callable[[], None]] = {
    "legacy-osi": _legacy_osi,
    "sql-demo-mixed": _sql_demo_mixed,
    "sql-metrics-mixed": _sql_metrics_mixed,
    "graph-aggregates": gc._t1a_seed,
}


def _engine(world: str) -> _Engine:
    if world != "sql-demo-mixed":
        return _Engine()
    module = gc._sql_module()
    return _Engine(module.tables(module.load_data(gc.AFFINITY / "data.json")))


@contextlib.contextmanager
def _graph_runtime(world: str) -> Iterator[None]:
    """The bundled graph prototype, its catalog folder bound to this namespace, as the graph aggregate tests run it."""
    if world != "graph-aggregates":
        yield
        return
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "affinity"
        shutil.copytree(gc.AFFINITY / "prototype", folder)
        files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
        (folder / "manifest.json").write_text(json.dumps({"namespaces": {NS: files}}))
        env = {"COA_LOCAL_DEMO": "1", "COA_DEMO_GRAPH_CATALOG": str(folder / "manifest.json")}
        with patch.dict("os.environ", env):
            yield


# -- names and grants---------------------------------------------------------------------------------


def _legacy_names() -> list[str]:
    return sorted(m.name for m in MetricNeptuneClient().get_metrics_bulk(NS))


def _governed_names() -> list[str]:
    body = _send("GET", CATALOG)["body"] or {}
    return sorted(str(m["name"]) for m in body.get("metrics", []))


def restricted_names(names: list[str]) -> list[str]:
    """The restricted caller's grant: every other metric name, in sorted order."""
    return sorted(names)[::2]


@contextlib.contextmanager
def built(world: str) -> Iterator[None]:
    """The world on a fresh local store, its sources registered; an unrestricted caller unless a test nests one."""
    with gc.local_store(), patch.object(gc._Sources, "items", SOURCES), _graph_runtime(world), _caller(None):
        WORLDS[world]()
        yield
