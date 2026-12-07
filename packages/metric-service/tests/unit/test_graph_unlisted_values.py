# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On graph, first step (lenient + report0): an unlisted entity value is recorded.

The graph route keeps answering a call whose entity parameter names an IRI outside the segment's declared
allowedValues, and logs ``evaluate_metrics_unlisted_value`` with the segment, parameter and value. A listed value
logs nothing. Replaying every served client body on the affinity demo records exactly the IRIs the clients send
that the demo does not list (the  reconcile list); strict ``not_in_enum`` waits until it is empty.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from coa_metrics.demo_catalog import LocalSources, load_demo_catalog
from structlog.testing import capture_logs

from .test_evaluate_metrics_boundaries import AFFINITY
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_segment_discovery_graph import _evaluate

pytestmark = [
    pytest.mark.unit,
    pytest.mark.usefixtures("neptune"),
]


@pytest.fixture(autouse=True)
def _affinity_catalog(neptune: Any) -> None:  # noqa: F811  (the imported fixture, requested by name)
    load_demo_catalog("N1", AFFINITY / "demo_catalog.json", LocalSources())


CONTRACT = Path(__file__).resolve().parent / "fixtures" / "client_contract"
IRI = "https://example.test/affinity/id/"
LISTED = {"segment": "appAffinity", "params": {"app": f"{IRI}app/youtube", "minScore": 0.5}}
UNLISTED = {"segment": "appAffinity", "params": {"app": f"{IRI}app/netflix", "minScore": 0.5}}


def _count(segments: list[dict[str, Any]]) -> dict[str, Any]:
    return {"entity": "household", "read": "count", "segments": segments, "segmentLogic": "AND"}


def _recorded(tmp_path: Path, call: dict[str, Any]) -> tuple[dict[str, Any], list[tuple[str, str, str]]]:
    with capture_logs() as logs:
        answer = _evaluate(tmp_path, "affinity", call)
    events = [e for e in logs if e["event"] == "evaluate_metrics_unlisted_value"]
    return answer, [(e["segment"], e["parameter"], e["value"]) for e in events]


def test_an_unlisted_iri_is_answered_and_recorded(tmp_path: Path) -> None:
    answer, recorded = _recorded(tmp_path, _count([UNLISTED]))
    assert answer["status"] == "ok" and answer["value"] == 0, answer
    assert recorded == [("appAffinity", "app", f"{IRI}app/netflix")]


def test_a_listed_iri_records_nothing(tmp_path: Path) -> None:
    answer, recorded = _recorded(tmp_path, _count([LISTED]))
    assert answer["status"] == "ok" and recorded == [], (answer, recorded)


def test_the_served_bodies_send_exactly_these_unlisted_iris(tmp_path: Path) -> None:
    """The second step's list: each is absent from the affinity demo's graph and data (status ``client_defect``)."""
    bodies = json.loads((CONTRACT / "nl_frontend.json").read_text())["bodies"]
    panel = json.loads((CONTRACT / "demo_ui.json").read_text())["bodies"]
    calls = {k: v["body"] for k, v in bodies.items()} | {k: json.loads(v) for k, v in panel.items()}
    unlisted = {}
    for name, call in sorted(calls.items()):
        (tmp_path / name).mkdir()
        _, recorded = _recorded(tmp_path / name, call)
        if recorded:
            unlisted[name] = sorted({value.removeprefix(IRI) for _, _, value in recorded})
    assert unlisted == {
        "a3-003": ["app/netflix", "genre/game_show", "genre/nature"],
        "aa-004": ["app/netflix", "app/plex"],
        "hand-2": ["genre/game_show"],
    }


def test_a_grouped_unlisted_value_is_also_recorded(tmp_path: Path) -> None:
    call = _count([LISTED])
    call["segmentGroups"] = [{"logic": "OR", "segments": [LISTED, UNLISTED]}]
    answer, events = _recorded(tmp_path, call)
    assert answer["status"] == "ok", answer
    assert events == [("appAffinity", "app", f"{IRI}app/netflix")]
