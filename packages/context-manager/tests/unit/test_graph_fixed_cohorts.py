# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The graph route binds a numeric-only cohort using its full governed name."""

from __future__ import annotations

import copy

import pytest

from .graph_tier1_fakes import CATALOG_BODY, Route
from .test_graph_tier1_route import _Harness

pytestmark = pytest.mark.unit


def _catalog() -> dict:
    body = copy.deepcopy(CATALOG_BODY)
    template = body["segments"][0]
    body["segments"] = []
    for name in ("comedy", "reality"):
        segment = copy.deepcopy(template)
        segment.update(name=name, segmentId=name, presets={"love": {"minScore": "0.8"}})
        segment["parameters"] = [segment["parameters"][1]]
        segment["parameters"][0]["default"] = "0.5"
        segment["body"]["sparql"]["pattern"][1]["o"] = {"iri": f"https://example.test/{name}"}
        body["segments"].append(segment)
    return body


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("how many households love reality", ("reality", 0.8)),
        ("which households are fans of comedy", ("comedy", 0.5)),
        ("how many households love drama", None),
        ("how many households love", None),
    ],
)
async def test_fixed_name_selects_its_own_threshold(question: str, expected: tuple[str, float] | None) -> None:
    route = Route(catalog=_catalog())
    harness = _Harness(route)
    await harness.resolve(question)
    if expected is None:
        assert route.posted() == []
    else:
        name, score = expected
        assert [(c["entity"], c["segments"]) for c in route.posted()] == [
            ("household", [{"segment": name, "params": {"minScore": score}}])
        ]
    assert harness.endpoint.queries == []


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("which households love reality", []),
        ("which individuals love reality", ["individual"]),
        ("which households", []),
    ],
)
async def test_named_entity_owns_the_member_selection(question: str, expected: list[str]) -> None:
    body = _catalog()
    body["entities"].append({"entityId": "individual", "name": "individual", "dimensions": []})
    for segment in body["segments"]:
        segment["scope"] = {"entityId": "individual"}
    # An unrelated cohort can also be named after the requested members.
    body["segments"][0]["name"] = "households"
    route = Route(catalog=body)
    await _Harness(route).resolve(question)
    assert [call["entity"] for call in route.posted()] == expected


@pytest.mark.parametrize(("value", "expected"), [("reality", []), ("comedy", ["comedy"])])
async def test_fixed_binding_waits_for_competing_typed_labels_in_a_cold_preview(
    value: str, expected: list[str]
) -> None:
    from .graph_tier1_fakes import FakeEndpoint

    class Labels(FakeEndpoint):
        async def query(self, sparql: str, *, max_results: int = 1000) -> list[dict[str, str]]:
            self.queries.append((sparql, max_results))
            return [{"app": "https://example.test/app/1", "label": "reality"}]

    body = _catalog()
    body["segments"].append(CATALOG_BODY["segments"][0])
    route = Route(catalog=body)
    harness = _Harness(route, endpoint=Labels())
    question = f"how many households love {value}"
    await harness.resolve(question, tierOverride=1, execute=False)
    assert route.posted() == [] and harness.endpoint.queries == []
    await harness.resolve(question)
    assert [call["segments"][0]["segment"] for call in route.posted()] == expected
    reads = list(harness.endpoint.queries)
    assert reads
    await harness.resolve(question, tierOverride=1, execute=False)
    assert harness.endpoint.queries == reads
    assert [call["segments"][0]["segment"] for call in route.posted()] == expected * 2
    assert [request.url.path.rsplit("/", 1)[-1] for request in route.requests if request.method == "POST"] == (
        ["evaluate-metrics", "compile"] if expected else []
    )


@pytest.mark.parametrize("scores", [("0.5", "0.8"), ("0.8", "0.5"), ("0.5", "0.5")])
async def test_matching_preset_spelling_is_independent_of_insertion_order(scores: tuple[str, str]) -> None:
    body = _catalog()
    body["segments"][0]["presets"] = {
        name: {"minScore": score} for name, score in zip(("LOVE", "love"), scores, strict=True)
    }
    harness = _Harness(Route(catalog=body))
    await harness.resolve("how many households love comedy")
    if scores[0] == scores[1]:
        assert harness.route.posted()[0]["segments"] == [{"segment": "comedy", "params": {"minScore": 0.5}}]
    else:
        assert harness.route.posted() == []
        assert "ambiguous" in harness.step().detail["reason"]


@pytest.mark.parametrize("cohort", ["reality", "YouTube"])
async def test_unrepresentable_wire_threshold_declines_before_dispatch(cohort: str) -> None:
    body = _catalog() if cohort == "reality" else CATALOG_BODY
    harness = _Harness(Route(catalog=body))
    await harness.resolve(f"how many households with {cohort} above 0.60000000000000001")
    assert harness.route.posted() == []
    assert "precis" in harness.step().detail["reason"]
