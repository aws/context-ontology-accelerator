# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An import reads only an upload GetOsiUploadUrl minted for the same caller in the same namespace."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common.response import api_response
from coa_metrics.api import get_osi_upload_url, import_osi, interchange, metric_records
from coa_metrics.api.import_s3_key import IMPORT_S3_KEY_SCOPE_ERROR

from . import h2_recorder as h2
from .interchange_fixtures import dispatch

pytestmark = pytest.mark.unit

NS = h2.NS
ALICE = {"principalId": "alice", "email": "alice@example.com"}
BOB = {"principalId": "bob", "email": "bob@example.com"}
STAGED = [
    f"{NS}/imports/jobs/20261117T000000Z-0b6a4a9e-2f0e-4a59-9d7c-2b1f4f0d7a11.yaml",
    f"{NS}/imports/checkpoints/j/0",
]
SECRET_LINE = "hunter2-password: x: y"


def _event(resource: str, body: object, caller: dict[str, str], namespace: str = NS) -> dict[str, Any]:
    return {
        "httpMethod": "POST",
        "resource": resource,
        "pathParameters": {"namespaceId": namespace},
        "body": json.dumps(body),
        "requestContext": {"authorizer": dict(caller)},
    }


def _mint(caller: dict[str, str], filename: str = "m.yaml") -> dict[str, Any]:
    s3 = MagicMock()
    s3.generate_presigned_url.return_value = "https://s3.example.com/presigned"
    with (
        patch.object(get_osi_upload_url, "_get_s3_client", return_value=s3),
        patch.dict("os.environ", {"OSI_BUCKET_NAME": "bucket"}),
    ):
        response = dispatch(
            _event("/namespaces/{namespaceId}/import-osi/upload-url", {"filename": filename}, caller), None
        )
    return {"status": response["statusCode"], **json.loads(response["body"]), "presigned": s3.generate_presigned_url}


def _import_osi(key: str, caller: dict[str, str]) -> tuple[int, MagicMock]:
    read = MagicMock(return_value=api_response(404, {"message": "gone"}))
    with patch.object(import_osi, "_uploaded", read):
        response = import_osi.handler(_event("/namespaces/{namespaceId}/import-osi", {"s3Key": key}, caller), None)
    return response["statusCode"], read


@pytest.mark.real_metric_grants
def test_a_caller_whose_grant_permits_no_metric_gets_no_upload_url() -> None:
    with h2._caller([]):
        denied = _mint(ALICE)
    with h2._caller(["order_count"]):
        allowed = _mint(ALICE)
    assert (denied["status"], denied.get("message")) == (403, "Access denied")
    assert allowed["status"] == 200, allowed


def test_an_import_reads_only_an_upload_minted_for_its_own_caller() -> None:
    key = _mint(ALICE)["s3Key"]
    assert key.startswith(f"{NS}/imports/") and key.endswith("/m.yaml")
    status, read = _import_osi(key, BOB)
    assert status == 400
    read.assert_not_called()
    status, read = _import_osi(key, ALICE)
    assert status == 404
    read.assert_called_once_with(key)


@pytest.mark.parametrize("key", STAGED, ids=["staged-job-file", "checkpoint"])
def test_no_import_route_reads_the_service_s_staged_files(key: str) -> None:
    status, read = _import_osi(key, ALICE)
    assert status == 400
    read.assert_not_called()
    for route, module in (
        ("/namespaces/{namespaceId}/import-metrics?documentFormat=ossie", interchange),
        ("/namespaces/{namespaceId}/import-metrics?documentFormat=metric-records", metric_records),
    ):
        with patch.object(module, "_read_from_s3") as s3_read:
            response = dispatch(_event(route, {"s3Key": key}, ALICE), None)
        assert (response["statusCode"], json.loads(response["body"])["message"]) == (400, IMPORT_S3_KEY_SCOPE_ERROR)
        s3_read.assert_not_called()


def test_a_file_that_is_not_yaml_is_refused_without_repeating_its_lines() -> None:
    content = f"osi_spec_version: 1\n{SECRET_LINE}\n"
    response = import_osi.handler(_event("/namespaces/{namespaceId}/import-osi", {"content": content}, ALICE), None)
    assert response["statusCode"] == 400
    assert "hunter2" not in response["body"], response["body"]
    native = dispatch(
        _event("/namespaces/{namespaceId}/import-metrics?documentFormat=ossie", {"content": content}, ALICE), None
    )
    assert native["statusCode"] == 400 and "hunter2" not in native["body"], native["body"]
