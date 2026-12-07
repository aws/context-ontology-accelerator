# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deletion Pipeline — Stage 1: S3 Cleanup Lambda.

Invoked by the deletion Step Functions state machine.
Removes all S3 objects for the doc source: raw (upload sources), staging,
scan-results diagnostics, and Bedrock batch-inference input/output.

The DynamoDB record is deleted by the state machine itself (as a final
DynamoDeleteItem task) after all stages succeed, so that the record
remains available for status updates if any stage fails.
"""

from __future__ import annotations

import os
from typing import Any

import boto3
import structlog
from coa_common import resolve_region
from coa_common.constants import source_staging_prefix
from coa_common.logging import setup_logging

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)

_AWS_REGION: str = resolve_region()

_s3 = None


def _get_s3():
    global _s3
    if _s3 is None:
        _s3 = boto3.client("s3", region_name=_AWS_REGION)
    return _s3


def _delete_s3_prefix(bucket: str, prefix: str) -> int:
    """Delete every object version (and delete marker) under a prefix.

    The sources-data bucket is versioned; a plain delete only adds a delete marker
    and leaves prior versions in place. Returns the count of versions removed.
    """
    s3 = _get_s3()
    deleted = 0
    paginator = s3.get_paginator("list_object_versions")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        objects = [
            {"Key": entry["Key"], "VersionId": entry["VersionId"]}
            for entry in (*page.get("Versions", []), *page.get("DeleteMarkers", []))
        ]
        if objects:
            response = s3.delete_objects(Bucket=bucket, Delete={"Objects": objects})
            errors = response.get("Errors", [])
            if errors:
                raise RuntimeError(
                    f"S3 delete_objects partial failure: {len(errors)} objects failed "
                    f"(first error: {errors[0].get('Code')} {errors[0].get('Message')})"
                )
            deleted += len(response.get("Deleted", []))
    return deleted


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Step Functions task handler — cleanup S3 files only.

    Does NOT delete the DynamoDB record; the state machine does that last.
    """
    namespace_id: str = event["namespace_id"]
    doc_source_id: str = event["doc_source_id"]
    bucket_name: str = event["bucket_name"]
    source_type: str = event.get("source_type", "upload")
    s3_prefixes: list[str] = event.get("s3_prefixes", [])
    # Logged only: the workflow's own DynamoDB writes carry the deletion fence.
    deletion_run_id: str | None = event.get("deletion_run_id")

    logger.info(
        "s3_cleanup_started",
        namespace_id=namespace_id,
        doc_source_id=doc_source_id,
        deletion_run_id=deletion_run_id,
        source_type=source_type,
    )

    raw_deleted = 0

    # Only delete raw files from the platform bucket for "upload" type sources.
    # For "s3" type, raw files live in the customer's bucket — we don't touch those.
    if source_type == "upload":
        for prefix in s3_prefixes:
            # Enforce namespace isolation: only delete objects scoped to this namespace.
            # Prefixes are stored from user input and must be validated before use.
            if not prefix.startswith(f"{namespace_id}/"):
                raise ValueError(
                    f"S3 prefix '{prefix}' is not scoped to namespace '{namespace_id}'. Refusing to delete."
                )
            raw_deleted += _delete_s3_prefix(bucket_name, prefix)

    # Staging files are always in our bucket under {namespaceId}/staging/{docSourceId}/:
    # one {runId}/ sub-prefix per ingestion run plus, for a source
    # last ingested before run identity, the flat pre-run keys. Deleting the
    # source-level prefix removes every run's staging and the legacy keys alike.
    staging_prefix = source_staging_prefix(namespace_id, doc_source_id)
    staging_deleted = _delete_s3_prefix(bucket_name, staging_prefix)

    # Scan-result diagnostics reports written by preprocessing:
    # {namespaceId}/scan-results/{docSourceId}/. They carry the customer's full
    # object keys for every failed file, so they must not outlive the source.
    scan_results_prefix = f"{namespace_id}/scan-results/{doc_source_id}/"
    scan_results_deleted = _delete_s3_prefix(bucket_name, scan_results_prefix)

    # Bedrock batch-inference input/output: {namespaceId}/batch-inference/{docSourceId}/.
    # They are copies of the customer's extracted document text, so they must not
    # outlive the source.
    batch_inference_prefix = f"{namespace_id}/batch-inference/{doc_source_id}/"
    batch_inference_deleted = _delete_s3_prefix(bucket_name, batch_inference_prefix)

    logger.info(
        "s3_cleanup_complete",
        namespace_id=namespace_id,
        doc_source_id=doc_source_id,
        deletion_run_id=deletion_run_id,
        raw_deleted=raw_deleted,
        staging_deleted=staging_deleted,
        scan_results_deleted=scan_results_deleted,
        batch_inference_deleted=batch_inference_deleted,
    )

    return {
        "namespace_id": namespace_id,
        "doc_source_id": doc_source_id,
        "tenant_id": event["tenant_id"],
        "raw_objects_deleted": raw_deleted,
        "staging_objects_deleted": staging_deleted,
        "scan_results_objects_deleted": scan_results_deleted,
        "batch_inference_objects_deleted": batch_inference_deleted,
    }
