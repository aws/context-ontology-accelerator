# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Codec fixtures describe canonical requests with an explicit documentFormat selector.

A fixture’s import URI may carry its body controls as a shorthand. dispatch moves those controls into the actual
POST JSON envelope before invoking the production router. It verifies every successful unified response tag, then
projects the codec report so existing domain assertions still compare the report, rather than the HTTP envelope.
There are no old route aliases: only import-metrics and export-metrics are transformed.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

from coa_control_plane_server.models.export_metrics_response_content import (  # type: ignore[import-untyped]
    ExportMetricsResponseContent,
)
from coa_control_plane_server.models.import_metrics_response_content import (  # type: ignore[import-untyped]
    ImportMetricsResponseContent,
)
from coa_metrics.api import metric_api_handler

_VARIANTS = {
    "coa-native": "coaNative",
    "ossie": "ossie",
    "metric-records": "metricRecords",
    "governed-documents": "governedDocuments",
    "osi": "osi",
}


def dispatch(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    """Send the real unified envelope and check its tag before projecting a codec report."""
    parts = urlsplit(event["resource"])
    if not parts.path.endswith(("/import-metrics", "/export-metrics")):
        return metric_api_handler.handler(event, context)
    selectors = {key: values[-1] for key, values in parse_qs(parts.query).items()}
    request = {**event, "resource": parts.path}
    importing = parts.path.endswith("/import-metrics")
    selected: dict[str, Any] = {**selectors, **(event.get("queryStringParameters") or {})}
    if importing:
        try:
            body = json.loads(event.get("body") or "null")
        except (TypeError, ValueError, RecursionError):
            body = None
        if isinstance(body, dict):
            controls: dict[str, Any] = {**selectors}
            if "dryRun" in controls:
                controls["dryRun"] = controls["dryRun"] == "true"
            selected = {**controls, **body}
            request["body"] = json.dumps(selected)
        request["queryStringParameters"] = event.get("queryStringParameters")
    else:
        request["queryStringParameters"] = selected
    response = metric_api_handler.handler(request, context)
    if not 200 <= response["statusCode"] < 300:
        return response
    envelope = json.loads(response["body"])
    assert envelope["documentFormat"] == selected["documentFormat"], envelope
    if importing:
        variant = "validation" if selected.get("dryRun") is True else _VARIANTS[selected["documentFormat"]]
        assert set(envelope["result"]) == {variant}, envelope
        parsed = ImportMetricsResponseContent.from_dict(envelope)
        assert parsed is not None and parsed.result.actual_instance is not None
        report = envelope["result"][variant]
    else:
        ExportMetricsResponseContent.model_validate(envelope)
        report = {key: value for key, value in envelope.items() if key != "documentFormat"}
    return {**response, "body": json.dumps(report)}
