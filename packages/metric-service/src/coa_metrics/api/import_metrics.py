# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Import a selected metric document format; preserve the main OSI implementation."""

from __future__ import annotations

from typing import Any

from coa_common.response import api_response
from coa_control_plane_server.models.import_metrics_request_content import (  # type: ignore[import-untyped]
    ImportMetricsRequestContent,
)
from coa_control_plane_server.models.metric_document_format import (  # type: ignore[import-untyped]
    MetricDocumentFormat,
)

from coa_metrics import metric_grant
from coa_metrics.api import model_transport
from coa_metrics.api.definition_refusals import validate_request

_VARIANTS = {
    MetricDocumentFormat.COA_MINUS_NATIVE: "coaNative",
    MetricDocumentFormat.OSSIE: "ossie",
    MetricDocumentFormat.METRIC_MINUS_RECORDS: "metricRecords",
    MetricDocumentFormat.GOVERNED_MINUS_DOCUMENTS: "governedDocuments",
    MetricDocumentFormat.OSI: "osi",
}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Apply shared authority and the selected import codec."""
    try:
        body = model_transport.body(event)
        document_format = model_transport.selected(body)
        model_transport.import_controls(body, document_format)
        request = validate_request(body, ImportMetricsRequestContent)
        if isinstance(request, dict):
            return request
        body = request.model_dump(by_alias=True, exclude_unset=True)
        if document_format == MetricDocumentFormat.OSI:
            from coa_metrics.api import import_osi

            return model_transport.tagged(
                import_osi.handler(model_transport.osi_event(event, body), context),
                document_format,
                _VARIANTS[document_format],
            )
        namespace = str((event.get("pathParameters") or {}).get("namespaceId", ""))
        if not namespace:
            raise model_transport.Refused(400, {"message": "namespaceId is required"})
        grant = metric_grant.for_caller(event, namespace, "ImportMetrics")
        response = _synchronous(event, body, document_format, namespace, grant)
        variant = "validation" if body.get("dryRun") is True else _VARIANTS[document_format]
        return model_transport.tagged(response, document_format, variant)
    except metric_grant.GrantRefusedError as exc:
        return exc.response
    except model_transport.Refused as exc:
        return exc.response


def _synchronous(
    event: dict[str, Any],
    body: dict[str, Any],
    document_format: MetricDocumentFormat,
    namespace: str,
    grant: metric_grant.MetricGrant,
) -> dict[str, Any]:
    from coa_metrics.api import model_admission

    return api_response(200, model_admission.import_document(event, body, document_format, namespace, grant))
