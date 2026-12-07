# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The graph route answers from the source registered through Connect Source.

The console registers an RDF_SPARQL source as a DATABASE row with a generated id and its named graph in
``configuration``. The governed catalog names its source in ``dataSourceId``, so pointing the route at the console row
is one re-import of the demo catalog with that id, through the existing import route. The script row stays.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.sources import source_from_record
from coa_metrics.api import evaluate_metrics
from coa_metrics.governed_store import NeptuneEnvelopeStore

from .interchange_fixtures import dispatch
from .registered_graph_source import HOST
from .test_evaluate_metrics_handler import _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

REPO = Path(__file__).resolve().parents[4]
TOOL = Path(__file__).resolve().parent / "import_body.py"
CATALOG = json.loads((REPO / "packages/metric-graph/tests/fixtures/affinity/demo_catalog.json").read_text())
SCRIPT_ROW = CATALOG["source"]
CONSOLE_ID = "ab2b5c4f-4cdb-4efb-bc16-58b964008856"
NAMESPACE = "N1"
CONSOLE_ROW = {
    "PK": f"NS#{NAMESPACE}",
    "SK": f"SRC#{CONSOLE_ID}",
    "sourceId": CONSOLE_ID,
    "namespaceId": NAMESPACE,
    "name": "affinity-graph",
    "sourceType": "DATABASE",
    "sourceSubType": "RDF_SPARQL",
    "status": "APPROVED",
    "queryable": True,
    "region": "us-west-2",
    "configuration": json.dumps(
        {
            "store": "neptune",
            "dataEndpoint": HOST,
            "region": "us-west-2",
            "dataNamedGraph": "https://example.test/affinity/graph",
            "authMode": "sigv4",
        }
    ),
}
IMPORT_ROUTE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"


def _tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("import_body", TOOL)
    assert spec is not None and spec.loader is not None, TOOL
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _send(method: str, resource: str, body: object = None) -> tuple[int, Any]:
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": NAMESPACE},
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "demo-admin"}},
    }
    rows = {SCRIPT_ROW["sourceId"]: {**SCRIPT_ROW, "status": "APPROVED"}, CONSOLE_ID: CONSOLE_ROW}
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources(rows)):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _segments() -> dict[str, Any]:
    status, body = _send("GET", "/namespaces/{namespaceId}/segments")
    assert status == 200, body
    return {s["name"]: s for s in body["segments"]}


def test_the_console_row_maps_to_sparql() -> None:
    source = source_from_record(CONSOLE_ROW)
    assert (source.language, source.dialect) == ("sparql", "1.1")


def test_the_import_body_names_only_the_console_source() -> None:
    body = _tool().import_body(CATALOG, CONSOLE_ID)
    assert body["dataSourceId"] == CONSOLE_ID
    assert body["loss"] == []
    assert len(body["documents"]) == len(CATALOG["documents"])
    named = [d["document"]["source"]["dataSourceId"] for d in body["documents"] if d["kind"] == "dataset"]
    assert named and set(named) == {CONSOLE_ID}
    assert SCRIPT_ROW["sourceId"] not in json.dumps(body)


def test_the_import_route_takes_the_body_against_the_console_row() -> None:
    body = _tool().import_body(CATALOG, CONSOLE_ID)
    assert _send("POST", IMPORT_ROUTE, body) == (200, {"imported": len(CATALOG["documents"]), "refused": []})
    assert sorted(_segments()) == [
        "appAffinity",
        "appAffinityAtLeast",
        "brandAffinity",
        "genreAffinity",
        "networkAffinity",
    ]


def _households_source() -> str:
    store = NeptuneEnvelopeStore([NAMESPACE])
    return str(store.get((NAMESPACE, "dataset", "households")).document["source"]["dataSourceId"])


def _script_row_import() -> None:
    old = {"dataSourceId": SCRIPT_ROW["sourceId"], "documents": CATALOG["documents"], "loss": []}
    assert _send("POST", IMPORT_ROUTE, old)[0] == 200


def test_a_re_import_without_replace_is_still_refused_as_a_duplicate() -> None:
    _script_row_import()
    status, body = _send("POST", IMPORT_ROUTE, _tool().import_body(CATALOG, CONSOLE_ID))
    assert (status, body["code"]) == (400, "duplicate_name"), body
    assert _households_source() == SCRIPT_ROW["sourceId"]


def test_replace_repoints_a_namespace_that_holds_the_script_row_import() -> None:
    """The deployed graph namespace holds the catalog imported against the script row (11:23Z)."""
    _script_row_import()
    body = {**_tool().import_body(CATALOG, CONSOLE_ID), "replace": True}
    assert _send("POST", IMPORT_ROUTE, body) == (200, {"imported": len(CATALOG["documents"]), "refused": []})
    assert _households_source() == CONSOLE_ID
    assert len(_segments()) == 5


def test_a_refused_replace_leaves_the_previous_import_in_place() -> None:
    _script_row_import()
    body = {**_tool().import_body(CATALOG, CONSOLE_ID), "replace": True}
    for item in body["documents"]:
        item["document"].pop("absence", None)
    status, refused = _send("POST", IMPORT_ROUTE, body)
    assert (status, refused["code"]) == (400, "schema_validation"), refused
    assert _households_source() == SCRIPT_ROW["sourceId"]
    assert len(_segments()) == 5
