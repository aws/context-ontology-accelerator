# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""At the EvaluateMetrics handler, segmentGroups is judged by the shared validator, never the generated
model, and each route (SQL, graph) serves it only once its compiler does (the graph route now does)."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from coa_common.governed_model.entities import RdfIriIdentity
from coa_metrics.api import evaluate_metrics

from .refusal_words import ANY_REASON

pytestmark = pytest.mark.unit

A = {"segment": "credit_at_least", "params": {"floor": 5}, "expectedRevision": 3}
NOT_C = {"segment": "credit_at_least", "params": {"floor": 9}, "polarity": "exclude", "expectedRevision": 1}
GROUPED = {
    "entity": "customer",
    "metrics": ["revenue"],
    "segments": [NOT_C],
    "segmentGroups": [{"logic": "OR", "segments": [A, {**A, "polarity": "include"}]}],
}


def test_both_routes_serve_groups_now_that_their_compilers_do() -> None:
    """The SQL compiler and the graph compiler both serve groups."""
    assert evaluate_metrics.SQL_SERVES_SEGMENT_GROUPS is True
    assert evaluate_metrics.GRAPH_SERVES_SEGMENT_GROUPS is True
    assert evaluate_metrics._shape_refusal(GROUPED, serves_groups=True) is None


def test_with_neither_route_serving_groups_a_grouped_shape_is_refused() -> None:
    with (
        patch.object(evaluate_metrics, "SQL_SERVES_SEGMENT_GROUPS", False),
        patch.object(evaluate_metrics, "GRAPH_SERVES_SEGMENT_GROUPS", False),
    ):
        assert evaluate_metrics._shape_refusal(GROUPED) == {
            "status": "refused",
            "code": "unsupported_feature",
            "message": ANY_REASON,
            "answerExecutions": 0,
        }


def test_the_generated_model_never_judges_segment_groups() -> None:
    assert "segmentGroups" not in evaluate_metrics._schema_view(GROUPED)


def test_a_served_route_passes_the_grouped_shape_without_handler_members() -> None:
    assert evaluate_metrics._shape_refusal(GROUPED, serves_groups=True) is None


def test_the_seam_spells_a_group_s_segments_as_it_spells_the_call_s() -> None:
    seam = evaluate_metrics._seam_request(GROUPED)
    assert seam["segments"] == [{"segment": "credit_at_least", "params": {"floor": 9}, "polarity": "exclude"}]
    assert seam["segmentGroups"] == [
        {"logic": "OR", "segments": [{"segment": "credit_at_least", "params": {"floor": 5}}] * 2}
    ]


def test_step_one_judges_groups_against_the_target_route_s_flag() -> None:
    """A route with its flag off refuses groups, an empty group too; the empty-list rule holds only where served."""
    empty = {**GROUPED, "segmentGroups": []}
    assert evaluate_metrics._shape_refusal(empty, serves_groups=False)["code"] == "unsupported_feature"
    assert evaluate_metrics._shape_refusal(empty, serves_groups=True)["code"] == "unsupported_composition"
    graph_files = object()
    with (
        patch.object(evaluate_metrics, "GRAPH_SERVES_SEGMENT_GROUPS", True),
        patch.object(evaluate_metrics, "SQL_SERVES_SEGMENT_GROUPS", False),
    ):
        assert evaluate_metrics._route_serves_groups(None, "N1", GROUPED, graph_files) is True
        assert evaluate_metrics._route_serves_groups(_SqlOnly(), "N1", GROUPED, None) is False
    with (
        patch.object(evaluate_metrics, "SQL_SERVES_SEGMENT_GROUPS", True),
        patch.object(evaluate_metrics, "GRAPH_SERVES_SEGMENT_GROUPS", False),
    ):
        assert evaluate_metrics._route_serves_groups(None, "N1", GROUPED, graph_files) is False
        assert evaluate_metrics._route_serves_groups(_SqlOnly(), "N1", GROUPED, None) is True


class _SqlOnly:
    """A namespace catalog whose entities are all SQL keyed (none is an RDF IRI entity)."""

    def entities(self, namespace: str) -> list[object]:
        return []


