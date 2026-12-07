# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The console's graph metric body is admitted by the real routes and then answered.

tests/unit/fixtures/graph-segment-create-body.json holds the exact body the web form builds (pinned there by
graph-metric-documents.test.ts). Clients first: the server must take what the client sends, before either changes.
"""

from __future__ import annotations

import json
import shutil
from decimal import Decimal
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_control_plane_server.models.import_metrics_request_content import (  # type: ignore[import-untyped]
    ImportMetricsRequestContent,
)
from coa_metrics.api import evaluate_metrics

from .interchange_fixtures import dispatch
from .test_evaluate_metrics_handler import _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

REPO = Path(__file__).resolve().parents[4]
BODY = json.loads((REPO / "tests" / "unit" / "fixtures" / "graph-segment-create-body.json").read_text())["body"]
AFFINITY = REPO / "packages" / "metric-graph" / "tests" / "fixtures" / "affinity"
if not AFFINITY.exists():
    pytest.skip(f"{AFFINITY} is not in the public mirror", allow_module_level=True)
SOURCE = json.loads((AFFINITY / "demo_catalog.json").read_text())["source"]
DATA = json.loads((AFFINITY / "data.json").read_text())


def _send(method: str, resource: str, body: object, env: dict[str, str] | None = None) -> tuple[int, Any]:
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": "N1"},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "console-user"}},
    }
    with (
        patch.object(
            evaluate_metrics,
            "_sources_registry",
            return_value=_Sources({SOURCE["sourceId"]: {**SOURCE, "status": "APPROVED"}}),
        ),
        patch.dict("os.environ", env or {}),
    ):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def test_the_console_body_is_the_smithy_shape() -> None:
    ImportMetricsRequestContent.model_validate({"documentFormat": "governed-documents", **(BODY)})


def test_the_console_body_validates_then_imports() -> None:
    assert _send(
        "POST", "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents&dryRun=true", BODY
    ) == (200, {"valid": True})
    assert _send("POST", "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents", BODY) == (
        200,
        {"imported": 3, "refused": []},
    )


def test_the_created_graph_metric_is_answered_on_the_graph_route(tmp_path: Path) -> None:
    folder = tmp_path / "affinity"
    shutil.copytree(AFFINITY / "prototype", folder)
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    (folder / "manifest.json").write_text(json.dumps({"namespaces": {"N1": files}}))
    assert _send("POST", "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents", BODY)[0] == 200
    request = {
        "entity": "household",
        "segments": [{"segment": "streamflixFan", "params": {"minScore": 0.5}}],
        "read": "members",
        "maxMembers": 40,
    }
    env = {"COA_LOCAL_DEMO": "1", "COA_DEMO_GRAPH_CATALOG": str(folder / "manifest.json")}
    status, answer = _send("POST", "/namespaces/{namespaceId}/evaluate-metrics", request, env)
    if find_spec("coa_metric_graph") is None:  # without the demo seam the graph source is refused and nothing runs
        refusal = (status, answer.get("status"), answer.get("code"), answer.get("answerExecutions"))
        assert refusal == (200, "refused", "unsupported_kind", 0), answer
        return
    assert (status, answer.get("status")) == (200, "ok"), answer
    expected = sorted(
        f"https://example.test/affinity/id/hh/{h}"
        for h, item in DATA.items()
        if Decimal(item["scores"]["app"].get("streamflix", "-1")) > Decimal("0.5")
    )
    assert sorted(m["value"] for m in answer["members"]) == expected
