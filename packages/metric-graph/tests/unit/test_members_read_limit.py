# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A members read asks the engine for at most maxMembers + 1 members, so an oversized cohort is a row_limit.

Without a LIMIT the engine builds the whole cohort, and a cohort larger than the engine's row cap answers
resource_limit, which tells the caller nothing about maxMembers.

The first tests pin the older ordered form (METRIC_GRAPH_SIMPLE_READS off); the last ones the simple form, whose limit
is the same and whose members come in no guaranteed order.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs

import pytest
from rdflib import Dataset

from coa_metric_graph import measure_members
from coa_metric_graph.deployed import evaluate_graph
from coa_metric_graph.measure_compiler import SIMPLE_SETTING
from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.neptune_executor import HttpResponse, NeptuneExecutor, without_query_hints

pytestmark = pytest.mark.unit

PROTOTYPE = Path(__file__).resolve().parents[2] / "demo" / "affinity" / "prototype"
FILES = tuple(PROTOTYPE / name for name in ("segments.yaml", "sources.json", "measures.json"))
ENDPOINT = "https://db.cluster-abc.us-west-2.neptune.amazonaws.com:8182"
YOUSTREAM = "https://example.test/affinity/id/app/youstream"


@pytest.fixture
def ordered(monkeypatch: pytest.MonkeyPatch) -> None:
    """The older ordered members form: the simple form is off."""
    monkeypatch.setenv(SIMPLE_SETTING, "false")


def _request(max_members: int) -> dict[str, object]:
    return {
        "segments": [{"segment": "appAffinity", "params": {"app": YOUSTREAM, "minScore": 0.0}}],
        "read": "members",
        "maxMembers": max_members,
    }


def _deployed(request: dict[str, object], row_cap: int) -> tuple[dict[str, object], list[str]]:
    dataset = Dataset()
    dataset.parse(PROTOTYPE / "graph.trig", format="trig")
    sent: list[str] = []

    def http(url: str, body: bytes, headers: dict[str, str], timeout: float) -> HttpResponse:
        query = parse_qs(body.decode("ascii"))["query"][0]
        sent.append(query)
        return HttpResponse(200, dataset.query(without_query_hints(query)).serialize(format="json"))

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


@pytest.mark.usefixtures("ordered")
def test_an_oversized_cohort_is_refused_row_limit_even_past_the_engine_row_cap() -> None:
    answer, sent = _deployed(_request(3), row_cap=5)
    assert (answer["status"], answer["code"]) == ("refused", "row_limit") and "members" not in answer
    assert [query.rstrip().splitlines()[-1] for query in sent] == ["ORDER BY ASC(isIRI(?member)) ?member LIMIT 4"]


@pytest.mark.usefixtures("ordered")
def test_a_cohort_within_max_members_is_complete() -> None:
    size = _cohort_size()
    answer, sent = _deployed(_request(size), row_cap=size + 1)
    assert answer["status"] == "ok"
    assert "partial" not in answer
    assert len(answer["members"]) == size  # type: ignore[arg-type]
    assert sent[-1].rstrip().endswith(f"LIMIT {size + 1}")


TAMPERS = {
    "dropped": (" LIMIT 4", ""),
    "raised": ("LIMIT 4", "LIMIT 100001"),
    "unordered": ("ORDER BY ASC(isIRI(?member)) ?member ", ""),
    "iris_first": ("ASC(isIRI(?member))", "DESC(isIRI(?member))"),
}


@pytest.mark.usefixtures("ordered")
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


def test_an_oversized_member_set_is_refused_row_limit_in_the_simple_form() -> None:
    answer, sent = _deployed(_request(3), row_cap=5)
    assert (answer["status"], answer["code"]) == ("refused", "row_limit") and "members" not in answer
    (query,) = sent
    assert query.rstrip().splitlines()[-1].endswith("} } LIMIT 4") and "ORDER BY" not in query


def test_a_member_set_within_max_members_is_complete_in_the_simple_form() -> None:
    size = _cohort_size()
    answer, sent = _deployed(_request(size), row_cap=size + 1)
    assert answer["status"] == "ok" and "partial" not in answer and len(answer["members"]) == size  # type: ignore[arg-type]
    assert sent[-1].rstrip().endswith(f"LIMIT {size + 1}")


SIMPLE_TAMPERS = {
    "dropped": (" LIMIT 4", ""),
    "raised": ("LIMIT 4", "LIMIT 100001"),
    "ordered": (" LIMIT 4", " ORDER BY ?member LIMIT 4"),
}


@pytest.mark.parametrize("name", sorted(SIMPLE_TAMPERS))
def test_the_guard_binds_the_simple_members_limit(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    render, calls = measure_members.render_simple_members, []

    def tampered(*args: object, **kwargs: object) -> str:
        query = render(*args, **kwargs)  # type: ignore[arg-type]
        calls.append(query)
        if len(calls) > 1:  # the guard's own rendering of the spec
            return query
        changed = query.replace(*SIMPLE_TAMPERS[name])
        assert changed != query
        return changed

    monkeypatch.setattr(measure_members, "render_simple_members", tampered)
    answer = execute_measure(*FILES, _request(3), anchor=True)
    assert len(calls) == 2 and (answer["status"], answer["code"]) == ("refused", "final_query_shape")


def test_a_simple_form_overflow_at_the_engine_row_cap_is_refused_row_limit_not_malformed() -> None:
    """maxMembers + 1 rows overflow the engine row cap: the answer is row_limit, never malformed_result."""
    answer, _ = _deployed(_request(5), row_cap=5)
    assert (answer["status"], answer["code"]) == ("refused", "row_limit")
