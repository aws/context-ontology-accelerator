# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A multi-value filter is served by default, because both engines take the Smithy seam form.

`equals` with several values means ANY of them and `notEquals` NONE of them. The SQL route answers on the affinity
data in an in-memory SQL engine, checked against an oracle computed from ``data.json`` (a household has one DMA).
The graph route hands its runtime the Smithy form. ``COA_SMITHY_FILTER_SEAM=off`` still refuses them.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics
from coa_metrics.api import filters as filter_rules
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_boundaries import DATA, ID, _sql_catalog, _SqliteExecutor
from .test_evaluate_metrics_filters import _graph_members_with_fields
from .test_evaluate_metrics_handler import PG_ITEM, ROUTE, _Sources
from .test_evaluate_metrics_segment_logic import _graph
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

DMAS = ["Lakeside", "Metro East"]
YOUTUBE = {"segment": "appAffinity", "params": {"app": f"{ID}app/youtube", "minScore": 0.5}}


def _oracle(operator: str) -> int:
    """Households whose YouTube score is above 0.5 and whose DMA is (equals) or is not (notEquals) listed."""
    scored = [h for h in DATA.values() if Decimal(h["scores"]["app"].get("youtube", "-1")) > Decimal("0.5")]
    return sum(1 for h in scored if (h["dma"] in DMAS) is (operator == "equals"))


def _sql(call: dict[str, Any]) -> tuple[dict[str, Any], _SqliteExecutor]:
    _sql_catalog(dma_filterable=True)
    executor = _SqliteExecutor()
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": json.dumps(call)}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        return json.loads(evaluate_metrics.handler(event, None)["body"]), executor


def _call(operator: str) -> dict[str, Any]:
    dma = {"dimension": "households.dma", "operator": operator, "values": DMAS}
    return {"entity": "household", "segments": [YOUTUBE], "read": "count", "filters": [dma]}


@pytest.mark.parametrize("operator", ["equals", "notEquals"])
def test_by_default_the_sql_route_answers_a_multi_value_filter(operator: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(filter_rules.SMITHY_SEAM_FLAG, raising=False)
    body, executor = _sql(_call(operator))
    assert (body["status"], body.get("value"), len(executor.statements)) == ("ok", _oracle(operator), 1), body
    assert 0 < _oracle(operator) < 40


@pytest.mark.parametrize("operator", ["equals", "notEquals"])
def test_with_the_switch_off_the_sql_route_refuses_it_with_nothing_run(
    operator: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(filter_rules.SMITHY_SEAM_FLAG, "off")
    body, executor = _sql(_call(operator))
    assert (body["status"], body["code"], body["answerExecutions"], executor.statements) == (
        "refused",
        "unsupported_feature",
        0,
        [],
    )


def test_by_default_the_graph_route_hands_its_runtime_the_smithy_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(filter_rules.SMITHY_SEAM_FLAG, raising=False)
    _graph_members_with_fields()
    ages = {"dimension": "members.age", "operator": "equals", "values": [2, 3]}
    call = {"entity": "member", "segments": [{"segment": "soccer_demographic"}], "metrics": ["member_count"]}
    body, runtime = _graph(tmp_path, {**call, "filters": [ages]})
    assert body["status"] == "ok" and [r["filters"] for r in runtime.requests] == [[ages]], body
