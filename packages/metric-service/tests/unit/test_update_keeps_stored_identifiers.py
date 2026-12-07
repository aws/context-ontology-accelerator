# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An update keeps a stored fragment's identifiers as stored; only the values it brings are checked as the whole value.

An earlier release stored a fragment identifier with a trailing newline ("m.id\\n"), which the identifier check now
refuses on write. An update that keeps such a value unchanged, by sending the fragment back or its compiled
expression, still passes: refusing it would turn every edit of that metric into a 400. A value the update adds or
changes is checked as on create.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common.fragment_contract import FragmentSpec, Join, JoinOn
from coa_metrics.api.create_metric import handler as create_handler
from coa_metrics.api.fragment_mapping import fragment_to_dict
from coa_metrics.api.update_metric import handler as update_handler
from coa_metrics.neptune_client import MetricDefinition
from coa_metrics.source_status import PERMISSIVE_ENV

pytestmark = pytest.mark.unit

NAME = "members_with_orders"


@pytest.fixture(autouse=True)
def _permissive_source_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PERMISSIVE_ENV, "true")


def _stored_fragment() -> FragmentSpec:
    return FragmentSpec(
        member_key="m.id\n",
        joins=[Join("orders", "o", [JoinOn("o.member_id", "m.id")], "one_to_many")],
        dimensions={"region": "m.region"},
    )


def _stored() -> MetricDefinition:
    return MetricDefinition(
        name=NAME,
        description="Members with orders",
        expression_dialects=[],
        data_source_id="ds-abc123",
        source_table="members",
        fragment=_stored_fragment(),
        defined_by="author@example.com",
        effective_from="2026-01-01",
    )


def _body(**extra: Any) -> dict[str, Any]:
    return {"name": NAME, "description": "Edited", "dataSourceId": "ds-abc123", "sourceTable": "members", **extra}


def _event(method: str, body: dict[str, Any], name: str | None = None) -> dict[str, Any]:
    return {
        "httpMethod": method,
        "pathParameters": {"namespaceId": "test-ns", **({"name": name} if name else {})},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"claims": {"email": "author@example.com"}}},
    }


def _update(neptune: MagicMock, body: dict[str, Any]) -> dict[str, Any]:
    neptune.return_value.get_metric.return_value = _stored()
    return update_handler(_event("PUT", body, name=NAME), None)


@patch("coa_metrics.api.update_metric._get_eventbridge")
@patch("coa_metrics.api.update_metric._get_opensearch")
@patch("coa_metrics.api.update_metric._get_neptune")
def test_sending_the_stored_fragment_back_unchanged_passes(neptune, opensearch, eventbridge) -> None:
    response = _update(neptune, _body(fragment=fragment_to_dict(_stored_fragment())))
    assert response["statusCode"] == 200, response["body"]
    assert neptune.return_value.update_metric.call_args[0][2].fragment.member_key == "m.id\n"


@patch("coa_metrics.api.update_metric._get_eventbridge")
@patch("coa_metrics.api.update_metric._get_opensearch")
@patch("coa_metrics.api.update_metric._get_neptune")
def test_an_identifier_the_update_adds_is_checked_as_the_whole_value(neptune, opensearch, eventbridge) -> None:
    fragment = fragment_to_dict(_stored_fragment())
    fragment["dimensions"] = {**fragment["dimensions"], "city": "m.city\n"}
    response = _update(neptune, _body(fragment=fragment))
    assert response["statusCode"] == 400
    assert "is not a valid column reference" in response["body"]
    neptune.return_value.update_metric.assert_not_called()


@patch("coa_metrics.api.update_metric._get_eventbridge")
@patch("coa_metrics.api.update_metric._get_opensearch")
@patch("coa_metrics.api.update_metric._get_neptune")
def test_a_stored_identifier_the_update_changes_is_checked_as_the_whole_value(neptune, opensearch, eventbridge) -> None:
    fragment = {**fragment_to_dict(_stored_fragment()), "memberKey": "m.uid\n"}
    response = _update(neptune, _body(fragment=fragment))
    assert response["statusCode"] == 400
    assert "is not a valid column reference" in response["body"]
    neptune.return_value.update_metric.assert_not_called()


@patch("coa_metrics.api.create_metric._get_eventbridge")
@patch("coa_metrics.api.create_metric._get_opensearch")
@patch("coa_metrics.api.create_metric._get_neptune")
def test_a_create_with_the_same_identifier_is_refused(neptune, opensearch, eventbridge) -> None:
    neptune.return_value.get_metric.return_value = None
    response = create_handler(_event("POST", _body(fragment=fragment_to_dict(_stored_fragment()))), None)
    assert response["statusCode"] == 400
    assert "is not a valid column reference" in response["body"]