def test_a_sql_entity_keeps_r0_while_only_the_graph_route_serves_groups() -> None:
    from .test_evaluate_metrics_request_matrix import _namespace
    from .test_evaluate_metrics_segment_logic import _sql
    from .test_governed_store import FakeNeptune

    fake = FakeNeptune()
    with (
        patch("coa_metrics.neptune_client._sparql_query", fake.query),
        patch("coa_metrics.neptune_client._sparql_update", fake.update),
        patch.object(evaluate_metrics, "GRAPH_SERVES_SEGMENT_GROUPS", True),
        patch.object(evaluate_metrics, "SQL_SERVES_SEGMENT_GROUPS", False),  # the SQL route serves them now
    ):
        _namespace()
        call = {"entity": "customer", "metrics": ["revenue"], "segments": [A], "segmentGroups": []}
        status, body, _, seen = _sql(call)
    assert (status, body["status"], body["code"], seen) == (200, "refused", "unsupported_feature", [])


GRAPH_CLASS = "https://example.test/affinity/schema/Housemate"


class _Catalog:
    """A namespace catalog fake: entities and datasets only, as the router reads them."""

    def __init__(self, entities: list[SimpleNamespace], datasets: list[SimpleNamespace]) -> None:
        self._entities, self._datasets = entities, datasets

    def entities(self, namespace: str) -> list[SimpleNamespace]:
        return self._entities

    def datasets(self, namespace: str) -> list[SimpleNamespace]:
        return self._datasets


RDF = SimpleNamespace(name="housemate", entity_id="E1", identity=RdfIriIdentity(GRAPH_CLASS, "member"))
SQL_TWIN = SimpleNamespace(name="housemate", entity_id="E2", identity=SimpleNamespace(dataset="housemates"))
GRAPH_DATASET = SimpleNamespace(source=SimpleNamespace(graph_class=GRAPH_CLASS, data_source_id="affinity_graph"))


@pytest.mark.parametrize(
    ("catalog", "in_lambda", "graph_route"),
    [
        (_Catalog([RDF], [GRAPH_DATASET]), True, True),
        (_Catalog([RDF], []), True, False),
        (_Catalog([RDF], [GRAPH_DATASET]), False, False),
        (_Catalog([RDF, SQL_TWIN], [GRAPH_DATASET]), True, False),
    ],
    ids=["registered-graph-route", "rdf-without-graph-dataset", "rdf-outside-a-lambda", "name-shared-with-sql"],
)
def test_i1_the_groups_flag_follows_the_router_s_own_route(
    catalog: _Catalog, in_lambda: bool, graph_route: bool
) -> None:
    """Step 1 reads the route through the router's lookup, so they cannot disagree."""
    env = {"AWS_LAMBDA_FUNCTION_NAME": "metric-api"} if in_lambda else {}
    request = {**GROUPED, "entity": "housemate"}
    with (
        patch.dict("os.environ", env, clear=False),
        patch.object(evaluate_metrics, "GRAPH_SERVES_SEGMENT_GROUPS", True),
        patch.object(evaluate_metrics, "SQL_SERVES_SEGMENT_GROUPS", False),
    ):
        if not in_lambda:
            os.environ.pop("AWS_LAMBDA_FUNCTION_NAME", None)
        assert evaluate_metrics._route_serves_groups(catalog, "N1", request, None) is graph_route
        source = evaluate_metrics._registered_graph_source(catalog, "N1", request)
        assert (source is not None) is graph_route


class _Counting(_Catalog):
    def __init__(self) -> None:
        super().__init__([RDF], [GRAPH_DATASET])
        self.dataset_reads = 0

    def datasets(self, namespace: str) -> list[SimpleNamespace]:
        self.dataset_reads += 1
        return super().datasets(namespace)


def test_i1_nit_no_route_lookup_while_neither_route_serves_groups() -> None:
    """With both flags off, step 1 reads no datasets() before the shape check."""
    catalog = _Counting()
    with (  # D874G-1: both compilers now serve groups, so "neither route serves" is pinned, not assumed
        patch.dict("os.environ", {"AWS_LAMBDA_FUNCTION_NAME": "metric-api"}, clear=False),
        patch.object(evaluate_metrics, "SQL_SERVES_SEGMENT_GROUPS", False),
        patch.object(evaluate_metrics, "GRAPH_SERVES_SEGMENT_GROUPS", False),
    ):
        assert evaluate_metrics._route_serves_groups(catalog, "N1", {**GROUPED, "entity": "housemate"}, None) is False
        assert catalog.dataset_reads == 0
        with patch.object(evaluate_metrics, "GRAPH_SERVES_SEGMENT_GROUPS", True):
            assert evaluate_metrics._route_serves_groups(catalog, "N1", {**GROUPED, "entity": "housemate"}, None)
        assert catalog.dataset_reads == 1
