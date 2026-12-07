# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Export the selected metric document format through the existing delivery path."""

from __future__ import annotations

from typing import Any

from coa_control_plane_server.models.metric_document_format import (  # type: ignore[import-untyped]
    MetricDocumentFormat,
)

from coa_metrics import metric_grant
from coa_metrics.api import model_transport
from coa_metrics.api.schema_visibility import visibility_from_event

WHOLE_MODEL_EXPORT_RESTRICTED = (
    "This export holds whole model documents, and your access does not show every table, column or ontology term "
    "in them, so it is not exported. The metric-records and OSI exports withhold what you cannot see."
)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Apply shared authority and the selected export codec."""
    try:
        query = event.get("queryStringParameters") or {}
        document_format = model_transport.selected(query)
        model_transport.export_controls(query, document_format)
        if document_format == MetricDocumentFormat.OSI:
            from coa_metrics.api import export_osi

            response = export_osi.handler(model_transport.osi_event(event, query, exporting=True), context)
        else:
            namespace = str((event.get("pathParameters") or {}).get("namespaceId", ""))
            if not namespace:
                raise model_transport.Refused(400, {"message": "namespaceId is required"})
            grant = metric_grant.for_caller(event, namespace, "ExportMetrics")
            if document_format != MetricDocumentFormat.METRIC_MINUS_RECORDS and not _sees_everything(event, grant):
                raise model_transport.Refused(403, {"message": WHOLE_MODEL_EXPORT_RESTRICTED})
            response = _export(event, context, document_format, grant)
        return model_transport.tagged(response, document_format)
    except metric_grant.GrantRefusedError as exc:
        return exc.response
    except model_transport.Refused as exc:
        return exc.response


def _sees_everything(event: dict[str, Any], grant: metric_grant.MetricGrant) -> bool:
    """Whether the caller may read every schema a whole-model document can hold: no data grant restriction, both rights.

    The Ossie, COA-native and governed-documents files carry stored documents whole, so they can't withhold a body.
    """
    return not grant.data_profile and visibility_from_event(event).full


def _export(
    event: dict[str, Any], context: Any, document_format: MetricDocumentFormat, grant: metric_grant.MetricGrant
) -> dict[str, Any]:
    from coa_metrics.api import interchange, metric_records

    if document_format == MetricDocumentFormat.METRIC_MINUS_RECORDS:
        return metric_records.export_handler(event, context, grant=grant)
    if document_format == MetricDocumentFormat.OSSIE:
        return interchange.export_ossie_handler(event, context, grant=grant)
    if document_format == MetricDocumentFormat.COA_MINUS_NATIVE:
        return interchange.export_coa_native_handler(event, context, grant=grant)
    if document_format == MetricDocumentFormat.GOVERNED_MINUS_DOCUMENTS:
        return _governed(event, grant)
    raise model_transport.Refused(400, {"message": "no export converter for the selected documentFormat"})


def _governed(event: dict[str, Any], grant: metric_grant.MetricGrant) -> dict[str, Any]:
    from coa_metrics.api import model_admission

    return model_admission.export_governed(event, grant)
