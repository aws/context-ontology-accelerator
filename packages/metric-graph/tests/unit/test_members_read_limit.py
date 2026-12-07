# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A members read asks the engine for at most maxMembers + 1 members, so an oversized cohort is a row_limit.

Without a LIMIT the engine builds the whole cohort, and a cohort larger than the engine's row cap answers
resource_limit, which tells the caller nothing about maxMembers.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from neptune_support import untimed
from rdflib import Dataset

from coa_metric_graph import measure_members
from coa_metric_graph.deployed import evaluate_graph
from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.neptune_executor import HttpResponse, NeptuneExecutor

pytestmark = pytest.mark.unit

PROTOTYPE = Path(__file__).resolve().parents[1] / "fixtures" / "affinity" / "prototype"
FILES = tuple(PROTOTYPE / name for name in ("segments.yaml", "sources.json", "measures.json"))
ENDPOINT = "https://db.cluster-abc.us-west-2.neptune.amazonaws.com:8182"
YOUTUBE = "https://example.test/affinity/id/app/youtube"


def _request(max_members: int) -> dict[str, object]:
    return {
        "segments": [{"segment": "appAffinity", "params": {"app": YOUTUBE, "minScore": 0.0}}],
        "read": "members",
        "maxMembers": max_members,
    }


def _deployed(request: dict[str, object], row_cap: int, altered: str = "") -> tuple[dict[str, object], list[str]]:
    dataset = Dataset()
    dataset.parse(PROTOTYPE / "graph.trig", format="trig")
    sent: list[str] = []

    def http(url: str, body: bytes, headers: dict[str, str], timeout: float) -> HttpResponse:
        query = untimed(parse_qs(body.decode("ascii"))["query"][0])
        sent.append(query)
        data = dataset.query(query).serialize(format="json")
        if altered:
            result = json.loads(data)
            rows = result["results"]["bindings"]
            if altered == "missing":
                del rows[-1]["member"]
            elif altered == "mixed":
                rows[1]["member"] = rows[0]["member"]
                rows[-1]["member"] = {"type": "bnode", "value": "anonymous"}
            elif altered == "marker":
                rows[-1]["member"]["type"] = {"unexpected": "metadata"}
            elif altered == "header":
                result["head"]["vars"] = ["other"]
            elif altered == "blank":
                rows[-1]["member"] = {"type": "bnode", "value": "anonymous"}
            elif altered == "duplicate":
                rows[-1]["member"] = rows[0]["member"]
            else:
                rows[-1]["invalid"]["value"] = "1"
            data = json.dumps(result).encode()
        return HttpResponse(200, data)

    executor = NeptuneExecutor(
        endpoint=ENDPOINT, region="us-west-2", row_cap=row_cap, http=http, signer=lambda u, b, h: dict(h)
    )
    return evaluate_graph(*FILES, request, executor=executor), sent


def _cohort_size() -> int:
    answer = execute_measure(*FILES, _request(100))
    assert answer["status"] == "ok"
    return len(answer["members"])  # type: ignore[arg-type]


def test_the_cohort_is_larger_than_the_row_cap_used_below() -> None:
    assert _cohort_size() > 5


@pytest.mark.parametrize("row_cap", [2, 3, 4, 5])
def test_an_oversized_cohort_is_a_row_limit_even_past_the_engine_row_cap(row_cap: int) -> None:
    answer, sent = _deployed(_request(3), row_cap=row_cap)
    assert (answer["status"], answer["code"]) == ("refused", "row_limit")
    assert [query.rstrip().splitlines()[-1] for query in sent] == ["LIMIT 4"]


@pytest.mark.parametrize("cap", [2, 3, 4])
@pytest.mark.parametrize("altered", ["blank", "duplicate", "invalid", "missing", "mixed", "marker", "header"])
def test_overflow_requires_distinct_valid_member_identities(cap: int, altered: str) -> None:
    answer, sent = _deployed(_request(3), row_cap=cap, altered=altered)
    expected = (
        ("malformed", "malformed_result")
        if altered in {"duplicate", "marker", "header"}
        else ("refused", "invalid_member")
    )
    assert (answer["status"], answer["code"]) == expected, answer
    assert len(sent) == 1


def test_a_smaller_decoder_budget_without_proven_member_overflow_is_a_resource_limit() -> None:
    bound = _cohort_size()
    answer, sent = _deployed(_request(bound), row_cap=2)
    assert (answer["status"], answer["code"]) == ("refused", "resource_limit")
    assert len(sent) == 1


def test_a_cohort_within_max_members_is_complete() -> None:
    size = _cohort_size()
    answer, sent = _deployed(_request(size), row_cap=size + 1)
    assert answer["status"] == "ok"
    assert len(answer["members"]) == size  # type: ignore[arg-type]
    assert sent[-1].rstrip().endswith(f"LIMIT {size + 1}")


TAMPERS = {"dropped": ("\nLIMIT 4", ""), "raised": ("LIMIT 4", "LIMIT 100001")}


@pytest.mark.parametrize("name", sorted(TAMPERS))
def test_the_guard_binds_the_members_limit(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    render = measure_members.render_filtered_members

    def tampered(*args: object, **kwargs: object) -> str:
        query = render(*args, **kwargs)  # type: ignore[arg-type]
        changed = query.replace(*TAMPERS[name])
        assert changed != query
        return changed

    monkeypatch.setattr(measure_members, "render_filtered_members", tampered)
    answer = execute_measure(*FILES, _request(3))
    assert (answer["status"], answer["stage"]) == ("refused", "guard")
