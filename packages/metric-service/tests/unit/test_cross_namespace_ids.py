# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An id taken from another namespace, or another user's job id, reads as an absent one.

Only DynamoDB is replaced (an in-memory table for jobs, a stub for grants); governed objects persist on local SPARQL.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics, get_import_job, import_job_store, metric_api_handler
from coa_metrics.neptune_client import _metric_uri

from .test_allowed_metrics import _grants
from .test_allowed_metrics import _rrm as _rrm  # noqa: F401
from .test_d1_deletes_clean_up import _Registry
from .test_d1_governed_delete_grants import _metric_id, _segment_id
from .test_governed_import_grants import _workspace
from .test_governed_store import neptune  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants, pytest.mark.usefixtures("neptune")]

A, B = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
OWNER = {"sub": "owner-sub", "userId": "owner@example.com", "email": "owner@example.com", "groups": "analysts"}
OTHER = {"sub": "other-sub", "userId": "other@example.com", "email": "other@example.com", "groups": "analysts"}
MADE_UP_JOB = "33333333-3333-4333-8333-333333333333"
MADE_UP_SEGMENT = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
SEGMENT = "/namespaces/{namespaceId}/segments/{segmentId}"
METRIC = "/namespaces/{namespaceId}/metrics/{name}"
JOB = "/namespaces/{namespaceId}/import-jobs/{jobId}"


class _Table:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}

    def put_item(self, Item: dict[str, Any], **_: Any) -> dict[str, Any]:  # noqa: N803  (boto3's name)
        self.items[(Item["PK"], Item["SK"])] = dict(Item)
        return {}

    def get_item(self, Key: dict[str, str], **_: Any) -> dict[str, Any]:  # noqa: N803
        item = self.items.get((Key["PK"], Key["SK"]))
        return {"Item": dict(item)} if item else {}


def _row(namespace: str, **fields: Any) -> dict[str, Any]:
    return {"resourceId": namespace, "role": "data-analyst", **fields}


def _handle(
    method: str, resource: str, path: dict[str, str], caller: dict[str, str] = OWNER, **extra: Any
) -> dict[str, Any]:
    event = {"httpMethod": method, "resource": resource, "pathParameters": path, **extra}
    event["requestContext"] = {"authorizer": dict(caller)}
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Registry()):
        return metric_api_handler.handler(event, None)


def _poll(namespace: str, job_id: str, caller: dict[str, str]) -> dict[str, Any]:
    return _handle("GET", JOB, {"namespaceId": namespace, "jobId": job_id}, caller)


@pytest.fixture
def jobs() -> Any:
    table = _Table()
    with (
        patch.object(import_job_store, "_get_table", return_value=table),
        patch.object(get_import_job, "get_job", import_job_store.get_job),
    ):
        yield table


def _job(namespace: str, owner: dict[str, str], allowed: list[str] | None) -> str:
    job = import_job_store.create_job(
        namespace,
        f"{namespace}/imports/jobs/x.yaml",
        3,
        metric_grant={"allowedMetrics": allowed, "strict": True},
        caller_context=owner,
        warnings=["a warning naming secret_metric"],
    )
    return str(job["jobId"])


@pytest.mark.parametrize("allowed", [None, ["revenue"]], ids=["unrestricted", "restricted"])
def test_another_namespace_s_job_id_is_not_found(jobs: Any, allowed: list[str] | None) -> None:
    job_id = _job(B, OWNER, allowed)
    grant = _row(A) if allowed is None else _row(A, allowedMetrics=allowed)
    with _grants(grant, {**grant, "resourceId": B}):
        assert _poll(B, job_id, OWNER)["statusCode"] == 200
        hidden, absent = _poll(A, job_id, OWNER), _poll(A, MADE_UP_JOB, OWNER)
    assert hidden == absent and hidden["statusCode"] == 404
    assert "secret_metric" not in hidden["body"]


def test_a_restricted_caller_cannot_poll_another_user_s_job_in_the_same_namespace(jobs: Any) -> None:
    job_id = _job(A, OWNER, ["revenue"])
    with _grants(_row(A, allowedMetrics=["revenue"])):
        assert _poll(A, job_id, OWNER)["statusCode"] == 200
        hidden, absent = _poll(A, job_id, OTHER), _poll(A, MADE_UP_JOB, OTHER)
    assert hidden == absent and hidden["statusCode"] == 404


def _segment_call(method: str, namespace: str, segment_id: str) -> tuple[int, Any]:
    response = _handle(method, SEGMENT, {"namespaceId": namespace, "segmentId": segment_id})
    return response["statusCode"], json.loads(response["body"] or "null")


def _without(answer: tuple[int, Any], segment_id: str) -> tuple[int, str]:
    return answer[0], json.dumps(answer[1]).replace(segment_id, "<id>")


@pytest.mark.parametrize("method", ["GET", "DELETE"])
@pytest.mark.parametrize("grant", [{}, {"allowedMetrics": ["real", "revenue"]}], ids=["unrestricted", "restricted"])
def test_another_namespace_s_segment_id_is_not_found_and_stays(method: str, grant: dict[str, Any]) -> None:
    _workspace(A)
    other = _workspace(B)
    theirs = _segment_id(other, B, "real")
    with _grants(_row(A, **grant), _row(B, **grant)):
        assert _segment_call("GET", B, theirs)[0] == 200
        hidden, absent = _segment_call(method, A, theirs), _segment_call(method, A, MADE_UP_SEGMENT)
        assert _without(hidden, theirs) == _without(absent, MADE_UP_SEGMENT)
        assert hidden[0] == 404, hidden
        assert _segment_call("GET", B, theirs)[0] == 200


def _get_metric(name: str) -> int:
    path = {"namespaceId": A, "name": name}
    return int(_handle("GET", METRIC, path, queryStringParameters={"view": "models"})["statusCode"])


def test_a_grant_naming_another_namespace_s_metric_authorizes_nothing_here() -> None:
    ours = _metric_id(_workspace(A), A, "revenue")
    theirs = _metric_id(_workspace(B), B, "revenue")
    assert ours != theirs
    for foreign in (f"{B}:revenue", _metric_uri(B, "revenue"), theirs):
        with _grants(_row(A, allowedMetrics=[foreign])):
            assert _get_metric("revenue") == 404, foreign
    for own in (f"{A}:revenue", _metric_uri(A, "revenue"), ours, "revenue"):
        with _grants(_row(A, allowedMetrics=[own])):
            assert _get_metric("revenue") == 200, own
