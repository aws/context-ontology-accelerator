# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The dev-only local API serves what the console's graph metric create needs.

Create metric lists the namespace's sources (the generated Smithy client, which sends its SDK headers), and the
graph form validates, then imports, through ImportMetrics, first with dryRun and then without it. The local API
routes the
two unified governed-document calls to the deployed handlers (metric_api_handler) and lists the sources its registry
holds, in
the ListSources shape. It stays dev-only and bound to loopback.
"""

from __future__ import annotations

import copy
import inspect
import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from coa_control_plane_server.models.list_sources_response_content import (  # type: ignore[import-untyped]
    ListSourcesResponseContent,
)

from .local_api_script import local_api
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_local_api import AFFINITY_NS, NAMESPACE, ORIGIN, _request, tv_and_affinity  # noqa: F401

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[4]
CONSOLE_BODY = json.loads((REPO / "tests" / "unit" / "fixtures" / "graph-segment-create-body.json").read_text())["body"]
SDK_HEADERS = "authorization, content-type, x-amz-user-agent, amz-sdk-invocation-id, amz-sdk-request"


def test_the_namespace_s_sources_are_listed_in_the_list_sources_shape(tv_and_affinity: str) -> None:  # noqa: F811
    status, _, body = _request(f"{tv_and_affinity}/namespaces/{AFFINITY_NS}/sources?sourceType=DATABASE")
    assert status == 200, body
    ListSourcesResponseContent.model_validate(body)
    (item,) = body["items"]
    assert (item["sourceId"], item["sourceSubType"], item["sourceType"], item["status"], item["namespaceId"]) == (
        "affinity_graph",
        "RDF_SPARQL",
        "DATABASE",
        "APPROVED",
        AFFINITY_NS,
    )
    status, _, tv = _request(f"{tv_and_affinity}/namespaces/{NAMESPACE}/sources")
    assert status == 200 and "affinity_graph" not in json.dumps(tv)


def test_the_smithy_client_s_preflight_is_allowed(tv_and_affinity: str) -> None:  # noqa: F811
    request = urllib.request.Request(
        f"{tv_and_affinity}/namespaces/{AFFINITY_NS}/sources",
        method="OPTIONS",
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": SDK_HEADERS,
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        allowed = {h.strip().lower() for h in response.headers["Access-Control-Allow-Headers"].split(",")}
        assert response.status == 204 and response.headers["Access-Control-Allow-Origin"] == ORIGIN
    assert {h.strip() for h in SDK_HEADERS.split(",")} <= allowed


def test_the_console_body_validates_then_imports_through_the_deployed_handlers(tv_and_affinity: str) -> None:  # noqa: F811
    base = f"{tv_and_affinity}/namespaces/{AFFINITY_NS}/import-metrics"
    documents = [d for d in CONSOLE_BODY["documents"] if d["kind"] == "segment"]  # the demo has the household entity
    body = {**CONSOLE_BODY, "documentFormat": "governed-documents", "documents": documents}
    assert _request(base, "POST", {**body, "dryRun": True})[::2] == (
        200,
        {"documentFormat": "governed-documents", "result": {"validation": {"valid": True}}},
    )
    assert _request(base, "POST", body)[::2] == (
        200,
        {"documentFormat": "governed-documents", "result": {"governedDocuments": {"imported": 1, "refused": []}}},
    )
    status, _, catalog = _request(f"{tv_and_affinity}/namespaces/{AFFINITY_NS}/evaluate-metrics/catalog")
    assert status == 200 and "streamflixFan" in {s["name"] for s in catalog["segments"]}


def test_a_refused_body_is_answered_with_the_shared_code(tv_and_affinity: str) -> None:  # noqa: F811
    bad: dict[str, Any] = copy.deepcopy({**CONSOLE_BODY, "documents": [d for d in CONSOLE_BODY["documents"]
                                                                       if d["kind"] == "segment"]})  # fmt: skip
    bad["documents"][0]["document"]["body"]["sparql"]["text"] = "SELECT ?member WHERE { ?member ?p ?o }"
    status, _, output = _request(
        f"{tv_and_affinity}/namespaces/{AFFINITY_NS}/import-metrics",
        "POST",
        {**bad, "documentFormat": "governed-documents", "dryRun": True},
    )
    answer = output.get("result", {}).get("validation", {})
    assert status == 200 and answer["valid"] is False and answer["code"] and answer["message"], answer


def test_the_local_api_binds_127_0_0_1_by_default_and_its_socket_is_loopback(tmp_path: Path) -> None:
    """The local API keeps its listener dev-only: the default bind is 127.0.0.1 and the built socket is that address."""

    assert inspect.signature(local_api.build_server).parameters["host"].default == "127.0.0.1"
    httpd = local_api.build_server(port=0, origin=ORIGIN, namespace=NAMESPACE)
    try:
        assert httpd.server_address[0] == "127.0.0.1"
        assert httpd.socket.getsockname()[0] == "127.0.0.1"
    finally:
        httpd.server_close()
        local_api.uninstall()
