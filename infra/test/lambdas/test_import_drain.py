# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import runpy
from pathlib import Path
from unittest.mock import Mock

import boto3
import pytest

handler = runpy.run_path(str(Path(__file__).resolve().parents[2] / "lib/lambdas/import-drain/index.py"))["handler"]


def event(request):
    return {"RequestType": request, "ResourceProperties": {"Table": "jobs", "Format": "groupsJson"}}


@pytest.mark.parametrize("request_type", ["Create", "Update"])
def test_active_jobs_on_a_later_page_block_cutover(monkeypatch, request_type):
    client = Mock()
    monkeypatch.setattr(boto3, "client", lambda _: client)
    scan = client.get_paginator.return_value.paginate
    scan.return_value = [{"Count": 0}, {"Count": 1}]
    with pytest.raises(RuntimeError, match="drain active"):
        handler(event(request_type), None)
    client.get_paginator.assert_called_once_with("scan")
    assert scan.call_args.kwargs["ConsistentRead"]
    assert scan.call_args.kwargs["ExpressionAttributeValues"][":active"] == {"S": "IN_PROGRESS"}


def test_drained_jobs_can_proceed_and_an_unreadable_table_stops_cutover(monkeypatch):
    client = Mock()
    monkeypatch.setattr(boto3, "client", lambda _: client)
    pages = client.get_paginator.return_value.paginate
    pages.return_value = [{"Count": 0}, {"Count": 0}]
    assert handler(event("Create"), None) == {"PhysicalResourceId": "jobs"}
    pages.side_effect = RuntimeError("AccessDenied")
    with pytest.raises(RuntimeError, match="AccessDenied"):
        handler(event("Create"), None)


def test_delete_during_rollback_leaves_jobs_alone(monkeypatch):
    monkeypatch.setattr(boto3, "client", Mock(side_effect=AssertionError("unexpected AWS call")))
    assert handler({**event("Delete"), "PhysicalResourceId": "old"}, None) == {"PhysicalResourceId": "old"}
