# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Missing label reads must not make an ambiguous graph term appear unique."""

from __future__ import annotations

import copy

import pytest

from .graph_tier1_fakes import CATALOG_BODY, FakeEndpoint, Route
from .test_graph_tier1_route import _Harness

pytestmark = pytest.mark.unit


class _PartialEndpoint(FakeEndpoint):
    def __init__(self, brand_result: str, *, empty_typed_class: bool = False) -> None:
        super().__init__()
        self.brand_result = brand_result
        self.empty_typed_class = empty_typed_class

    async def query(self, sparql: str, *, max_results: int = 1000) -> list[dict[str, str]]:
        self.queries.append((sparql, max_results))
        if self.empty_typed_class and "?member" not in sparql:
            return []
        slot = "brand" if "?brand" in sparql else "app"
        row = {slot: f"https://example.test/{slot}/1", "label": "Orange"}
        if slot == "brand" and self.brand_result == "timeout":
            raise TimeoutError
        if slot == "brand" and self.brand_result == "capped":
            if "OFFSET" in sparql:
                raise TimeoutError
            return [{slot: f"https://example.test/{slot}/{n}", "label": "Blue"} for n in range(max_results)]
        return [row]


@pytest.mark.parametrize(
    ("brand_result", "same_class", "term", "answers"),
    [
        ("complete", False, "Orange", False),
        ("timeout", False, "Orange", False),
        ("capped", False, "Orange", False),
        ("timeout", False, "Orange app", True),
        ("timeout", True, "Orange app", False),
        ("timeout", True, "Orange app affinity", True),
    ],
)
async def test_missing_competing_segment_keeps_the_value_ambiguous(
    brand_result: str, same_class: bool, term: str, answers: bool
) -> None:
    catalog = copy.deepcopy(CATALOG_BODY)
    app, brand = catalog["segments"][:2]
    catalog["segments"] = [app, brand]
    if same_class:
        brand["parameters"][0]["entityClass"] = app["parameters"][0]["entityClass"]
    route = Route(catalog=catalog)
    # With a shared typed class, only the per-segment pattern fallback can fail separately.
    endpoint = _PartialEndpoint(brand_result, empty_typed_class=same_class)
    harness = _Harness(route, endpoint=endpoint)
    question = f"how many households have {term} above 0.8?"
    await harness.resolve(question)
    calls = route.posted()
    assert len(calls) == int(answers)
    if answers:
        assert calls[0]["entity"] == "household"
        assert calls[0]["segments"] == [
            {"segment": "appAffinity", "params": {"app": "https://example.test/app/1", "minScore": 0.8}}
        ]
    reads = list(endpoint.queries)
    typed = [query for query, _ in reads if "?member" not in query]
    patterns = [query for query, _ in reads if "?member" in query]
    if brand_result == "capped":
        brand_reads = [(query, cap) for query, cap in reads if "?brand" in query]
        assert len(typed) == 3 and len(brand_reads) == 2
        initial, followup = brand_reads
        assert "OFFSET" not in initial[0] and followup[0].endswith(f"OFFSET {initial[1]}")
        assert initial[1] == followup[1]
    else:
        assert len(typed) == (1 if same_class else 2)
    assert len(patterns) == (2 if same_class else 0)
    await harness.resolve(question, tierOverride=1, execute=False)
    assert endpoint.queries == reads
    assert route.posted() == calls * 2
