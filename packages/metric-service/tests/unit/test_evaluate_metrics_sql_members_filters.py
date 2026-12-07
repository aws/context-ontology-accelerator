# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A SQL members read that carries filters is compiled by tier1's compile_members.

Filter-only members reads (filters on the entity's own dimensions) and members reads with segments AND filters are
answered on the SQL route from the same compiled read as their count, in one execution, bounded by maxMembers.
The oracle is plain Python over the affinity data, and every members answer has as many members as its count.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_boundaries import DATA, ID, _SqliteExecutor
from .test_evaluate_metrics_handler import PG_ITEM, ROUTE, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


def _catalog() -> None:
    """The affinity data on SQL, with households.dma a declared dimension of the household entity."""
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]))
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    households = [
        {"name": "household_id", "datatype": "string"},
        {"name": "dma", "datatype": "string", "dimension": True, "filterable": True},
    ]
    source = {"dataSourceId": "S1", "table": "households"}
    catalog.create_dataset(
        "N1", {"name": "households", "source": source, "primaryKey": ["household_id"], "fields": households}
    )
    scores = [
        {"name": "household_id", "datatype": "string"},
        {"name": "kind", "datatype": "string"},
        {"name": "target", "datatype": "string"},
        {"name": "score", "datatype": "decimal"},
    ]
    key = ["household_id", "kind", "target"]
    catalog.create_dataset(
        "N1",
        {"name": "scores", "source": {"dataSourceId": "S1", "table": "scores"}, "primaryKey": key, "fields": scores},
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "scores_to_households",
            "from": "scores",
            "to": "households",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["household_id"],
            "toColumns": ["household_id"],
        },
    )
    identity = {"kind": "SQL_KEY", "dataset": "households", "key": ["household_id"]}
    catalog.create_entity("N1", {"name": "household", "identity": identity, "dimensions": ["households.dma"]})
    targets = sorted({f"{ID}app/{t}" for h in DATA.values() for t in h["scores"].get("app", {})})
    catalog.create_segment(
        "N1",
        {
            "name": "appAffinity",
            "scope": {"dataset": "scores"},
            "parameters": [
                {"name": "app", "type": "enum", "allowedValues": targets, "operator": "="},
                {"name": "minScore", "type": "number", "minimum": "0", "maximum": "1", "operator": ">"},
                {"name": "kind", "type": "enum", "allowedValues": ["app"], "default": "app", "operator": "="},
            ],
            "absence": "no_row_or_edge",
            "body": {"sqlText": "kind = :kind AND target = :app AND score > :minScore"},
        },
    )


def _handle(call: dict[str, Any], executor: _SqliteExecutor | None = None) -> tuple[dict[str, Any], _SqliteExecutor]:
    executor = executor or _SqliteExecutor()
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(call)}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        response = evaluate_metrics.handler(event, None)
    assert response["statusCode"] == 200, response
    return json.loads(response["body"]), executor


def _expected(dma: str, app: str | None = None, threshold: str = "0.5") -> list[str]:
    def selected(row: dict[str, Any]) -> bool:
        score = row["scores"].get("app", {}).get(app) if app else None
        return row["dma"] == dma and (app is None or (score is not None and Decimal(score) > Decimal(threshold)))

    return sorted(f"{ID}hh/{h}" for h, row in DATA.items() if selected(row))


DMA = {"dimension": "households.dma", "operator": "equals", "values": ["Lakeside"]}
YOUTUBE = {"segment": "appAffinity", "params": {"app": f"{ID}app/youtube", "minScore": 0.5}}


@pytest.mark.parametrize(
    ("segments", "app"), [([], None), ([YOUTUBE], "youtube")], ids=["filter-only", "segment-and-filter"]
)
def test_a_members_read_with_filters_is_answered_from_the_compiled_read(segments: list[Any], app: str | None) -> None:
    _catalog()
    call = {"entity": "household", "segments": segments, "filters": [DMA], "read": "members", "maxMembers": 40}
    body, executor = _handle(call)
    expected = _expected("Lakeside", app)
    assert (body["status"], [m["value"] for m in body.get("members", [])]) == ("ok", expected), body
    assert body["answerExecutions"] == 1 and len(executor.statements) == 1 and expected
    count, _ = _handle({**{k: v for k, v in call.items() if k not in ("read", "maxMembers")}, "read": "count"})
    assert count["value"] == len(expected), count


def test_a_filtered_members_read_beyond_max_members_is_row_limit() -> None:
    _catalog()
    expected = _expected("Lakeside")
    body, _ = _handle({"entity": "household", "filters": [DMA], "read": "members", "maxMembers": len(expected) - 1})
    assert (body["status"], body["code"], body["answerExecutions"]) == ("refused", "row_limit", 1), body


@pytest.mark.parametrize("bound", [1, 2])
def test_a_null_key_does_not_consume_the_overflow_row(bound: int) -> None:
    _catalog()
    executor = _SqliteExecutor()
    executor.db.execute("DELETE FROM households")
    executor.db.executemany("INSERT INTO households VALUES (?, 'Lakeside')", [(None,), ("A",), ("B",)])
    call = {"entity": "household", "filters": [DMA], "read": "members", "maxMembers": bound}
    body, _ = _handle(call, executor)
    if bound == 1:
        assert (body["status"], body.get("code")) == ("refused", "row_limit"), body
    else:
        assert [member["value"] for member in body["members"]] == ["A", "B"]
    assert body["answerExecutions"] == len(executor.statements) == 1
