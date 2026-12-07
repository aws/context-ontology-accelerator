# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A queued import's job holds a bounded list of warnings, so a warnings-heavy file still answers 202.

The job is one DynamoDB item (at most 400 KB). Every queued OSI import keeps its file's parse warnings and each
chunk's own on that item, so a file with thousands of warnings made the item too large and the submit raised. The job
now keeps the first warnings, each cut to a bounded length, counts them all, and GetImportJob names how many more there
were.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from coa_metrics.api import get_import_job, import_osi
from coa_metrics.api.import_job_store import (
    MetricDisposition,
    OffsetPlan,
    OffsetPlanEntry,
    chunk_warnings_budget,
    claim_job_offset,
    finalize_job_offset,
    store_job_offset_plan,
    stored_warnings,
)
from coa_metrics.api.import_osi import StagedImportSource

from .test_async_import import _read_import_job, _seed_import_job, moto_import_jobs_table  # noqa: F401

pytestmark = pytest.mark.unit

QUEUE = "https://sqs.example.com/queue"
STORED = 100  # the warnings a job keeps


def _file_warning_on_every_metric(count: int) -> str:
    """An OSI file whose every metric repeats a key: one parse warning per metric."""
    lines = ['osi_spec_version: "1.0"', "metrics:"]
    for i in range(count):
        lines += [
            f"  - name: metric_{i}",
            f"    description: first description of metric {i}",
            f"    description: second description of metric {i}",
            "    expression:",
            "      dialects:",
            "        - dialect: ANSI_SQL",
            f'          expression: "SELECT COUNT(*) AS m{i} FROM orders"',
        ]
    return "\n".join(lines) + "\n"


def _submit(content: str) -> dict[str, Any]:
    staged = StagedImportSource(key="ns-1/imports/jobs/staged.yaml", version_id="source-version")
    event = {"pathParameters": {"namespaceId": "ns-1"}, "body": json.dumps({"content": content}), "headers": {}}
    with (
        patch.object(import_osi, "_IMPORT_QUEUE_URL", QUEUE),
        patch.object(import_osi, "_write_to_s3", return_value=staged),
        patch.object(import_osi, "_get_sqs", return_value=MagicMock()),
    ):
        response: dict[str, Any] = import_osi.handler(event, None)
    return response


def test_a_queued_import_with_thousands_of_warnings_answers_202_with_a_bounded_job(moto_import_jobs_table) -> None:  # noqa: F811
    """4,500 warnings (about 450 KB) once raised a DynamoDB ValidationException; the job now keeps the first."""
    response = _submit(_file_warning_on_every_metric(4500))
    assert response["statusCode"] == 202, response
    job_id = json.loads(response["body"])["jobId"]
    item = _read_import_job(moto_import_jobs_table, {"PK": "NS#ns-1", "SK": f"IMPORT#{job_id}"})
    assert len(item["warnings"]) == STORED and item["warningsTotal"] == 4500
    answer = get_import_job.handler({"pathParameters": {"namespaceId": "ns-1", "jobId": job_id}}, None)
    warnings = json.loads(answer["body"])["warnings"]
    assert warnings[:-1] == item["warnings"]
    assert warnings[-1] == f"and {4500 - STORED} more warnings not stored"


def test_a_chunk_stores_its_share_of_the_warnings_and_counts_them_all(moto_import_jobs_table) -> None:  # noqa: F811
    key = _seed_import_job(moto_import_jobs_table, "j-many", metricsTotal=2)
    plan = OffsetPlan(
        offset=0,
        entries=(
            OffsetPlanEntry(name="a", disposition=MetricDisposition.CREATE),
            OffsetPlanEntry(name="b", disposition=MetricDisposition.CREATE),
        ),
    )
    claim = claim_job_offset("ns-1", "j-many", offset=0, end_offset=2, chunk_size=50, lease_seconds=60)
    assert claim.token is not None
    assert store_job_offset_plan("ns-1", "j-many", offset=0, claim_token=claim.token, plan=plan)
    warnings = [f"Metric 'a': warning {i}" for i in range(40)]
    assert finalize_job_offset(
        "ns-1",
        "j-many",
        offset=0,
        claim_token=claim.token,
        metrics_processed=2,
        metrics_created=2,
        metrics_updated=0,
        warnings=warnings,
        warnings_stored=10,
        mark_job_completed=True,
    )
    item = _read_import_job(moto_import_jobs_table, key)
    assert item["warnings"] == warnings[:10] and item["warningsTotal"] == 40


