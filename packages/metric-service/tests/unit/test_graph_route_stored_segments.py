# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The graph route executes the segments the governed store holds, not the bundled ones.

EvaluateMetrics binds a graph call against the namespace's stored catalog, and the prototype compiles it from its
catalog file. Both must be the same segments: one created through governed-document ImportMetrics answers, and
an edited body is the one executed. The bundled source policy (graph, allowed predicates,
predicate policy) and measures stay as they are. These run the real prototype on the local RDFLib dataset (the demo
seam) and check what the deployed entry point is handed.
"""

from __future__ import annotations

import json
import shutil
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.compilable import MAX_GRAPH_TRIPLES
from coa_common.governed_model.sparql_text import ACCEPTED_EXAMPLE
from coa_metrics.api import evaluate_metrics

from .interchange_fixtures import dispatch
from .test_evaluate_metrics_handler import _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

REPO = Path(__file__).resolve().parents[4]
AFFINITY = REPO / "packages" / "metric-graph" / "tests" / "fixtures" / "affinity"
if not AFFINITY.exists():
    pytest.skip(f"{AFFINITY} is not in the public mirror", allow_module_level=True)
CATALOG = json.loads((AFFINITY / "demo_catalog.json").read_text())
DATA = json.loads((AFFINITY / "data.json").read_text())
SOURCE = CATALOG["source"]
SCHEMA, ID = "https://example.test/affinity/schema/", "https://example.test/affinity/id/"
NS = "N1"
IMPORT_ROUTE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"
EVALUATE_ROUTE = "/namespaces/{namespaceId}/evaluate-metrics"
YOUTUBE = ID + "app/youtube"


def _send(method: str, resource: str, body: object, env: dict[str, str]) -> tuple[int, Any]:
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": NS},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "demo-admin"}},
    }
    with (
        patch.object(
            evaluate_metrics,
            "_sources_registry",
            return_value=_Sources({SOURCE["sourceId"]: {**SOURCE, "status": "APPROVED"}}),
        ),
        patch.dict("os.environ", env),
    ):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _import(documents: list[dict[str, Any]], replace: bool = False) -> None:
    body = {"dataSourceId": SOURCE["sourceId"], "documents": documents, "loss": [], "replace": replace}
    status, answer = _send("POST", IMPORT_ROUTE, body, {})
    assert status == 200, answer


def _segment(name: str, text: str, parameters: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    document = {
        "name": name,
        "scope": {"entityId": "household"},
        "parameters": parameters or [],
        "absence": "no_row_or_edge",
        "body": {"sparql": {"languageVersion": "1.1", "memberVariable": "member", "text": text}},
    }
    return {"kind": "segment", "key": name, "document": document}


MIN_SCORE = {"name": "minScore", "type": "number", "minimum": "0", "maximum": "1", "default": "0.5", "operator": ">"}
APP = {"name": "app", "type": "entity", "entityClass": SCHEMA + "App"}


@pytest.fixture
def demo_env(tmp_path: Path) -> dict[str, str]:
    folder = tmp_path / "affinity"
    shutil.copytree(AFFINITY / "prototype", folder)
    manifest = folder / "manifest.json"
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    manifest.write_text(json.dumps({"namespaces": {NS: files}}))
    _import(CATALOG["documents"])
    return {"COA_LOCAL_DEMO": "1", "COA_DEMO_GRAPH_CATALOG": str(manifest)}


def _members(env: dict[str, str], segment: str, params: dict[str, Any] | None = None) -> list[str]:
    condition: dict[str, Any] = {"segment": segment, **({"params": params} if params else {})}
    request = {"entity": "household", "segments": [condition], "read": "members", "maxMembers": 40}
    status, answer = _send("POST", EVALUATE_ROUTE, request, env)
    assert (status, answer.get("status")) == (200, "ok"), answer
    return sorted(m["value"] for m in answer["members"])


def _households(keep: Any) -> list[str]:
    return sorted(f"{ID}hh/{h}" for h, item in DATA.items() if keep(item))


def test_a_bundled_segment_still_answers_as_before(demo_env: dict[str, str]) -> None:
    expected = _households(lambda item: Decimal(item["scores"]["app"].get("youtube", "-1")) > Decimal("0.8"))
    assert _members(demo_env, "appAffinity", {"app": YOUTUBE, "minScore": 0.8}) == expected


def test_a_stored_segment_the_bundle_does_not_have_answers_from_its_stored_body(demo_env: dict[str, str]) -> None:
    text = f"?member <{SCHEMA}appAffinity> ?a . ?a <{SCHEMA}target> <{ID}app/streamflix> ."
    _import([_segment("streamflixFan", text)])
    assert _members(demo_env, "streamflixFan") == _households(lambda item: "streamflix" in item["scores"]["app"])


def test_an_edited_body_is_the_one_executed(demo_env: dict[str, str]) -> None:
    """appAffinity re-stored with >=: households scoring exactly 0.80 now qualify (the bundle says >)."""
    text = (
        f"?member <{SCHEMA}appAffinity> ?a . ?a <{SCHEMA}target> ?app . ?a <{SCHEMA}score> ?score . "
        "FILTER (?score >= ?minScore)"
    )
    edited = _segment("appAffinity", text, [APP, {**MIN_SCORE, "operator": ">=", "operatorOverride": True}])
    _import([edited], replace=True)
    at_least = _households(lambda item: Decimal(item["scores"]["app"].get("youtube", "-1")) >= Decimal("0.8"))
    strictly = _households(lambda item: Decimal(item["scores"]["app"].get("youtube", "-1")) > Decimal("0.8"))
    assert at_least != strictly, "the fixture must tell >= from >"
    assert _members(demo_env, "appAffinity", {"app": YOUTUBE, "minScore": 0.8}) == at_least


def _recording_entry_point() -> tuple[ModuleType, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    module = ModuleType("coa_metric_graph.deployed")

    def evaluate_graph(metrics: Path, sources: Path, measures: Path, **kwargs: Any) -> dict[str, Any]:
        calls.append({"metrics": Path(metrics).read_text(), "sources": Path(sources), "measures": Path(measures)})
        return {"status": "ok", "members": [], "query": "SELECT ?member {}"}

    module.evaluate_graph = evaluate_graph  # type: ignore[attr-defined]
    return module, calls


def test_an_entity_parameter_s_allowed_values_stay_on_the_governed_side(demo_env: dict[str, str]) -> None:
    """An entity parameter's allowedValues is logged, not enforced; the prototype admits them on enums only."""
    listed = json.loads(json.dumps(CATALOG["documents"]))
    for item in listed:
        for p in item["document"].get("parameters", []):
            if p["type"] == "entity":
                p["allowedValues"] = [YOUTUBE, ID + "app/streamflix"]
    _import(listed, replace=True)
    expected = _households(lambda item: Decimal(item["scores"]["app"].get("youtube", "-1")) > Decimal("0.8"))
    assert _members(demo_env, "appAffinity", {"app": YOUTUBE, "minScore": 0.8}) == expected


