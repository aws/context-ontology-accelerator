# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Jobs retain admission metadata; work without a trusted owner fails closed after upgrade."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics import metric_grant
from coa_metrics.api import import_job_store
from coa_metrics.api.import_job_store import create_job

from . import previous_release

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

NS = "ns-1"
GRANT = {"allowedMetrics": ["revenue"], "strict": True}
SRC = Path(import_job_store.__file__).resolve().parents[1]


def _created(**kwargs: Any) -> dict[str, Any]:
    table = MagicMock()
    with patch.object(import_job_store, "_get_table", return_value=table):
        create_job(NS, "ns-1/imports/jobs/source.yaml", 2, caller_context={"sub": "owner"}, **kwargs)
    return table.put_item.call_args.kwargs["Item"]


def test_create_job_requires_the_grant() -> None:
    with patch.object(import_job_store, "_get_table", return_value=MagicMock()), pytest.raises(TypeError):
        create_job(NS, "ns-1/imports/jobs/source.yaml", 2)  # type: ignore[call-arg]


def test_create_job_writes_the_grant_beside_the_job_schema() -> None:
    item = _created(metric_grant=GRANT)
    assert (item["metricGrant"], item["jobSchema"]) == (GRANT, 2)


def _writers(tree: ast.AST) -> set[str]:
    """The functions of ``tree`` that call ``put_item``."""
    found = set()
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            for node in ast.walk(function):
                if isinstance(node, ast.Attribute) and node.attr == "put_item":
                    found.add(function.name)
    return found


def test_create_job_is_the_only_writer_of_a_job_item() -> None:
    """No other function of the job store puts an item, and no other module reaches the job table."""
    store = Path(import_job_store.__file__)
    assert _writers(ast.parse(store.read_text(encoding="utf-8"))) == {"create_job"}
    reaching = []
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if path != store and ("import_job_store._get_table" in text or "IMPORT_JOBS_TABLE" in text):
            reaching.append(path.relative_to(SRC).as_posix())
    assert reaching == []


@pytest.mark.parametrize(
    ("job", "allowed"),
    [
        ({}, frozenset()),
        ({"jobSchema": 2}, frozenset()),
        ({"jobSchema": 2, "metricGrant": GRANT}, frozenset()),
        ({"metricGrant": GRANT}, frozenset()),
    ],
    ids=["previous-release-job", "schema-without-grant", "this-release-job", "grant-without-schema"],
)
def test_for_job_without_an_owner_refuses_every_record_shape(
    job: dict[str, Any], allowed: frozenset[str] | None
) -> None:
    grant = metric_grant.for_job(job, NS, "ImportOsi")
    assert (grant.allowed, grant.strict) == (allowed, True)


def test_the_previous_release_reads_a_job_this_release_writes() -> None:
    previous = previous_release.load("import_job_store")
    item = _created(metric_grant=GRANT)
    assert previous.job_metrics_total(item) == 2
    assert previous.job_chunk_size(item) == 50
    assert previous.job_next_offset(item) == 0
    assert previous.job_progress_frontier(item) == 0
    assert previous.job_has_active_offset_claim(item) is False

    get_import_job = previous_release.load("get_import_job")
    with patch.object(get_import_job, "get_job", return_value=item):
        response = get_import_job.handler({"pathParameters": {"namespaceId": NS, "jobId": item["jobId"]}}, None)
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["jobId"] == item["jobId"] and not {"metricGrant", "jobSchema"} & set(body)
    assert "allowedMetrics" not in response["body"]


def test_a_job_the_previous_release_writes_during_a_rollback_requires_resubmission() -> None:
    previous = previous_release.load("import_job_store")
    table = MagicMock()
    with patch.object(previous, "_get_table", return_value=table):
        previous.create_job(NS, "ns-1/imports/jobs/source.yaml", 2)
    item = table.put_item.call_args.kwargs["Item"]
    assert not {"metricGrant", "jobSchema"} & set(item)
    grant = metric_grant.for_job(item, NS, "ImportOsi")
    assert (grant.allowed, grant.strict) == (frozenset(), True)
