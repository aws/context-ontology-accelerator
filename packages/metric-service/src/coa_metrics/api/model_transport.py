# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Envelope controls and existing upload transport for metric files."""

from __future__ import annotations

import json
from typing import Any

from coa_common.response import api_response
from coa_control_plane_server.models.metric_document_format import (  # type: ignore[import-untyped]
    MetricDocumentFormat,
)

FORMATS = frozenset(document_format.value for document_format in MetricDocumentFormat)
_IMPORT_CONTROLS = {
    MetricDocumentFormat.COA_MINUS_NATIVE: frozenset(),
    MetricDocumentFormat.OSSIE: frozenset({"dataSourceId", "acceptLosses"}),
    MetricDocumentFormat.METRIC_MINUS_RECORDS: frozenset(),
    MetricDocumentFormat.GOVERNED_MINUS_DOCUMENTS: frozenset({"dataSourceId", "documents", "loss", "replace"}),
    MetricDocumentFormat.OSI: frozenset({"clientToken"}),
}
_EXPORT_CONTROLS = {
    MetricDocumentFormat.COA_MINUS_NATIVE: frozenset({"as", "kind", "key"}),
    MetricDocumentFormat.OSSIE: frozenset({"fragmentMetrics"}),
    MetricDocumentFormat.METRIC_MINUS_RECORDS: frozenset({"as", "name"}),
    MetricDocumentFormat.GOVERNED_MINUS_DOCUMENTS: frozenset({"dataSourceId"}),
    MetricDocumentFormat.OSI: frozenset({"names"}),
}


class Refused(Exception):
    """An envelope or transport refusal, retaining its HTTP status and error members."""

    def __init__(self, status: int, body: dict[str, Any]) -> None:
        """Retain the service refusal without changing its status or body."""
        super().__init__(body.get("message", ""))
        self.status, self.body = status, body

    @property
    def response(self) -> dict[str, Any]:
        """Encode the refusal as the existing API Gateway response."""
        return api_response(self.status, self.body)


def body(event: dict[str, Any]) -> dict[str, Any]:
    """Read a JSON envelope without format sniffing or fallback."""
    try:
        parsed = json.loads(event.get("body") or "null")
    except (ValueError, TypeError, RecursionError) as exc:
        raise Refused(400, {"message": "expected a JSON import object"}) from exc
    if not isinstance(parsed, dict):
        raise Refused(400, {"message": "expected a JSON import object"})
    return parsed


def selected(values: dict[str, Any]) -> MetricDocumentFormat:
    """Require an explicitly supported document encoding."""
    value = values.get("documentFormat")
    if not isinstance(value, str) or value not in FORMATS:
        raise Refused(400, {"message": "documentFormat must select a supported metric document format"})
    return MetricDocumentFormat(value)


def _unsupported(values: dict[str, Any], allowed: frozenset[str]) -> None:
    unknown = sorted(set(values) - allowed)
    if unknown:
        raise Refused(400, {"message": f"unsupported controls for documentFormat: {', '.join(unknown)}"})


def _nonempty(values: dict[str, Any], member: str, maximum: int | None = None) -> None:
    if member not in values:
        return
    value = values[member]
    if not isinstance(value, str) or not value or (maximum is not None and len(value) > maximum):
        raise Refused(400, {"message": f"{member} must be a non-empty string within its input bound"})


def import_controls(values: dict[str, Any], document_format: MetricDocumentFormat) -> None:
    """Reject controls belonging to other codecs before any I/O."""
    shared = frozenset({"documentFormat", "content", "s3Key", "dryRun"})
    _unsupported(values, shared | _IMPORT_CONTROLS[document_format])
    for member in ("dryRun", "replace", "acceptLosses"):
        if member in values and not isinstance(values[member], bool):
            raise Refused(400, {"message": f"{member} must be a boolean"})
    _nonempty(values, "content", 5 * 1024 * 1024)
    _nonempty(values, "s3Key", 1024)
    _nonempty(values, "dataSourceId")
    payloads = sum(member in values for member in ("content", "s3Key", "documents"))
    if payloads != 1:
        raise Refused(400, {"message": "supply exactly one of content, s3Key or governed documents"})
    if "loss" in values and "documents" not in values:
        raise Refused(400, {"message": "loss is supported only beside inline governed documents"})
    if document_format == MetricDocumentFormat.OSI and values.get("dryRun") is True:
        raise Refused(400, {"code": "unsupported_feature", "message": "OSI imports do not support dryRun"})
    if document_format == MetricDocumentFormat.GOVERNED_MINUS_DOCUMENTS and "documents" in values:
        governed_body(values)