MIN_APP = {**MIN_SCORE, "name": "minAppScore"}
MIN_GENRE = {**MIN_SCORE, "name": "minGenreScore"}


def test_the_accepted_example_evaluates_and_the_namespace_still_answers(demo_env: dict[str, str]) -> None:
    """The example every SPARQL refusal shows is stored, answers, and leaves the other segments answering."""
    _import([_segment("streamflixSportsFans", ACCEPTED_EXAMPLE, [MIN_APP, MIN_GENRE])])
    expected = _households(
        lambda item: (
            Decimal(item["scores"]["app"].get("streamflix", "-1")) > Decimal("0.5")
            and Decimal(item["scores"]["genre"].get("sports", "-1")) > Decimal("0.5")
        )
    )
    assert len(expected) == 8
    assert _members(demo_env, "streamflixSportsFans", {"minAppScore": 0.5, "minGenreScore": 0.5}) == expected
    test_a_bundled_segment_still_answers_as_before(demo_env)


S_PREFIX = f"PREFIX s: <{SCHEMA}>\nPREFIX app: <{ID}app/>\n"
COMPILABLE = {
    "example": (ACCEPTED_EXAMPLE, [MIN_APP, MIN_GENRE]),
    "plain-string-object": (f'?member <{SCHEMA}dma> "Metro West" .', []),
    "type-and-lists": (
        S_PREFIX + "SELECT DISTINCT ?member WHERE { ?member a s:Household ; s:appAffinity ?a , ?b .\n"
        "?a s:target app:youtube ; s:score ?score . ?b s:target app:youtube_tv . FILTER ((?score > ?minScore)) }",
        [MIN_SCORE],
    ),
    "cr-comment": (
        f"?member <{SCHEMA}appAffinity> ?a . # records\r?a <{SCHEMA}score> ?score .\rFILTER (?score > ?minScore)",
        [MIN_SCORE],
    ),
    "the-triple-limit": (
        f"?member <{SCHEMA}appAffinity> ?a .\n"  # target and score are functional: 16 triples, one row per record
        + "".join(f"?a <{SCHEMA}{'target' if i % 2 else 'score'}> ?v{i} .\n" for i in range(MAX_GRAPH_TRIPLES - 1))
        + "FILTER (?v0 > ?minScore)",
        [MIN_SCORE],
    ),
}


@pytest.mark.parametrize("name", sorted(COMPILABLE))
def test_whatever_create_admits_the_graph_engine_loads(demo_env: dict[str, str], name: str) -> None:
    """A body the governed store admits never stops the namespace's graph metrics (the real compiler)."""
    text, parameters = COMPILABLE[name]
    _import([_segment("parity", text, parameters)])
    params = {p["name"]: 0.5 for p in parameters}
    _members(demo_env, "parity", params)
    test_a_bundled_segment_still_answers_as_before(demo_env)
