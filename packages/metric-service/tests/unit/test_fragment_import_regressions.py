# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regressions for known gaps in metric-service fragment handling: import status and readback.

Both are strict xfails: the required behavior is stated without choosing a repair, and
the repair waits for an owner decision on import status and corrupt-record readback.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics.api.import_osi import handler
from coa_metrics.neptune_client import COA_VOCAB, MetricNeptuneClient
from coa_metrics.source_status import PERMISSIVE_ENV, SourceValidationUnavailableError

pytestmark = pytest.mark.unit

_TWO_METRICS = """\
osi_spec_version: "1.0"
metrics:
  - name: first_metric
    description: "first"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT COUNT(*) FROM orders"
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: ds-abc123
          source_table: orders
  - name: second_metric
    description: "second"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT COUNT(*) FROM orders"
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: ds-abc123
          source_table: orders
"""


def _event(content: str) -> dict:
    return {
        "httpMethod": "POST",
        "pathParameters": {"namespaceId": "test-ns"},
        "body": json.dumps({"content": content}),
        "requestContext": {"authorizer": {"email": "test@example.com"}},
    }


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="open: per-metric import status needs an owner decision")
@patch("coa_metrics.api.import_osi._get_opensearch")
@patch("coa_metrics.api.import_osi._get_neptune")
@patch("coa_metrics.api.import_osi.check_source_table_exists")
def test_failed_import_response_never_hides_persisted_metrics(
    mock_check, mock_neptune, mock_opensearch, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PERMISSIVE_ENV, "true")
    mock_check.side_effect = [None, SourceValidationUnavailableError("catalog down")]
    neptune = MagicMock()
    neptune.get_metric.return_value = None
    mock_neptune.return_value = neptune
    mock_opensearch.return_value = MagicMock()

    response = handler(_event(_TWO_METRICS), None)

    persisted = neptune.create_metric.call_count + neptune.update_metric.call_count
    if response["statusCode"] >= 400 and persisted:
        assert "first_metric" in response["body"], "an error response hides a metric it already wrote"


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="open: corrupt-record readback needs an owner decision")
def test_corrupt_stored_fragment_is_not_silently_shed() -> None:
    client = MetricNeptuneClient()
    bindings = [
        {"p": {"value": COA_VOCAB + "fragmentSpec"}, "o": {"value": '{"member_key": "m.id", "joins": [{"x": 1}]}'}},
    ]
    try:
        parsed = client._parse_metric("skewed", bindings)
    except Exception:
        return  # surfaced to the caller
    assert parsed.fragment is not None, "the stored fragment was dropped without a trace"
