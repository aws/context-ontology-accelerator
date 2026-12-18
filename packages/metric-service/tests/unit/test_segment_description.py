# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A governed segment's description, through the routes.

1. The server accepts it: governed-document ImportMetrics stores it, and ListSegments / GetSegment answer it as the
   additive SegmentDescription member; a segment without one answers as before (C1).
2. The exports carry it: COA-native (a graph segment) and Ossie (a field segment and a parameterized one) files
   re-import with it and lose nothing (C3).
3. It is answer-neutral: two segments that differ only in their description execute the same SQL and the same
   SPARQL and give the same answers (C4).
"""

from __future__ import annotations

import json
import shutil
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_control_plane_server.models.get_segment_response_content import GetSegmentResponseContent
from coa_control_plane_server.models.list_segments_response_content import ListSegmentsResponseContent
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics

from . import test_graph_segment_console_body as console
from .governed_fixtures import AFFINITY, EXPORT_NATIVE, GRAPH_SOURCE, NAMESPACES, SQL_DOCUMENTS, SQL_SOURCE
from .interchange_fixtures import dispatch
from .test_evaluate_metrics_handler import CALL, _call, _governed
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_interchange_routes import EXPORT_OSSIE, IMPORT_NATIVE, IMPORT_OSSIE

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

SEGMENTS = "/namespaces/{namespaceId}/segments"
BIG = "Orders over 100, by amount."
TIERED = "Orders at or above the chosen floor."
FANS = "Housemates with a streamflix app affinity."
SQL_SEGMENTS = [
    {
        "kind": "segment",
        "key": "big_orders",
        "document": {
            "name": "big_orders",
            "description": BIG,
            "scope": {"dataset": "orders"},
            "absence": "no_row_or_edge",
            "body": {"sqlText": "amount > 100"},
        },
    },
    {
        "kind": "segment",
        "key": "orders_over",
        "document": {
            "name": "orders_over",
            "description": TIERED,
            "scope": {"dataset": "orders"},
            "parameters": [
                {
                    "name": "floor",
                    "type": "number",
                    "minimum": "0",
                    "maximum": "1000",
                    "operator": ">=",
                    "operatorOverride": True,
                }
            ],
            "absence": "no_row_or_edge",
            "body": {"sqlText": "amount >= :floor"},
        },
    },
]
S = "https://example.test/affinity/schema/"
ID = "https://example.test/affinity/id/"
GRAPH_SEGMENT = {
    "kind": "segment",
    "key": "streamflix_fans",
    "document": {
        "name": "streamflix_fans",
        "description": FANS,
        "scope": {"entityId": "housemate"},
        "absence": "no_row_or_edge",
        "body": {
            "sparql": {
                "languageVersion": "1.1",
                "memberVariable": "member",
                "text": f"?member <{S}appAffinity> ?a . ?a <{S}target> <{ID}app/streamflix> .",
            }
        },
    },
}


class _Sources:
    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        item = {s["sourceId"]: s for s in (SQL_SOURCE, GRAPH_SOURCE)}.get(data_source_id, {})
        return {**item, "status": item.get("status", "APPROVED")} if item else {}  # a verified source

    async def namespace_exists(self, namespace: str) -> bool:
        return namespace in NAMESPACES


def _send(method: str, resource: str, namespace: str, body: object = None, path: dict[str, str] | None = None) -> Any:
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": namespace, **(path or {})},
        "queryStringParameters": None,
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "demo-admin"}},
    }
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources()):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _load(namespace: str, source_id: str, documents: list[dict[str, Any]]) -> None:
    body = {"dataSourceId": source_id, "documents": documents, "loss": []}
    status, answer = _send(
        "POST", "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents", namespace, body
    )
    assert status == 200, answer


def _described(namespace: str) -> dict[str, str | None]:
    status, body = _send("GET", SEGMENTS, namespace)
    assert status == 200, body
    ListSegmentsResponseContent.model_validate(body)
    return {s["name"]: s.get("description") for s in body["segments"]}


def test_list_and_get_segment_answer_the_description_in_the_smithy_shape() -> None:
    _load("N1", "orders_db", [*SQL_DOCUMENTS, *SQL_SEGMENTS])
    assert _described("N1") == {"big_orders": BIG, "orders_over": TIERED}
    status, body = _send("GET", SEGMENTS + "/{segmentId}", "N1", path={"segmentId": "orders_over"})
    assert status == 200, body
    assert GetSegmentResponseContent.model_validate(body).segment.description == TIERED


def test_a_segment_with_no_description_answers_none() -> None:
    plain = json.loads(json.dumps(SQL_SEGMENTS[0]))
    del plain["document"]["description"]
    _load("N1", "orders_db", [*SQL_DOCUMENTS, plain])
    assert _described("N1") == {"big_orders": None}


def test_the_evaluate_catalog_answers_a_segment_without_a_description_as_stored() -> None:
    """The catalog's segment is the stored document plus its id, so an undescribed one is unchanged."""
    plain = json.loads(json.dumps(SQL_SEGMENTS[1]))
    del plain["document"]["description"]
    _load("N1", "orders_db", [*SQL_DOCUMENTS, plain, SQL_SEGMENTS[0]])
    status, body = _send("GET", "/namespaces/{namespaceId}/evaluate-metrics/catalog", "N1")
    assert status == 200, body
    by_name = {s["name"]: s for s in body["segments"]}
    assert "description" not in by_name["orders_over"]
    assert by_name["big_orders"]["description"] == BIG


