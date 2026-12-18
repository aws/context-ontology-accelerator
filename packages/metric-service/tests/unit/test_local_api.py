# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The dev-only local API: metric-service handlers on 127.0.0.1 for the COA web app, E3 in memory."""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from coa_metrics.api import metric_api_handler

from .local_api_script import local_api
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = pytest.mark.unit

TV_DEMO = Path(__file__).resolve().parent / "fixtures" / "tv_demo"
ORIGIN = "http://localhost:5173"
NAMESPACE = "7c6f0e5a-0000-4000-8000-000000000001"


@pytest.fixture
def server(tmp_path: Path) -> Iterator[str]:
    manifest = tmp_path / "demo.json"
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    manifest.write_text(json.dumps({"namespaces": {NAMESPACE: {k: str(TV_DEMO / v) for k, v in files.items()}}}))
    httpd = local_api.build_server(
        port=0, origin=ORIGIN, namespace=NAMESPACE, demo_manifest=manifest, demo_catalog=TV_DEMO / "demo_catalog.json"
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        local_api.uninstall()


def _request(url: str, method: str = "GET", body: object = None) -> tuple[int, dict[str, str], Any]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        url, data=data, method=method, headers={"Origin": ORIGIN, "Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            text = response.read().decode()
            return response.status, dict(response.headers), json.loads(text) if text else None
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), json.loads(err.read().decode() or "null")


def test_the_web_app_can_evaluate_the_tv_demo_through_the_local_api(server: str) -> None:
    item = json.loads((TV_DEMO / "EXPECTED.json").read_text())["calls"][0]
    status, headers, body = _request(f"{server}/namespaces/{NAMESPACE}/evaluate-metrics", "POST", item["call"])
    assert status == 200 and headers.get("Access-Control-Allow-Origin") == ORIGIN
    assert (body["status"], body["value"], body["answerExecutions"]) == ("ok", 4, 1) and body["query"]


def test_the_local_api_compiles_a_call_to_the_sparql_it_evaluates(server: str) -> None:
    item = json.loads((TV_DEMO / "EXPECTED.json").read_text())["calls"][0]
    _, _, answered = _request(f"{server}/namespaces/{NAMESPACE}/evaluate-metrics", "POST", item["call"])
    status, _, compiled = _request(f"{server}/namespaces/{NAMESPACE}/evaluate-metrics/compile", "POST", item["call"])
    assert status == 200
    assert compiled == {"status": "ok", "language": "SPARQL", "query": answered["query"]}


def test_a_cors_preflight_from_the_web_app_is_allowed(server: str) -> None:
    status, headers, _ = _request(f"{server}/namespaces/{NAMESPACE}/evaluate-metrics", "OPTIONS")
    assert status == 204
    assert headers.get("Access-Control-Allow-Origin") == ORIGIN
    assert "POST" in headers.get("Access-Control-Allow-Methods", "")


def test_the_panel_discovers_typed_parameters_and_presets_from_the_governed_store(server: str) -> None:
    status, _, body = _request(f"{server}/namespaces/{NAMESPACE}/evaluate-metrics/catalog")
    assert status == 200
    assert [e["name"] for e in body["entities"]] == ["housemate"]
    segment = next(s for s in body["segments"] if s["name"] == "watched_genre")
    assert {p["name"] for p in segment["parameters"]} == {"genre", "minMinutes"}
    assert segment["presets"] == {"heavy viewers": {"minMinutes": "120"}}
    assert {"total_minutes", "avg_minutes"} <= {m["name"] for m in body["metrics"]}


def test_an_unknown_route_is_a_json_404(server: str) -> None:
    status, _, body = _request(f"{server}/nowhere")
    assert status == 404 and body["message"]


def test_the_local_api_binds_loopback_only() -> None:
    with pytest.raises(ValueError, match="loopback"):
        local_api.build_server(port=0, origin=ORIGIN, namespace=NAMESPACE, host="0.0.0.0")


def _raw(url: str, headers: dict[str, str], body: object) -> int:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return int(response.status)
    except urllib.error.HTTPError as err:
        return int(err.code)


def test_a_cross_site_request_is_refused_before_any_handler(server: str) -> None:
    metric = {"name": "intruder", "description": "x", "dataSourceId": "S1", "sourceTable": "t"}
    status = _raw(
        f"{server}/namespaces/{NAMESPACE}/metrics",
        {"Origin": "http://evil.example", "Content-Type": "text/plain"},
        metric,
    )
    assert status == 403


def test_a_non_loopback_host_is_refused(server: str) -> None:
    port = server.rsplit(":", 1)[1]
    status = _raw(
        f"{server}/namespaces/{NAMESPACE}/evaluate-metrics",
        {"Host": f"evil.example:{port}", "Content-Type": "application/json"},
        {},
    )
    assert status == 403


SECOND = "7c6f0e5a-0000-4000-8000-000000000002"


@pytest.fixture
def two_namespaces(tmp_path: Path) -> Iterator[str]:
    """Two demo namespaces in one local API (the affinity demo next to the TV demo)."""
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    entry = {k: str(TV_DEMO / v) for k, v in files.items()}
    manifest = tmp_path / "demo.json"
    manifest.write_text(json.dumps({"namespaces": {NAMESPACE: entry, SECOND: entry}}))
    catalog = TV_DEMO / "demo_catalog.json"
    httpd = local_api.build_server(
        port=0, origin=ORIGIN, demo_manifest=manifest, demos={NAMESPACE: catalog, SECOND: catalog}
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        local_api.uninstall()


def test_two_demo_namespaces_are_served_side_by_side(two_namespaces: str) -> None:
    call = json.loads((TV_DEMO / "EXPECTED.json").read_text())["calls"][0]
    for namespace in (NAMESPACE, SECOND):
        status, _, body = _request(f"{two_namespaces}/namespaces/{namespace}/evaluate-metrics", "POST", call["call"])
        assert (status, body["status"], body["value"]) == (200, "ok", call["expected"]["value"])


def test_the_local_api_serves_list_and_get_segments(two_namespaces: str) -> None:
    status, _, listed = _request(f"{two_namespaces}/namespaces/{SECOND}/segments")
    assert status == 200 and [s["name"] for s in listed["segments"]] == ["watched_genre"]
    segment_id = listed["segments"][0]["segmentId"]
    status, _, got = _request(f"{two_namespaces}/namespaces/{SECOND}/segments/{segment_id}")
    assert status == 200 and got["segment"] == listed["segments"][0]


AFFINITY = Path(__file__).resolve().parent / "fixtures" / "affinity_demo"
AFFINITY_NS = "7c6f0e5a-0000-4000-8000-0000000000af"
AFFINITY_CALLS = json.loads((AFFINITY / "EXPECTED.json").read_text())["calls"]


@pytest.fixture
def tv_and_affinity(tmp_path: Path) -> Iterator[str]:
    """The TV demo and the affinity demo side by side."""
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    manifest = tmp_path / "demo.json"
    entries = {NAMESPACE: {k: str(TV_DEMO / v) for k, v in files.items()}}
    entries[AFFINITY_NS] = {k: str(AFFINITY / v) for k, v in files.items()}
    manifest.write_text(json.dumps({"namespaces": entries}))
    demos = {NAMESPACE: TV_DEMO / "demo_catalog.json", AFFINITY_NS: AFFINITY / "demo_catalog.json"}
    httpd = local_api.build_server(port=0, origin=ORIGIN, demo_manifest=manifest, demos=demos)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        local_api.uninstall()


def _api_call(request: dict[str, Any]) -> dict[str, Any]:
    """The demo's runtime request in the API's spelling: the entity named; segmentLogic is AND/OR as written."""
    return {"entity": "housemate", **request}


@pytest.mark.parametrize("name", sorted(AFFINITY_CALLS))
def test_the_affinity_demo_answers_every_expected_call_through_the_local_api(tv_and_affinity: str, name: str) -> None:
    item = AFFINITY_CALLS[name]
    url = f"{tv_and_affinity}/namespaces/{AFFINITY_NS}/evaluate-metrics"
    status, _, body = _request(url, "POST", _api_call(item["request"]))
    expected = {k: v for k, v in item["expected"].items() if k != "stage"}
    observed = {k: body[k] for k in expected if k in body}
    if "members" in observed:  # the API returns typed members ({kind, value}); EXPECTED lists the identities
        assert {m["kind"] for m in observed["members"]} == {"RDF_IRI"}
        observed["members"] = [m["value"] for m in observed["members"]]
    assert (status, observed) == (200, expected), body


@pytest.mark.parametrize(
    "extra",
    [[f"--extra-demo={NAMESPACE}=/x"], ["--extra-demo=A=/x", "--extra-demo=A=/y"]],
    ids=["names-the-primary", "duplicate"],
)
def test_an_extra_demo_never_silently_replaces_another(tmp_path: Path, extra: list[str]) -> None:
    """n-3: one folder per namespace, refused at the command line otherwise."""
    with pytest.raises(SystemExit):
        local_api.main(["--demo-folder", str(tmp_path), "--namespace", NAMESPACE, "--scratch", str(tmp_path), *extra])


def test_discovery_returns_each_entity_s_dimensions(tv_and_affinity: str) -> None:
    """UI-IR-1 (demo-ui B-1): the panel offers group-by on a member count from these."""
    for namespace in (NAMESPACE, AFFINITY_NS):
        status, _, body = _request(f"{tv_and_affinity}/namespaces/{namespace}/evaluate-metrics/catalog")
        assert status == 200
        assert [(e["name"], e["dimensions"]) for e in body["entities"]] == [("housemate", ["housemates.dma"])]


@pytest.mark.usefixtures("neptune")
def test_the_demo_load_requires_the_declared_semantics(tmp_path: Path) -> None:
    """The service path registers a segment only with its operator and absence."""
    from coa_common.governed_model.refusals import ModelError

    undeclared = json.loads((AFFINITY / "demo_catalog.json").read_text())
    for item in undeclared["documents"]:
        item["document"].pop("absence", None)
    path = tmp_path / "demo_catalog.json"
    path.write_text(json.dumps(undeclared))
    with pytest.raises(ModelError) as raised:
        local_api.load_demo_catalog("N9", path, local_api.LocalSources())
    assert raised.value.code == "schema_validation" and "absence" in str(raised.value)


def test_discovery_shows_the_demo_segments_semantics(tv_and_affinity: str) -> None:
    """A caller sees each threshold's operator and what absence means."""
    seen = {}
    for namespace in (NAMESPACE, AFFINITY_NS):
        status, _, body = _request(f"{tv_and_affinity}/namespaces/{namespace}/segments")
        assert status == 200
        for s in body["segments"]:
            seen[s["name"]] = (
                s["absence"],
                {p["name"]: (p.get("operator"), p.get("operatorOverride")) for p in s["parameters"]},
            )
    assert seen["watched_genre"] == ("no_row_or_edge", {"genre": (None, None), "minMinutes": (">=", True)})
    assert seen["appAffinity"] == ("no_row_or_edge", {"app": (None, None), "minScore": (">", None)})


def test_a_demo_folder_may_be_flat(tmp_path: Path) -> None:
    """The repo fixtures keep the prototype files beside demo_catalog.json (no prototype/ subfolder)."""
    manifest, catalogs = local_api._demo_inputs({"N1": AFFINITY}, tmp_path)
    entry = json.loads(manifest.read_text())["namespaces"]["N1"]
    assert entry["metrics"] == str((AFFINITY / "segments.yaml").resolve())
    assert catalogs == {"N1": AFFINITY / "demo_catalog.json"}


def test_demo_namespaces_never_share_a_source_by_id() -> None:
    """The local registry keys a source by namespace and id, as main's does."""
    sources = local_api.LocalSources(frozenset({"A", "B"}))
    sources.register("A", {"sourceId": "g", "sourceSubType": "RDF_SPARQL", "graph": "https://example.test/a"})
    sources.register("B", {"sourceId": "g", "sourceSubType": "RDF_SPARQL", "graph": "https://example.test/b"})
    graphs = [asyncio.run(sources.get_source(ns, "g"))["graph"] for ns in ("A", "B")]
    assert graphs == ["https://example.test/a", "https://example.test/b"]


@pytest.mark.real_metric_grants
def test_the_local_api_s_proxied_routes_read_as_its_dev_identity_with_no_grant(
    server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proxied segment routes run the real grant code (no conftest stub) and answer, as the local API's
    own catalog read does: its events carry a dev identity, and the local API alone serves them unrestricted. No
    grant table exists locally, so without that the routes would be 503 or 403."""
    monkeypatch.delenv("RRM_TABLE_NAME", raising=False)
    status, _, body = _request(f"{server}/namespaces/{NAMESPACE}/segments")
    assert status == 200 and body["segments"]
    segment_id = body["segments"][0]["segmentId"]
    assert _request(f"{server}/namespaces/{NAMESPACE}/segments/{segment_id}")[0] == 200


@pytest.mark.real_metric_grants
def test_a_handler_event_without_identity_is_still_refused_outside_the_local_api(server: str) -> None:
    """The local API's unrestricted reading is its own; the handler itself still refuses no identity."""
    event = {
        "httpMethod": "GET",
        "resource": "/namespaces/{namespaceId}/segments",
        "pathParameters": {"namespaceId": NAMESPACE},
        "requestContext": {},
    }
    assert metric_api_handler.handler(event, None)["statusCode"] == 403


def test_the_local_api_starts_with_the_create_gate_s_real_source_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The local stand-ins have no sources table: the demo import still loads (the gate runs permissive there)."""
    monkeypatch.delenv("DATA_SOURCES_TABLE", raising=False)
    manifest = tmp_path / "demo.json"
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    manifest.write_text(json.dumps({"namespaces": {NAMESPACE: {k: str(TV_DEMO / v) for k, v in files.items()}}}))
    try:
        httpd = local_api.build_server(
            port=0,
            origin=ORIGIN,
            namespace=NAMESPACE,
            demo_manifest=manifest,
            demo_catalog=TV_DEMO / "demo_catalog.json",
        )
        httpd.server_close()
    finally:
        local_api.uninstall()


def test_failed_local_server_setup_restores_the_handler_dependencies(tmp_path: Path) -> None:
    registry = local_api.demo_catalog.evaluate_metrics._sources_registry
    grant = local_api.metric_grant.for_caller
    try:
        with pytest.raises(FileNotFoundError):
            local_api.build_server(port=0, demo_catalog=tmp_path / "missing.json")
        assert local_api.demo_catalog.evaluate_metrics._sources_registry is registry
        assert local_api.metric_grant.for_caller is grant
    finally:
        local_api.uninstall()