def test_kept_warnings_are_cut_by_bytes_not_characters() -> None:
    kept = stored_warnings(["\U0001f600" * 500] * STORED, STORED)
    assert len(kept) == STORED
    assert all(len(w.encode("utf-8")) <= 500 for w in kept)
    assert all(w.endswith("…") for w in kept)


def test_a_chunk_keeps_its_share_of_the_errors_and_the_job_names_how_many_more(
    moto_import_jobs_table,  # noqa: F811
) -> None:
    key = _seed_import_job(moto_import_jobs_table, "j-errors", metricsTotal=2)
    plan = OffsetPlan(
        offset=0,
        entries=(
            OffsetPlanEntry(name="a", disposition=MetricDisposition.CREATE),
            OffsetPlanEntry(name="b", disposition=MetricDisposition.CREATE),
        ),
    )
    claim = claim_job_offset("ns-1", "j-errors", offset=0, end_offset=2, chunk_size=50, lease_seconds=60)
    assert claim.token is not None
    assert store_job_offset_plan("ns-1", "j-errors", offset=0, claim_token=claim.token, plan=plan)
    errors = [f"Metric 'a': error {i} " + "x" * 600 for i in range(200)]
    assert finalize_job_offset(
        "ns-1",
        "j-errors",
        offset=0,
        claim_token=claim.token,
        metrics_processed=2,
        metrics_created=0,
        metrics_updated=0,
        errors=errors,
        warnings_stored=10,
        mark_job_completed=True,
    )
    item = _read_import_job(moto_import_jobs_table, key)
    assert len(item["errors"]) == 10
    assert all(len(e.encode("utf-8")) <= 500 for e in item["errors"])
    answer = get_import_job.handler({"pathParameters": {"namespaceId": "ns-1", "jobId": "j-errors"}}, None)
    assert json.loads(answer["body"])["errors"][-1] == "and 190 more errors not stored"


def test_a_job_the_store_refuses_to_create_answers_503(moto_import_jobs_table) -> None:  # noqa: F811
    refused = ClientError({"Error": {"Code": "ValidationException", "Message": "too large"}}, "PutItem")
    with patch("coa_metrics.api.import_job_store.create_job", side_effect=refused):
        response = _submit(_file_warning_on_every_metric(2))
    assert response["statusCode"] == 503, response
    assert "retry later" in json.loads(response["body"])["message"]


def test_an_s3_outage_while_staging_a_queued_import_answers_503(moto_import_jobs_table) -> None:  # noqa: F811
    unreachable = EndpointConnectionError(endpoint_url="https://s3.us-west-2.amazonaws.com")
    event = {
        "pathParameters": {"namespaceId": "ns-1"},
        "body": json.dumps({"content": _file_warning_on_every_metric(1)}),
    }
    with (
        patch.object(import_osi, "_IMPORT_QUEUE_URL", QUEUE),
        patch.object(import_osi, "_write_to_s3", side_effect=unreachable),
    ):
        response = import_osi.handler(event, None)
    assert response["statusCode"] == 503, response
    assert "retry later" in json.loads(response["body"])["message"]


@pytest.mark.parametrize("metrics_total", [2, 4_999, 5_001, 1_000_000])
def test_the_chunks_share_one_job_s_worth_and_the_first_chunk_of_a_large_job_keeps_its_errors(
    metrics_total: int,
) -> None:
    """A 5,001-metric job has 101 chunks of 50; each must not get a share of 0, or the job keeps no error text."""
    shares = [chunk_warnings_budget(metrics_total, 50, offset=o) for o in range(0, metrics_total, 50)]
    assert sum(shares) == STORED
    assert shares[0] >= 1