def test_the_ossie_file_carries_both_descriptions_and_re_imports_them() -> None:
    _load("N1", "orders_db", [*SQL_DOCUMENTS, *SQL_SEGMENTS])
    status, exported = _send("GET", EXPORT_OSSIE, "N1")
    assert status == 200, exported
    held = [(loss["object"], loss["reason"]) for loss in exported["losses"]]
    assert held == [("segment:orders_over", "extension_only")], exported  # held in the COA extension, not lost
    text = exported["content"]
    status, report = _send("POST", IMPORT_OSSIE, "N3", {"content": text})
    assert status == 200, report
    assert _described("N3") == {"big_orders": BIG, "orders_over": TIERED}


def test_the_coa_native_file_carries_a_graph_segment_s_description() -> None:
    _load("N1", GRAPH_SOURCE["sourceId"], [*AFFINITY["documents"], GRAPH_SEGMENT])
    text = _send("GET", EXPORT_NATIVE, "N1")[1]["content"]
    assert json.loads(text)["loss"] == []
    status, report = _send("POST", IMPORT_NATIVE, "N3", {"content": text})
    assert status == 200, report
    assert _described("N3")["streamflix_fans"] == FANS


def _undescribed(item: dict[str, Any], name: str) -> dict[str, Any]:
    twin = json.loads(json.dumps(item))
    del twin["document"]["description"]
    twin["key"] = twin["document"]["name"] = name
    return twin


def test_a_description_changes_no_sql_executed_and_no_answer() -> None:
    """On SQL, the described segment and its undescribed twin execute the same call."""
    _governed()
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    real = {
        "name": "real_described",
        "scope": {"dataset": "customers"},
        "body": {"sql": {"predicate": "is_test = FALSE"}},
    }
    catalog.create_segment("N1", {**real, "description": "Customers that are not test accounts."})
    catalog.create_segment("N1", {**real, "name": "real_twin"})
    answers = []
    for name in ("real_described", "real_twin"):
        response, body, executor, _ = _call({**CALL, "segments": [{"segment": name}]})
        assert response["statusCode"] == 200, body
        answers.append(({k: v for k, v in body.items() if k != "query"}, [sql for sql, *_ in executor.calls]))
    assert answers[0] == answers[1]


def test_a_description_changes_no_sparql_executed_and_no_answer(tmp_path: Path) -> None:
    """On SPARQL, the described segment and its undescribed twin select the same members and query.

    Without the demo-only graph prototype (ms-unit-plain) the route refuses both twins the same way
    (unsupported_kind, nothing run), so the test runs in both modes and skips nothing.
    """
    folder = tmp_path / "affinity"
    shutil.copytree(console.AFFINITY / "prototype", folder)
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    (folder / "manifest.json").write_text(json.dumps({"namespaces": {"N1": files}}))
    twin = _undescribed(GRAPH_SEGMENT, "streamflix_twin")
    # the console body's own segment reads like streamflix_fans, so only its dataset and entity are imported first
    setup = {**console.BODY, "documents": [d for d in console.BODY["documents"] if d["kind"] != "segment"]}
    governed_import = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"
    imported = console._send("POST", governed_import, setup)
    assert imported[0] == 200, imported
    body = {"dataSourceId": console.SOURCE["sourceId"], "documents": [GRAPH_SEGMENT, twin], "loss": []}
    imported = console._send("POST", "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents", body)
    assert imported[0] == 200, imported
    env = {"COA_LOCAL_DEMO": "1", "COA_DEMO_GRAPH_CATALOG": str(folder / "manifest.json")}
    answers = []
    for name in ("streamflix_fans", "streamflix_twin"):
        request = {"entity": "housemate", "segments": [{"segment": name}], "read": "members", "maxMembers": 40}
        status, answer = console._send("POST", "/namespaces/{namespaceId}/evaluate-metrics", request, env)
        answers.append((status, answer))
    assert answers[0] == answers[1]
    status, answer = answers[0]
    if find_spec("coa_metric_graph") is None:
        assert (status, answer["status"], answer["code"], answer["answerExecutions"]) == (
            200,
            "refused",
            "unsupported_kind",
            0,
        )
    else:
        assert (status, answer["status"], len(answer["members"])) == (200, "ok", 29), answer


