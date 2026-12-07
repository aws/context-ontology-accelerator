# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local workspaces, exports and imports for the metric-service tests, all through the live routes, offline.

``local_store`` is a fresh local SPARQL store behind both metric stores, ``send`` calls a metric route on it, and
the workspace builders (``DEMOS``) seed the demo namespaces. Each file COA accepts is kept under
``fixtures/compat/inputs`` (PROVENANCE.md). ``imported`` posts one to the route the console uses
(ImportOsi for OSI 1.0, ImportMetrics with a format selector for Ossie 0.2 and COA-native v1) and returns what the route
answered and the stored objects read back, with generated ids, the importing principal and today's date normalised.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import importlib.util
import json
import re
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import export_namespace
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics, import_osi
from coa_metrics.neptune_client import MetricNeptuneClient
from coa_metrics.source_status import PERMISSIVE_ENV

from .interchange_fixtures import dispatch
from .test_governed_store import FakeNeptune

REPO = Path(__file__).resolve().parents[4]
COMPAT = Path(__file__).resolve().parent / "fixtures" / "compat"
INPUTS = COMPAT / "inputs"
AFFINITY = REPO / "packages" / "metric-graph" / "tests" / "fixtures" / "affinity"
if not AFFINITY.exists():
    pytest.skip(f"{AFFINITY} is not in the public mirror", allow_module_level=True)
SQL_MODULE = REPO / "packages" / "metric-service" / "tests" / "unit" / "affinity_sql.py"
T1A = REPO / "tests" / "unit" / "fixtures" / "t1a-catalog-and-calls.json"
NAMESPACE = "GOLDEN"
PRINCIPAL = "golden-importer"
GRAPH_SOURCE = json.loads((AFFINITY / "demo_catalog.json").read_text())["source"]
SQL_SOURCE = {"sourceId": "affinity_sql", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}
SQL_METRICS = [  # a SQL workspace with governed metrics, as the interchange route tests load one
    {
        "kind": "dataset",
        "key": "orders",
        "document": {
            "name": "orders",
            "source": {"dataSourceId": SQL_SOURCE["sourceId"], "table": "sales.orders"},
            "primaryKey": ["order_id"],
            "fields": [
                {"name": "order_id", "datatype": "string"},
                {"name": "amount", "datatype": "decimal", "scale": 2},
                {"name": "status", "datatype": "string", "dimension": True, "filterable": True},
            ],
        },
    },
    {
        "kind": "metric",
        "key": "revenue",
        "document": {
            "name": "revenue",
            "description": "Total order amount",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
        },
    },
    {
        "kind": "metric",
        "key": "order_count",
        "document": {
            "name": "order_count",
            "dataset": "orders",
            "measure": {"agg": "COUNT", "field": "orders.order_id"},
        },
    },
]
ROUTES = {
    "osi": "/namespaces/{namespaceId}/import-osi",
    "ossie": "/namespaces/{namespaceId}/import-metrics?documentFormat=ossie",
    "coa-native": "/namespaces/{namespaceId}/import-metrics?documentFormat=coa-native",
}
_ULID = re.compile(r"\b[0-9A-HJKMNP-TV-Z]{26}\b")
_TODAY = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:T[0-9:.]+(?:Z|[+-]\d{2}:\d{2})?)?\b")


class _Sources:
    """The namespace's source registry: the two demo sources (the console's registry, read-only here)."""

    items = {GRAPH_SOURCE["sourceId"]: GRAPH_SOURCE, SQL_SOURCE["sourceId"]: SQL_SOURCE}

    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        return self.items.get(data_source_id, {})

    async def lookup_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        """A registry that answers: the record, or {} for a source it does not hold."""
        return self.items.get(data_source_id, {})

    async def namespace_exists(self, namespace: str) -> bool:
        return namespace == NAMESPACE

    async def list_sources(self, namespace: str) -> list[dict[str, Any]]:
        return list(self.items.values())


@contextlib.contextmanager
def local_store() -> Iterator[FakeNeptune]:
    """A fresh local SPARQL store behind both metric stores, as the unit tests' ``neptune`` fixture."""
    fake = FakeNeptune()
    lookup = MagicMock()
    lookup.data_source_exists.return_value = True
    with (
        patch("coa_metrics.neptune_client._sparql_query", fake.query),
        patch("coa_metrics.neptune_client._sparql_update", fake.update),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources()),
        patch.object(import_osi, "_get_lookup", return_value=lookup),
        patch.object(import_osi, "_get_opensearch", return_value=MagicMock()),
        patch.object(import_osi, "_neptune", None),
        patch.dict("os.environ", {PERMISSIVE_ENV: "true", "ALLOWED_ORIGIN": "https://test.example.com"}),
    ):
        yield fake


