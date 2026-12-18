# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The descriptive member view lists the outgoing member anchors; a member reached only as an object adds none.

The view (``?member ?predicate ?object . FILTER (?predicate IN (...))``) names members by the predicates they are the
subject of, so a metric that reaches ?member only as an object cannot appear in it. A mixed catalog's view lists
exactly the outgoing anchors. A catalog with no outgoing anchor (no metric, or every metric inbound) keeps its view
unchecked beyond its shape. The view is validated, retained and exported; no read answers or scopes from it.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from coa_metric_graph.metadata import validate_metadata
from coa_metric_graph.models import AdmissionError

pytestmark = pytest.mark.unit

GRAPH = "https://example.test/graph/primary"
S = "https://example.test/schema/"


def _var(name: str) -> SimpleNamespace:
    return SimpleNamespace(kind="variable", value=name)


def _metric(*triples: tuple[str, str, str]) -> SimpleNamespace:
    body = [
        SimpleNamespace(subject=_var(s), predicate=SimpleNamespace(value=S + p), object=_var(o)) for s, p, o in triples
    ]
    return SimpleNamespace(member="member", body=SimpleNamespace(triples=tuple(body)))


OUTGOING = _metric(("member", "affinity", "a"))
INBOUND = _metric(("order", "customer", "member"))


def _view(*predicates: str, graph: str = GRAPH) -> str:
    listed = ", ".join(f"<{S}{p}>" for p in predicates)
    pattern = f"?member ?predicate ?object . FILTER (?predicate IN ({listed}))"
    return f"SELECT DISTINCT ?member WHERE {{ GRAPH <{graph}> {{ {pattern} }} }}"


def test_a_mixed_catalog_s_view_lists_exactly_its_outgoing_anchors() -> None:
    validate_metadata(_view("affinity"), (OUTGOING, INBOUND), GRAPH)  # type: ignore[arg-type]
    for listed in (("affinity", "customer"), ("customer",)):
        with pytest.raises(AdmissionError, match="anchors do not match"):
            validate_metadata(_view(*listed), (OUTGOING, INBOUND), GRAPH)  # type: ignore[arg-type]


@pytest.mark.parametrize("metrics", [(), (INBOUND,)], ids=["no-metrics", "all-inbound"])
def test_without_an_outgoing_anchor_the_view_is_checked_only_for_its_shape(metrics: tuple[object, ...]) -> None:
    validate_metadata(_view("customer"), metrics, GRAPH)  # type: ignore[arg-type]
    with pytest.raises(AdmissionError, match="different dataset or graph"):
        validate_metadata(_view("customer", graph="urn:wrong"), metrics, GRAPH)  # type: ignore[arg-type]
