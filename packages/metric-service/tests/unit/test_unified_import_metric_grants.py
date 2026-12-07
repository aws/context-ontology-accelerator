# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every unified codec refuses forbidden targets before catalog/conflict reads, including dry runs."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from coa_metrics.api import import_metrics, interchange, model_admission

from .governed_fixtures import SQL_RECORD
from .test_allowed_metrics import NS, _grants
from .test_allowed_metrics import _rrm as _rrm  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]
FIXTURES = Path(__file__).parent / "fixtures/interchange_mixed_namespace"


def _body(document_format: str, dry_run: bool) -> dict:
    if document_format == "governed-documents":
        return {
            "documentFormat": document_format,
            "dataSourceId": "S1",
            "dryRun": dry_run,
            "documents": [
                {"kind": "metric", "key": "01K00000000000000000000000", "document": {"name": "hidden_metric"}}
            ],
        }
    if document_format == "metric-records":
        content = json.dumps({"format": "coa-metric-records", "metrics": [SQL_RECORD]})
    else:
        content = json.loads((FIXTURES / f"{document_format}.json").read_text())["export"]["body"]["content"]
    return {"documentFormat": document_format, "content": content, "dryRun": dry_run}


@pytest.mark.parametrize("document_format", ["governed-documents", "metric-records", "coa-native", "ossie"])
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("allowed", [[], ["permitted_new_name"]])
def test_every_codec_checks_the_write_grant_before_catalog(
    document_format: str, dry_run: bool, allowed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Source hint translation is independent of metric existence; stop every protected catalog admission.
    monkeypatch.setattr(interchange, "_source_map", lambda *args: {})
    catalog = Mock(side_effect=AssertionError("forbidden catalog lookup"))
    registry = Mock(side_effect=AssertionError("forbidden registry admission"))
    monkeypatch.setattr(model_admission, "ImportAttempt", catalog)
    monkeypatch.setattr(interchange, "_registered_items", registry)
    event = {
        "pathParameters": {"namespaceId": NS},
        "body": json.dumps(_body(document_format, dry_run)),
        "requestContext": {"authorizer": {"sub": "caller"}},
    }
    with _grants({"resourceId": NS, "role": "data-steward", "allowedMetrics": allowed}):
        response = import_metrics.handler(event, None)
    assert response["statusCode"] == 403
    assert json.loads(response["body"]) == {"message": "Access denied"}
    catalog.assert_not_called()
    registry.assert_not_called()
