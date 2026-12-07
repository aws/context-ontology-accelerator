# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fragment numbers stay exact or are refused at the API and Ossie entries; explicit null defaults refuse."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from coa_metrics.api.create_metric import handler
from coa_metrics.api.import_osi import _osi_metric_to_definition
from coa_metrics.osi_parser import parse_osi_yaml
from coa_metrics.source_status import PERMISSIVE_ENV

pytestmark = pytest.mark.unit

_EXACT = "6.0000000000000000001"


@pytest.fixture(autouse=True)
def _permissive_source_lookup(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(PERMISSIVE_ENV, "true")


def _create_event(minimum: str, default: str | None = None) -> dict:
    body = (
        json.dumps(
            {
                "name": "scored",
                "description": "Members scoring at least a threshold",
                "dataSourceId": "ds-abc123",
                "sourceTable": "members",
                "fragment": {
                    "memberKey": "m.id",
                    "filters": [{"column": "m.score", "op": "GTE", "param": "t"}],
                    "parameters": [
                        {
                            "name": "t",
                            "type": "NUMBER",
                            "minimum": "MIN",
                            **({"defaultValue": "DEF"} if default else {}),
                        }
                    ],
                },
            }
        )
        .replace('"MIN"', minimum)
        .replace('"DEF"', default or "")
    )
    return {
        "httpMethod": "POST",
        "pathParameters": {"namespaceId": "test-ns"},
        "body": body,
        "requestContext": {"authorizer": {"claims": {"email": "test@example.com"}}},
    }


@patch("coa_metrics.api.create_metric._get_eventbridge")
@patch("coa_metrics.api.create_metric._get_opensearch")
@patch("coa_metrics.api.create_metric._get_neptune")
def test_api_bound_a_double_cannot_carry_is_refused(mock_neptune, _os, _eb) -> None:
    mock_neptune.return_value.get_metric.return_value = None
    response = handler(_create_event(_EXACT), None)
    assert response["statusCode"] == 400
    assert "exactly" in json.loads(response["body"])["message"]
    mock_neptune.return_value.create_metric.assert_not_called()


@patch("coa_metrics.api.create_metric._get_eventbridge")
@patch("coa_metrics.api.create_metric._get_opensearch")
@patch("coa_metrics.api.create_metric._get_neptune")
def test_api_bound_a_double_carries_is_accepted(mock_neptune, _os, _eb) -> None:
    mock_neptune.return_value.get_metric.return_value = None
    mock_neptune.return_value.create_metric.return_value = None
    assert handler(_create_event("0.1"), None)["statusCode"] == 201


_OSI = """\
osi_spec_version: "1.0"
metrics:
  - name: scored
    description: "Members scoring at least a threshold"
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: ds-abc123
          source_table: members
          fragment:
            member_key: m.id
            filters:
              - {column: m.score, op: gte, param: t}
            parameters:
              - {name: t, type: number, PARAM}
"""


def _imported(param_fields: str):
    parsed = parse_osi_yaml(_OSI.replace("PARAM", param_fields))
    assert not parsed.errors, parsed.errors
    (metric,) = parsed.document.metrics
    return _osi_metric_to_definition(metric, parsed.document, "tester")


def test_ossie_bound_a_double_cannot_carry_is_refused() -> None:
    with pytest.raises(ValueError, match="exactly"):
        _imported(f"minimum: {_EXACT}")


def test_ossie_numeric_default_is_kept_exactly() -> None:
    assert _imported(f"default: {_EXACT}").fragment.parameters[0].default == _EXACT


@patch("coa_metrics.api.create_metric._get_eventbridge")
@patch("coa_metrics.api.create_metric._get_opensearch")
@patch("coa_metrics.api.create_metric._get_neptune")
def test_api_explicit_null_default_is_refused(mock_neptune, _os, _eb) -> None:
    mock_neptune.return_value.get_metric.return_value = None
    response = handler(_create_event("0", default="null"), None)
    assert response["statusCode"] == 400
    assert "null" in json.loads(response["body"])["message"]
    mock_neptune.return_value.create_metric.assert_not_called()


def test_ossie_explicit_null_default_reads_as_omitted() -> None:
    """The previous release's ExportOsi writes ``default: null`` for a parameter without one; reading it as omitted
    imports that file as that release did (B2). The API's ``defaultValue: null`` stays refused."""
    assert _imported("default: null").fragment.parameters[0].default is None