def send(method: str, resource: str, body: object = None) -> tuple[int, Any]:
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": NAMESPACE},
        "queryStringParameters": None,
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": {"principalId": PRINCIPAL, "email": PRINCIPAL}},
    }
    response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _load(source: dict[str, Any], documents: list[dict[str, Any]]) -> None:
    body = {"dataSourceId": source["sourceId"], "documents": documents, "loss": []}
    status, answer = send("POST", "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents", body)
    assert status == 200, answer


def _sql_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("affinity_sql", SQL_MODULE)
    assert spec is not None and spec.loader is not None, SQL_MODULE
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sql_demo() -> None:
    module = _sql_module()
    catalog = module.catalog(module.load_data(AFFINITY / "data.json"), SQL_SOURCE["sourceId"])
    _load(SQL_SOURCE, catalog["documents"])


def _graph_source() -> None:
    _load(GRAPH_SOURCE, json.loads((AFFINITY / "demo_catalog.json").read_text())["documents"])


def _sql_metrics() -> None:
    _load(SQL_SOURCE, SQL_METRICS)


def _t1a_seed() -> None:
    _graph_source()
    _load(GRAPH_SOURCE, json.loads(T1A.read_text())["documents"])


def _export(route: str) -> str:
    status, body = send("GET", f"/namespaces/{{namespaceId}}/{route}")
    assert status == 200, body
    return str(body["content"])


DEMOS = {  # file name: (workspace builder, export route)
    "ossie-0.2-affinity-sql-demo.json": (_sql_demo, "export-metrics?documentFormat=ossie"),
    "ossie-0.2-sql-metrics.json": (_sql_metrics, "export-metrics?documentFormat=ossie"),
    "coa-native-1-affinity-graph-demo.json": (_graph_source, "export-metrics?documentFormat=coa-native"),
    "coa-native-1-t1a-seed.json": (_t1a_seed, "export-metrics?documentFormat=coa-native"),
}


def _plain_metric() -> Any:
    from coa_metrics.neptune_client import MetricDefinition, MetricDialect  # noqa: PLC0415

    return MetricDefinition(
        name="order_count",
        description="Orders placed",
        expression_dialects=[MetricDialect(dialect="ANSI_SQL", expression="SELECT COUNT(order_id) FROM orders")],
        data_source_id="ds-1",
        source_table="orders",
    )


def format_of(name: str) -> str:
    return "osi" if name.startswith("osi-") else "ossie" if name.startswith("ossie-") else "coa-native"


def imported(name: str, data_source_id: str | None = None, accept_losses: bool = False) -> dict[str, Any]:
    """What the import route answers for the frozen input ``name``, and the stored objects read back.

    Without ``data_source_id`` the body is the console's (the file only); with it, the API's Ossie option; with
    ``accept_losses`` too, the console's confirmed import of another tool's file (F1 §5.7).
    """
    text = (INPUTS / name).read_text()
    body: dict[str, Any] = {"content": text, **({"dataSourceId": data_source_id} if data_source_id else {})}
    if accept_losses:
        body["acceptLosses"] = True
    with local_store():
        status, answer = send("POST", ROUTES[format_of(name)], body)
        stored = _stored()
    record = {"input": name, "route": ROUTES[format_of(name)], "body": sorted(body), "status": status, "answer": answer}
    return normalised({**record, "dataSourceId": data_source_id, **stored})


def _stored() -> dict[str, Any]:
    """Both stores: the governed catalog's documents, the legacy metric store's metrics (OSI 1.0's route), and the
    governed fragment metrics read as the metric store held them (OSI 1.0 carries them)."""
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore([NAMESPACE]), require_segment_semantics=False)
    exported = export_namespace(catalog, NAMESPACE)
    documents = sorted(exported["documents"], key=lambda d: (d["kind"], str(d["document"].get("name", ""))))
    metrics = sorted(
        (_plain(m) for m in MetricNeptuneClient().get_metrics_bulk(NAMESPACE)), key=lambda m: str(m.get("name"))
    )
    fragments = sorted(
        (_plain(m) for m in governed_store.fragment_definitions(NAMESPACE)), key=lambda m: str(m.get("name"))
    )
    governed = {"documents": documents, "loss": exported["loss"]}
    return {"governed": governed, "legacy_metrics": metrics, "fragment_metrics": fragments}


def _plain(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, datetime.date | datetime.datetime):
        return value.isoformat()
    return value if isinstance(value, str | int | float | bool | type(None)) else str(value)


def normalised(record: dict[str, Any]) -> dict[str, Any]:
    """Generated ids by order of first appearance (``<id:1>``...), today's dates as ``<today>``, sorted keys."""
    text = json.dumps(record, sort_keys=True, default=str)
    seen: dict[str, str] = {}
    text = _ULID.sub(lambda m: seen.setdefault(m.group(0), f"<id:{len(seen) + 1}>"), text)
    today = datetime.datetime.now(datetime.UTC).date().isoformat()
    text = _TODAY.sub(lambda m: "<today>" if m.group(0).startswith(today) else m.group(0), text)
    result: dict[str, Any] = json.loads(text)
    return result
