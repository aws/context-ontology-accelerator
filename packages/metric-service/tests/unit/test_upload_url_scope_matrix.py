# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""More rows of the upload scope matrix (test_import_upload_scope.py has the first ones).

An import reads by key only an upload minted for the same caller in the same namespace.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common.response import api_response
from coa_metrics.api import import_osi, interchange, metric_records
from coa_metrics.api.import_s3_key import IMPORT_S3_KEY_SCOPE_ERROR, is_callers_upload, upload_key
from coa_metrics.neptune_client import MetricNeptuneClient

from . import h2_recorder as h2
from .interchange_fixtures import dispatch
from .test_import_upload_scope import ALICE, BOB, NS, _event, _mint
from .test_metric_authorization_matrix import OSI

pytestmark = pytest.mark.unit

OTHER_NS = "OTHER"
IMPORT_OSI = "/namespaces/{namespaceId}/import-osi"
IMPORT_METRICS = "/namespaces/{namespaceId}/import-metrics?documentFormat="
IMPORT_ROUTES = {
    "import-osi": (IMPORT_OSI, import_osi, "_uploaded"),
    "osi": (IMPORT_METRICS + "osi", import_osi, "_uploaded"),
    **{
        fmt: (IMPORT_METRICS + fmt, interchange, "_read_from_s3")
        for fmt in ("governed-documents", "ossie", "coa-native")
    },
    "metric-records": (IMPORT_METRICS + "metric-records", metric_records, "_read_from_s3"),
}


def _import(
    route: str, key: str, caller: dict[str, str], namespace: str = NS, read: MagicMock | None = None
) -> tuple[int, dict[str, Any], Any]:
    resource, module, reader = IMPORT_ROUTES[route]
    event = _event(resource, {"s3Key": key}, caller, namespace)
    read = read or MagicMock(side_effect=AssertionError("the upload was read"))
    with patch.object(module, reader, read):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"] or "{}"), read


@pytest.mark.real_metric_grants
@pytest.mark.parametrize(
    ("row", "status"),
    [
        (None, 200),
        ({"allowedMetrics": ["order_count"]}, 200),
        ({"allowedMetrics": []}, 403),
        ({"allowedMetrics": {"order_count"}}, 503),  # a DynamoDB String Set: unreadable, never unrestricted
    ],
    ids=["unrestricted", "restricted", "empty-allowlist", "unreadable-grant"],
)
def test_an_upload_url_needs_a_readable_grant_that_permits_a_metric(row: dict[str, Any] | None, status: int) -> None:
    with h2.grant_row(role="data-steward", **(row or {})):
        minted = _mint(ALICE)
    assert minted["status"] == status, minted
    assert ("uploadUrl" in minted) is (status == 200)
    if status != 200:
        minted["presigned"].assert_not_called()


@pytest.mark.real_metric_grants
def test_a_caller_without_an_identity_gets_no_upload_url() -> None:
    with h2._caller(None):
        minted = _mint({})
    assert (minted["status"], minted.get("message")) == (403, "Access denied")
    minted["presigned"].assert_not_called()


@pytest.mark.parametrize(
    "filename",
    [
        "../m.yaml",
        "a/b.yaml",
        "a\\b.yaml",
        ".yaml",
        "..yaml",
        "..",
        "m.txt",
        "m.yaml%00.txt",
        "m.yaml.exe",
        "m",
        "x" * 252 + ".yaml",
    ],
)
def test_an_upload_url_is_refused_for_anything_but_a_bare_yaml_file_name(filename: str) -> None:
    minted = _mint(ALICE, filename)
    assert minted["status"] == 400, minted
    minted["presigned"].assert_not_called()


@pytest.mark.parametrize("filename", ["m.yml", "M.YAML", "a..yaml", "rlo-\u202elmy.yaml", "x" * 250 + ".yaml"])
def test_a_minted_key_is_the_caller_s_own_whatever_the_file_name(filename: str) -> None:
    minted = _mint(ALICE, filename)
    if "\u202e" in filename and minted["status"] == 400:
        return  # refusing a bidirectional override is a safe answer too
    assert minted["status"] == 200, minted
    key = minted["s3Key"]
    upload_id = key.removesuffix("/" + filename).rsplit("/", 1)[-1]
    assert key == upload_key(NS, ALICE["email"], str(uuid.UUID(upload_id)), filename)
    assert is_callers_upload(key, NS, ALICE["email"]) and not is_callers_upload(key, NS, BOB["email"])
    assert minted["presigned"].call_args.kwargs["Params"]["Key"] == key