def export_controls(values: dict[str, Any], document_format: MetricDocumentFormat) -> None:
    """Validate delivery and the controls accepted by this codec."""
    _unsupported(values, frozenset({"documentFormat", "format"}) | _EXPORT_CONTROLS[document_format])
    if values.get("format", "inline") not in ("inline", "s3"):
        raise Refused(400, {"message": "format must be 'inline' or 's3'"})
    if document_format == MetricDocumentFormat.GOVERNED_MINUS_DOCUMENTS:
        _nonempty(values, "dataSourceId")
        if "dataSourceId" not in values:
            raise Refused(400, {"message": "governed-documents export requires dataSourceId"})


def governed_body(values: dict[str, Any]) -> dict[str, Any]:
    """Apply the existing governed-envelope shape contract."""
    from coa_metrics.api import governed_import

    candidate = {
        k: v for k, v in values.items() if k in _IMPORT_CONTROLS[MetricDocumentFormat.GOVERNED_MINUS_DOCUMENTS]
    }
    shaped = governed_import._body({"body": json.dumps(candidate)})
    if shaped is None:
        raise Refused(400, {"message": "expected {dataSourceId, documents: [{kind, key, document}], loss?}"})
    return shaped


def governed_file(text: str, envelope: dict[str, Any]) -> dict[str, Any]:
    """Combine uploaded governed documents with nonconflicting controls."""
    decoded = body({"body": text})
    unknown = set(decoded) - _IMPORT_CONTROLS[MetricDocumentFormat.GOVERNED_MINUS_DOCUMENTS]
    if unknown:
        raise Refused(400, {"message": "unsupported controls in governed document file"})
    for member in ("dataSourceId", "replace"):
        if member in envelope:
            if member in decoded and decoded[member] != envelope[member]:
                raise Refused(400, {"code": "conflicting_control", "message": f"conflicting {member} controls"})
            decoded[member] = envelope[member]
    return governed_body(decoded)


def document_text(namespace: str, values: dict[str, Any], document_format: MetricDocumentFormat, caller: str) -> str:
    # Both adapters use ImportOsi's bounded UTF-8 reader and its check that an upload is the caller's own.
    """Use the existing bounded inline/S3 reader for this encoding."""
    if document_format == MetricDocumentFormat.METRIC_MINUS_RECORDS:
        from coa_metrics.api import metric_records

        payload = {k: v for k, v in values.items() if k in ("content", "s3Key")}
        answer = metric_records._file_text(namespace, payload, caller)
        if not isinstance(answer, str):
            raise Refused(answer["statusCode"], json.loads(answer["body"]))
        return answer
    from coa_metrics.api import interchange

    try:
        return interchange._document_text(namespace, values, caller)
    except interchange._Refused as exc:
        raise Refused(*exc.answer) from exc


def osi_event(event: dict[str, Any], values: dict[str, Any], *, exporting: bool = False) -> dict[str, Any]:
    """Delegate to the unchanged main OSI event contract."""
    clean = {k: v for k, v in values.items() if k not in ("documentFormat", "dryRun")}
    request = {**event}
    if exporting:
        request["queryStringParameters"] = clean
        multi = event.get("multiValueQueryStringParameters")
        if isinstance(multi, dict):
            request["multiValueQueryStringParameters"] = {k: v for k, v in multi.items() if k != "documentFormat"}
    else:
        request["body"] = json.dumps(clean)
    old, new = ("/export-metrics", "/export-osi") if exporting else ("/import-metrics", "/import-osi")
    for member in ("resource", "path"):
        if isinstance(request.get(member), str):
            request[member] = request[member].replace(old, new)
    return request


def tagged(
    response: dict[str, Any], document_format: MetricDocumentFormat, variant: str | None = None
) -> dict[str, Any]:
    """Wrap successful reports while preserving status, headers and refusals."""
    if not 200 <= response["statusCode"] < 300:
        return response
    report = json.loads(response["body"])
    if variant is None:
        report = {k: v for k, v in report.items() if k != "withheld" or v is not None}
        result = {"documentFormat": document_format, **report}
    else:
        result = {"documentFormat": document_format, "result": {variant: report}}
    return {**response, "body": json.dumps(result)}