PRESET = {
    "kind": "segment",
    "key": "orders_at",
    "document": {
        "name": "orders_at",
        "description": "Orders at or above a named floor.",
        "scope": {"dataset": "orders"},
        "parameters": [
            {
                "name": "floor",
                "type": "number",
                "minimum": "0",
                "maximum": "1000",
                "operator": ">=",
                "operatorOverride": True,
            }
        ],
        "presets": {"hundred": {"floor": "100"}},
        "absence": "no_row_or_edge",
        "body": {"sqlText": "amount >= :floor"},
    },
}


def test_every_described_segment_of_a_mixed_namespace_survives_both_files() -> None:
    """Field, model-level, preset and graph segments, SQL and graph in one namespace."""
    _load("N1", GRAPH_SOURCE["sourceId"], [*AFFINITY["documents"], GRAPH_SEGMENT])
    _load("N1", "orders_db", [*SQL_DOCUMENTS, *SQL_SEGMENTS, PRESET])
    before = _described("N1")
    assert {name: text for name, text in before.items() if text} == {
        "big_orders": BIG,
        "orders_over": TIERED,
        "orders_at": "Orders at or above a named floor.",
        "streamflix_fans": FANS,
    }
    native = _send("GET", EXPORT_NATIVE, "N1")[1]["content"]
    ossie_text = _send("GET", EXPORT_OSSIE, "N1")[1]["content"]
    assert _send("POST", IMPORT_NATIVE, "N3", {"content": native})[0] == 200
    assert _send("POST", IMPORT_OSSIE, "N3", {"content": ossie_text})[0] == 200
    assert _described("N3") == before


def test_a_field_segment_s_description_is_also_the_ossie_field_s_own() -> None:
    """A reader without the COA extension sees it in Ossie's native Field.description."""
    _load("N1", "orders_db", [*SQL_DOCUMENTS, *SQL_SEGMENTS])
    doc = json.loads(_send("GET", EXPORT_OSSIE, "N1")[1]["content"])
    (orders,) = doc["datasets"]
    field = next(f for f in orders["fields"] if f["name"] == "big_orders")
    assert field["description"] == BIG


def test_an_ossie_native_edit_of_a_field_segment_s_description_is_imported() -> None:
    """The field's own Field.description wins, as a metric's native description does."""
    _load("N1", "orders_db", [*SQL_DOCUMENTS, *SQL_SEGMENTS])
    doc = json.loads(_send("GET", EXPORT_OSSIE, "N1")[1]["content"])
    field = next(f for f in doc["datasets"][0]["fields"] if f["name"] == "big_orders")
    field["description"] = "Orders over 100, edited in an Ossie editor."
    status, report = _send("POST", IMPORT_OSSIE, "N3", {"content": json.dumps(doc)})
    assert status == 200, report
    assert _described("N3")["big_orders"] == "Orders over 100, edited in an Ossie editor."


def test_a_field_segment_whose_native_description_is_removed_keeps_the_extension_s() -> None:
    """The COA payload is the fallback when the field has no native description."""
    _load("N1", "orders_db", [*SQL_DOCUMENTS, *SQL_SEGMENTS])
    doc = json.loads(_send("GET", EXPORT_OSSIE, "N1")[1]["content"])
    field = next(f for f in doc["datasets"][0]["fields"] if f["name"] == "big_orders")
    del field["description"]
    status, report = _send("POST", IMPORT_OSSIE, "N3", {"content": json.dumps(doc)})
    assert status == 200, report
    assert _described("N3")["big_orders"] == BIG


def test_a_field_segment_with_only_a_native_description_imports_it() -> None:
    """A field description with no COA extension description is imported."""
    plain = json.loads(json.dumps(SQL_SEGMENTS[0]))
    del plain["document"]["description"]
    _load("N1", "orders_db", [*SQL_DOCUMENTS, plain])
    doc = json.loads(_send("GET", EXPORT_OSSIE, "N1")[1]["content"])
    field = next(f for f in doc["datasets"][0]["fields"] if f["name"] == "big_orders")
    field["description"] = "Written by an Ossie editor."
    status, report = _send("POST", IMPORT_OSSIE, "N3", {"content": json.dumps(doc)})
    assert status == 200, report
    assert _described("N3")["big_orders"] == "Written by an Ossie editor."
