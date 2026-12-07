# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A body or file no parser can read answers 400 on every route, never an unhandled error.

JSON nested deeper than the parser recurses, or holding a number of more digits than Python converts, and YAML whose
mapping key is a list, were raised out of the handler (a 500 or 502 from the gateway). Nothing is written either way.
"""

from __future__ import annotations

import io
import json
from typing import Any
from unittest.mock import MagicMock

import pytest
from coa_common.governed_model.refusals import UNDECLARED_FIELD, ModelError
from coa_metrics import coa_native
from coa_metrics.api import import_osi, interchange
from coa_metrics.api.import_s3_key import upload_key
from coa_metrics.osi_parser import MAX_FILE_BYTES

from .interchange_fixtures import dispatch

pytestmark = pytest.mark.unit

ROUTES = [
    ("POST", "/metrics"),
    ("PUT", "/metrics/{name}"),
    ("POST", "/validate"),
    ("POST", "/import-osi"),
    ("POST", "/import-osi/upload-url"),
    ("POST", "/import-metrics?documentFormat=ossie"),
    ("POST", "/import-metrics?documentFormat=coa-native"),
    ("POST", "/import-metrics?documentFormat=metric-records"),
    ("POST", "/bulk-delete-metrics"),
    ("POST", "/evaluate-metrics"),
    ("POST", "/import-metrics?documentFormat=governed-documents"),
    ("POST", "/import-metrics?documentFormat=governed-documents&dryRun=true"),
]
UNREADABLE = {
    "nested": "[" * 100_000 + "]" * 100_000,
    "digits": '{"n": ' + "9" * 5_000 + "}",
}
FILE_ROUTES = [
    "/import-osi",
    "/import-metrics?documentFormat=ossie",
    "/import-metrics?documentFormat=coa-native",
    "/import-metrics?documentFormat=metric-records",
]
UNREADABLE_FILES = {**UNREADABLE, "list-key": "? [a]\n: 1\n"}
UNREADABLE_UPLOADS = {  # (ContentLength, bytes, what the refusal names)
    "too-large": (MAX_FILE_BYTES + 1, b"", "larger than"),
    "not-utf8": (4, b"a: \xff", "not UTF-8"),
}


def _send(method: str, route: str, body: str) -> dict[str, Any]:
    event = {
        "httpMethod": method,
        "resource": "/namespaces/{namespaceId}" + route,
        "pathParameters": {"namespaceId": "NS", **({"name": "revenue"} if "{name}" in route else {})},
        "body": body,
        "requestContext": {"authorizer": {"principalId": "caller", "email": "caller@example.com"}},
    }
    response: dict[str, Any] = dispatch(event, None)
    return response


@pytest.mark.parametrize("unreadable", list(UNREADABLE))
@pytest.mark.parametrize(("method", "route"), ROUTES)
def test_an_unreadable_body_answers_400(method: str, route: str, unreadable: str) -> None:
    assert _send(method, route, UNREADABLE[unreadable])["statusCode"] == 400


@pytest.mark.parametrize("unreadable", list(UNREADABLE_FILES))
@pytest.mark.parametrize("route", FILE_ROUTES)
def test_an_unreadable_file_answers_400(route: str, unreadable: str) -> None:
    answer = _send("POST", route, json.dumps({"content": UNREADABLE_FILES[unreadable]}))
    assert answer["statusCode"] == 400, answer


@pytest.mark.parametrize("upload", list(UNREADABLE_UPLOADS))
@pytest.mark.parametrize("route", FILE_ROUTES)
def test_an_unreadable_upload_answers_a_located_400(route: str, upload: str, monkeypatch: pytest.MonkeyPatch) -> None:
    size, data, reason = UNREADABLE_UPLOADS[upload]
    s3 = MagicMock()
    s3.get_object.return_value = {"ContentLength": size, "Body": io.BytesIO(data)}
    monkeypatch.setenv("OSI_BUCKET_NAME", "bucket")
    monkeypatch.setattr(import_osi, "_get_s3_client", lambda: s3)
    key = upload_key("NS", "caller@example.com", "0b6a4a9e-2f0e-4a59-9d7c-2b1f4f0d7a11", "file.yaml")
    answer = _send("POST", route, json.dumps({"s3Key": key}))
    assert answer["statusCode"] == 400, answer
    assert reason in answer["body"]


@pytest.mark.parametrize("data", ["[" * 100_000 + "]" * 100_000, "{"], ids=["nested-too-deep", "not-json"])
def test_an_ossie_extension_nested_too_deep_answers_400(data: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refused before the sources or the catalog are read."""
    monkeypatch.setattr(interchange, "_source_map", MagicMock(side_effect=AssertionError("the sources were read")))
    dataset = {"name": "d", "source": "s.t", "custom_extensions": [{"vendor_name": "COA", "data": data}]}
    document = {"version": "0.2.0.dev0", "name": "NS", "datasets": [dataset]}
    answer = _send("POST", "/import-metrics?documentFormat=ossie", json.dumps({"content": json.dumps(document)}))
    assert answer["statusCode"] == 400, answer
    assert json.loads(answer["body"])["code"] == "invalid_shape", answer


@pytest.mark.parametrize("depth", [900, 980, 2_000])
def test_a_metric_record_nested_too_deep_answers_400(depth: int) -> None:
    """JSON reads a record this deep within Python's recursion limit; what reads it next must not raise either."""
    nested = "[" * depth + "]" * depth
    content = '{"format": "coa-metric-records", "metrics": [{"name": "revenue", "x": ' + nested + "}]}"
    answer = _send("POST", "/import-metrics?documentFormat=metric-records", json.dumps({"content": content}))
    assert answer["statusCode"] == 400, answer


NON_TEXT_KEYS = {  # a null or number key beside a text key, both unknown members the route names
    "metric-records-file": (
        "/import-metrics?documentFormat=metric-records",
        "format: coa-metric-records\n~: 1\nextra: 2\n",
    ),
    "metric-records-record": (
        "/import-metrics?documentFormat=metric-records",
        "format: coa-metric-records\nmetrics:\n  - name: revenue\n    7: x\n    extra: y\n",
    ),
}


@pytest.mark.parametrize("case", list(NON_TEXT_KEYS))
def test_a_non_text_key_answers_400(case: str) -> None:
    route, content = NON_TEXT_KEYS[case]
    answer = _send("POST", route, json.dumps({"content": content}))
    assert answer["statusCode"] == 400, answer


def test_a_coa_native_file_with_a_null_key_is_refused_as_undeclared() -> None:
    """Refused before the catalog is touched; the route answers that refusal 400."""
    content = (
        "format: coa-native-governed-model\nschema: urn:coa:schema:governed-model:1\nformatVersion: 1\n"
        "documents: []\n~: 1\nextra: 2\n"
    )
    with pytest.raises(ModelError) as refused:
        coa_native.import_coa_native(content, MagicMock(), "NS", "caller")
    assert refused.value.code == UNDECLARED_FIELD
