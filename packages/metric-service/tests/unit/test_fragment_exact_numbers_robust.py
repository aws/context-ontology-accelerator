# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exact-number entry checks fail closed with 400s and per-metric refusals, never crashes."""

from __future__ import annotations

import copy
import json
from unittest.mock import patch

import pytest
from coa_metrics.api.create_metric import handler
from coa_metrics.api.import_osi import _osi_metric_to_definition
from coa_metrics.osi_parser import parse_osi_yaml
from coa_metrics.source_status import PERMISSIVE_ENV

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _permissive_source_lookup(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(PERMISSIVE_ENV, "true")


@pytest.mark.parametrize("fragment", [{"parameters": 5}, {"measures": 5}, {"measures": [{"parameters": 5}]}])
@patch("coa_metrics.api.create_metric._get_neptune")
def test_malformed_fragment_body_is_a_400(mock_neptune, fragment: dict) -> None:
    body = {"name": "scored", "description": "d", "dataSourceId": "ds-abc123", "sourceTable": "members"}
    event = {
        "httpMethod": "POST",
        "pathParameters": {"namespaceId": "test-ns"},
        "body": json.dumps({**body, "fragment": {"memberKey": "m.id", **fragment}}),
        "requestContext": {"authorizer": {"claims": {"email": "test@example.com"}}},
    }
    assert handler(event, None)["statusCode"] == 400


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


def _parsed(param_fields: str):
    parsed = parse_osi_yaml(_OSI.replace("PARAM", param_fields))
    assert not parsed.errors, parsed.errors
    return parsed


def test_ossie_non_finite_bound_is_refused_per_metric() -> None:
    parsed = _parsed("maximum: .inf")
    (metric,) = parsed.document.metrics
    with pytest.raises(ValueError, match="finite"):
        _osi_metric_to_definition(metric, parsed.document, "tester")


def test_ossie_numeric_allowed_values_import_and_store() -> None:
    parsed = parse_osi_yaml(
        _OSI.replace("{name: t, type: number, PARAM}", "{name: t, type: enum, allowed_values: [1.5, 2.5]}").replace(
            "param: t}", "param: t}"
        )
    )
    (metric,) = parsed.document.metrics
    definition = _osi_metric_to_definition(metric, parsed.document, "tester")
    assert json.loads(definition.fragment.to_json())["parameters"][0]["allowed_values"] == ["1.5", "2.5"]


def test_parsed_document_can_be_copied() -> None:
    copy.deepcopy(_parsed("minimum: 0.5").document)


def test_ossie_unknown_parameter_type_is_refused_per_metric() -> None:
    # Admission refuses a parameter type outside NUMBER, ENUM, TIME_WINDOW and ENTITY, so an
    # imported fragment with one is skipped like any other invalid metric.
    parsed = parse_osi_yaml(_OSI.replace("{name: t, type: number, PARAM}", "{name: t, type: percent}"))
    (metric,) = parsed.document.metrics
    with pytest.raises(ValueError, match="unknown type"):
        _osi_metric_to_definition(metric, parsed.document, "tester")
