# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A NUMBER value the compilers can't read (not plain ASCII: '1_000', ' 5', a fullwidth '５') is named, not refused.

The contract has read such a value as a number, while the compilers read plain ASCII numbers only, so the default
it gives sets nothing. Clients first, the value is still accepted and stored as written; create, update and every
import answer a warning naming the parameter, the place and the value. Refusing it comes later.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common.fragment_contract import Filter, FragmentSpec, Join, JoinOn, MetricParameter
from coa_metrics.api import import_osi
from coa_metrics.api.create_metric import handler as create_handler
from coa_metrics.api.update_metric import handler as update_handler
from coa_metrics.neptune_client import MetricDefinition
from coa_metrics.source_status import PERMISSIVE_ENV

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _permissive_source_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PERMISSIVE_ENV, "true")


def _body(**extra: Any) -> dict[str, Any]:
    return {
        "name": "affinity_to",
        "description": "Members with an affinity to a topic",
        "dataSourceId": "ds-abc123",
        "sourceTable": "members",
        **extra,
    }


def _event(method: str, body: dict[str, Any], name: str | None = None) -> dict[str, Any]:
    return {
        "httpMethod": method,
        "pathParameters": {"namespaceId": "test-ns", **({"name": name} if name else {})},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"claims": {"email": "author@example.com"}}},
    }


def _stored(fragment: FragmentSpec | None = None, name: str = "affinity_to") -> MetricDefinition:
    default = FragmentSpec(
        member_key="m.id",
        joins=[Join("affinities", "a", [JoinOn("a.member_id", "m.id")], "one_to_many")],
        filters=[Filter("a.topic_id", "eq", param="topic")],
        parameters=[MetricParameter("topic", "entity")],
        dimensions={"region": "m.region"},
    )
    return MetricDefinition(
        name=name,
        description="Members with an affinity to a topic",
        expression_dialects=[],
        data_source_id="ds-abc123",
        source_table="members",
        fragment=fragment or default,
        defined_by="author@example.com",
        effective_from="2026-01-01",
    )


FRAGMENT = {
    "memberKey": "m.id",
    "filters": [{"column": "m.score", "op": "GT", "param": "n"}],
    "parameters": [{"name": "n", "type": "NUMBER", "defaultValue": "５"}],
}


def _unread(answer: dict[str, Any]) -> list[str]:
    return [w["message"] for w in answer.get("warnings", []) if w.get("field") == "unread_number"]


@patch("coa_metrics.api.create_metric._get_eventbridge")
@patch("coa_metrics.api.create_metric._get_opensearch")
@patch("coa_metrics.api.create_metric._get_neptune")
def test_create_keeps_a_value_the_compilers_can_t_read_and_names_it(
    neptune: MagicMock, opensearch: MagicMock, eventbridge: MagicMock
) -> None:
    neptune.return_value.get_metric.return_value = None
    response = create_handler(_event("POST", _body(fragment=FRAGMENT)), None)
    assert response["statusCode"] == 201, response["body"]
    (message,) = _unread(json.loads(response["body"]))
    assert "'n'" in message and "'５'" in message and "default" in message, message


@patch("coa_metrics.api.update_metric._get_eventbridge")
@patch("coa_metrics.api.update_metric._get_opensearch")
@patch("coa_metrics.api.update_metric._get_neptune")
def test_update_keeps_a_value_the_compilers_can_t_read_and_names_it(
    neptune: MagicMock, opensearch: MagicMock, eventbridge: MagicMock
) -> None:
    neptune.return_value.get_metric.return_value = _stored()
    response = update_handler(_event("PUT", _body(fragment=FRAGMENT), name="affinity_to"), None)
    assert response["statusCode"] == 200, response["body"]
    assert len(_unread(json.loads(response["body"]))) == 1


def test_an_osi_import_names_a_value_the_compilers_can_t_read() -> None:
    fragment = FragmentSpec(
        member_key="m.id",
        filters=[Filter("m.score", "gt", param="n")],
        parameters=[MetricParameter("n", "number", default="1_000")],
    )
    warnings = import_osi.fragment_warnings(_stored(fragment))
    assert any("'n'" in w and "'1_000'" in w and "plain ASCII" in w for w in warnings), warnings
