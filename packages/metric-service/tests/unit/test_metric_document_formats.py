# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Modeled formats select their intended import and export converters."""

from __future__ import annotations

import json
import runpy
from enum import Enum
from typing import Any

import pytest
from coa_common.response import api_response
from coa_control_plane_server.models import metric_document_format  # type: ignore[import-untyped]
from coa_control_plane_server.models.metric_document_format import (  # type: ignore[import-untyped]
    MetricDocumentFormat,
)
from coa_metrics import coa_native, metric_grant, ossie, readable_catalog
from coa_metrics.api import (
    export_metrics,
    export_osi,
    import_metrics,
    import_osi,
    interchange,
    metric_records,
    model_admission,
    model_transport,
)

pytestmark = pytest.mark.unit
NS = "11111111-1111-1111-1111-111111111111"
_CONVERTERS = {
    MetricDocumentFormat.COA_MINUS_NATIVE: "coaNative",
    MetricDocumentFormat.OSSIE: "ossie",
    MetricDocumentFormat.METRIC_MINUS_RECORDS: "metricRecords",
    MetricDocumentFormat.GOVERNED_MINUS_DOCUMENTS: "governedDocuments",
    MetricDocumentFormat.OSI: "osi",
}


def test_format_registry_follows_an_extended_generated_enum(monkeypatch: pytest.MonkeyPatch) -> None:
    """A new modeled encoding must not disappear from a separately maintained allowlist."""
    extended = Enum(
        "MetricDocumentFormat",
        {**{member.name: member.value for member in MetricDocumentFormat}, "NEW_ENCODING": "new-encoding"},
        type=str,
    )
    monkeypatch.setattr(metric_document_format, "MetricDocumentFormat", extended)
    transport = runpy.run_path(model_transport.__file__)
    assert transport["FORMATS"] == frozenset(member.value for member in extended)


def test_every_modeled_format_has_explicit_controls_and_a_converter() -> None:
    modeled = set(MetricDocumentFormat)
    assert set(_CONVERTERS) == modeled, "add the new format's intended converter case"
    assert set(model_transport._IMPORT_CONTROLS) == modeled
    assert set(model_transport._EXPORT_CONTROLS) == modeled
    assert set(import_metrics._VARIANTS) == modeled


@pytest.fixture
def converters(monkeypatch: pytest.MonkeyPatch) -> None:
    grant = metric_grant.MetricGrant("ImportMetrics", NS, None, True)
    monkeypatch.setattr(metric_grant, "for_caller", lambda *args: grant)

    class Attempt:
        def __init__(self, *args: Any) -> None:
            pass

        def execute(self, documents: Any, run: Any, **kwargs: Any) -> dict[str, Any]:
            return run(model_admission.Catalog(), model_admission.Mode.COMMIT, readable_catalog.Outside())

        def conflicts(self, mode: Any) -> Any:
            return lambda *args: False

        def defer(self, admitted: Any) -> None:
            pass

    monkeypatch.setattr(model_admission, "ImportAttempt", Attempt)
    monkeypatch.setattr(model_admission, "document_text", lambda *args: "document")
    monkeypatch.setattr(model_admission, "governed_file", lambda *args: {"dataSourceId": NS, "documents": []})
    monkeypatch.setattr(interchange, "_registered_items", lambda *args, **kwargs: {})
    monkeypatch.setattr(interchange, "_resolved", lambda *args: "document")
    monkeypatch.setattr(interchange, "_native_source_ids", lambda *args: set())
    monkeypatch.setattr(interchange, "_ossie_source_ids", lambda *args: set())
    monkeypatch.setattr(interchange, "_native_documents", lambda *args: [])
    monkeypatch.setattr(ossie, "keyed_documents", lambda *args: [])
    monkeypatch.setattr(interchange, "_ossie_report", lambda report: report)
    monkeypatch.setattr(coa_native, "import_coa_native", lambda *args: {"converter": "coaNative"})
    monkeypatch.setattr(ossie, "import_ossie", lambda *args, **kwargs: {"converter": "ossie"})
    monkeypatch.setattr(model_admission, "_records", lambda *args: {"converter": "metricRecords"})
    monkeypatch.setattr(model_admission, "import_namespace", lambda *args, **kwargs: {"converter": "governedDocuments"})
    monkeypatch.setattr(import_osi, "handler", lambda *args: api_response(202, {"converter": "osi"}))
    monkeypatch.setattr(
        interchange, "export_coa_native_handler", lambda *args, **kwargs: api_response(200, {"converter": "coaNative"})
    )
    monkeypatch.setattr(
        interchange, "export_ossie_handler", lambda *args, **kwargs: api_response(200, {"converter": "ossie"})
    )
    monkeypatch.setattr(
        metric_records, "export_handler", lambda *args, **kwargs: api_response(200, {"converter": "metricRecords"})
    )
    monkeypatch.setattr(
        model_admission, "export_governed", lambda *args: api_response(200, {"converter": "governedDocuments"})
    )
    monkeypatch.setattr(export_osi, "handler", lambda *args: api_response(200, {"converter": "osi"}))


@pytest.mark.parametrize("document_format", list(MetricDocumentFormat), ids=lambda value: value.value)
def test_each_modeled_format_reaches_its_intended_import_converter(
    converters: None, document_format: MetricDocumentFormat
) -> None:
    assert set(_CONVERTERS) == set(MetricDocumentFormat), "add the new format's intended converter case"
    response = import_metrics.handler(
        {
            "pathParameters": {"namespaceId": NS},
            "requestContext": {"authorizer": {"principalId": "caller"}},
            "body": json.dumps({"documentFormat": document_format.value, "content": "document"}),
        },
        None,
    )
    assert response["statusCode"] == (202 if document_format is MetricDocumentFormat.OSI else 200)
    body = json.loads(response["body"])
    expected = _CONVERTERS[document_format]
    assert body["documentFormat"] == document_format.value
    assert body["result"] == {expected: {"converter": expected}}


@pytest.mark.parametrize("document_format", list(MetricDocumentFormat), ids=lambda value: value.value)
def test_each_modeled_format_reaches_its_intended_export_converter(
    converters: None, document_format: MetricDocumentFormat
) -> None:
    assert set(_CONVERTERS) == set(MetricDocumentFormat), "add the new format's intended converter case"
    response = export_metrics.handler(
        {
            "pathParameters": {"namespaceId": NS},
            "queryStringParameters": {
                "documentFormat": document_format.value,
                **({"dataSourceId": NS} if document_format is MetricDocumentFormat.GOVERNED_MINUS_DOCUMENTS else {}),
            },
        },
        None,
    )
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {
        "documentFormat": document_format.value,
        "converter": _CONVERTERS[document_format],
    }