@pytest.mark.parametrize("route", IMPORT_ROUTES)
def test_the_caller_s_own_upload_is_read_on_every_import_route(route: str) -> None:
    key = _mint(ALICE)["s3Key"]
    _, _, read = _import(route, key, ALICE, read=MagicMock(return_value=api_response(404, {"message": "gone"})))
    read.assert_called_once_with(key)


def _assert_refused_unread(route: str, key: str, caller: dict[str, str], namespace: str = NS) -> None:
    status, body, read = _import(route, key, caller, namespace)
    assert (status, body["message"]) == (400, IMPORT_S3_KEY_SCOPE_ERROR), body
    read.assert_not_called()


@pytest.mark.parametrize("route", IMPORT_ROUTES)
@pytest.mark.parametrize(
    ("caller", "namespace"), [(BOB, NS), (ALICE, OTHER_NS)], ids=["another-caller", "same-caller-other-namespace"]
)
def test_an_upload_minted_for_another_caller_or_namespace_is_refused(
    caller: dict[str, str], namespace: str, route: str
) -> None:
    _assert_refused_unread(route, _mint(ALICE)["s3Key"], caller, namespace)


FORGED: dict[str, Callable[[str, str], str]] = {
    "nested": lambda own, uid: f"{own}{uid}/nested/m.yaml",
    "not-a-uuid": lambda own, uid: f"{own}not-a-uuid/m.yaml",
    "upper-case-uuid": lambda own, uid: f"{own}{uid.upper()}/m.yaml",
    "no-file-name": lambda own, uid: f"{own}{uid}/",
    "dot-dot-to-jobs": lambda own, uid: f"{own}../jobs/20261117T000000Z-{uid}.yaml",
    "dot-dot-after-file": lambda own, uid: f"{own}{uid}/m.yaml/../../../jobs/x.yaml",
    "prefix-extended": lambda own, uid: own.rstrip("/") + f"x/{uid}/m.yaml",
}


@pytest.mark.parametrize("route", IMPORT_ROUTES)
@pytest.mark.parametrize("forged", FORGED)
def test_a_key_made_up_under_the_caller_s_own_prefix_is_refused(route: str, forged: str) -> None:
    upload_id = str(uuid.uuid4())
    own = upload_key(NS, ALICE["email"], upload_id, "m.yaml").removesuffix(f"{upload_id}/m.yaml")
    key = FORGED[forged](own, upload_id)
    assert not is_callers_upload(key, NS, ALICE["email"])
    _assert_refused_unread(route, key, ALICE)


@pytest.mark.real_metric_grants
@pytest.mark.parametrize("route", IMPORT_ROUTES)
def test_an_import_by_key_without_a_caller_identity_reads_nothing(route: str) -> None:
    with h2._caller(None):
        key = _mint(ALICE)["s3Key"]
        status, body, read = _import(route, key, {})
    assert status == 403, body
    read.assert_not_called()


@pytest.mark.real_metric_grants
@pytest.mark.parametrize("resource", [IMPORT_OSI, IMPORT_METRICS + "osi"], ids=["import-osi", "import-metrics"])
def test_an_upload_replaced_after_admission_is_authorized_again_on_what_is_read(resource: str) -> None:
    with h2.built("sql-metrics-mixed"), h2._caller(["total_revenue"]):
        key = _mint(ALICE)["s3Key"]
        before = MetricNeptuneClient().get_metric(NS, "avg_order_value")
        assert before is not None
        reads = iter([OSI.format(name="total_revenue"), OSI.format(name="avg_order_value")])
        with patch.object(import_osi, "_uploaded", side_effect=lambda _: next(reads)) as read:
            response = dispatch(_event(resource, {"s3Key": key}, ALICE), None)
        after = MetricNeptuneClient().get_metric(NS, "avg_order_value")
    assert read.call_count == 2
    assert (response["statusCode"], json.loads(response["body"])["message"]) == (403, "Access denied")
    assert after == before
