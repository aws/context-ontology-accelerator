# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A graph measure a caller's grant permits answers as for an unrestricted caller, though the grant hides every segment.

The graph aggregate seed holds twelve affinity-score measures and five segments. A grant naming only some of the
measures hides
every segment, so the graph runtime gets a catalog with no segments. A call on a permitted measure names no segment,
and answers 200 with the same value and query as for an unrestricted caller. It used to answer 503.

For an unrestricted caller every graph aggregate question answers its hand-computed value.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from . import h2_recorder as h2

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]


def _answers() -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    with h2.built("graph-aggregates"):
        names = sorted(set(h2._legacy_names()) | set(h2._governed_names()))
        permitted = h2.restricted_names(names)
        calls = [(q["question"], q["call"]) for q in h2.T1A["questions"] if set(q["call"]["metrics"]) <= set(permitted)]
        unrestricted = [h2._send("POST", h2.EVALUATE, call) for _, call in calls]
        with h2._caller(permitted):
            restricted = [h2._send("POST", h2.EVALUATE, call) for _, call in calls]
    return [(question, u, r) for (question, _), u, r in zip(calls, unrestricted, restricted, strict=True)]


def test_a_permitted_graph_measure_answers_as_unrestricted_when_every_segment_is_hidden() -> None:
    answers = _answers()
    assert answers, "no T1A question is on a permitted measure"
    for question, unrestricted, restricted in answers:
        assert unrestricted["status"] == 200 and unrestricted["body"]["status"] == "ok", (question, unrestricted)
        assert restricted == unrestricted, question


def test_the_grant_hides_every_segment_from_the_restricted_caller() -> None:
    """The premise of the test above, checked: with grants off the restricted catalog would still list segments."""
    with h2.built("graph-aggregates"):
        names = sorted(set(h2._legacy_names()) | set(h2._governed_names()))
        unrestricted = h2._send("GET", h2.CATALOG)
        with h2._caller(h2.restricted_names(names)):
            restricted = h2._send("GET", h2.CATALOG)
    assert unrestricted["status"] == 200 and unrestricted["body"]["segments"], unrestricted
    assert restricted["status"] == 200 and restricted["body"]["segments"] == [], restricted


def test_the_graph_aggregate_answers_are_the_hand_computed_values() -> None:
    with h2.built("graph-aggregates"):
        bodies = [(q, h2._send("POST", h2.EVALUATE, q["call"])["body"]) for q in h2.T1A["questions"]]
    for question, body in bodies:
        if body.get("code") == "unsupported_kind":
            pytest.skip("the graph prototype is not on the path (plain mode)")
        value = body["value"]["avg"] if isinstance(body["value"], dict) and "avg" in body["value"] else body["value"]
        assert Decimal(str(value)) == Decimal(question["value"]), question["question"]
