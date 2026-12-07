# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Get Import Job Lambda handler.

GET /namespaces/{namespaceId}/import-jobs/{jobId} → 200 OK

Returns the current status and progress of an async import job.
"""

from __future__ import annotations

import os
from typing import Any

import structlog
from coa_common.logging import setup_logging
from coa_common.response import api_response

from coa_metrics import metric_grant
from coa_metrics.api.contract import JOB_ID_MAX_LENGTH, JOB_ID_MIN_LENGTH, check_string
from coa_metrics.api.import_job_store import get_job

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)


@metric_grant.guarded("GetImportJob")
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """API Gateway proxy-integration Lambda handler."""
    namespace_id = event.get("pathParameters", {}).get("namespaceId", "")
    job_id = event.get("pathParameters", {}).get("jobId", "")
    logger.info("get_import_job", namespace=namespace_id, job_id=job_id)

    if not job_id:
        return api_response(400, {"message": "jobId is required"})
    job_id_error = check_string(job_id, "jobId", min_length=JOB_ID_MIN_LENGTH, max_length=JOB_ID_MAX_LENGTH)
    if job_id_error:
        return api_response(400, {"message": job_id_error})

    grant = metric_grant.for_caller(event, namespace_id, "GetImportJob")
    job = get_job(namespace_id, job_id)
    restricted = (grant.strict and grant.allowed is not None) or bool(grant.data_profile)
    if not job or (restricted and not _readable_job(job, event, grant)):
        return api_response(404, {"message": "Import job not found"})

    return api_response(
        200,
        {
            "jobId": job["jobId"],
            "status": job["status"],
            "metricsTotal": int(job.get("metricsTotal", 0)),
            "metricsProcessed": int(job.get("metricsProcessed", 0)),
            "metricsCreated": int(job.get("metricsCreated", 0)),
            "metricsUpdated": int(job.get("metricsUpdated", 0)),
            "errors": _restricted_diagnostics(job, "errors") if restricted else _answered(job, "errors"),
            "warnings": _restricted_diagnostics(job, "warnings") if restricted else _answered(job, "warnings"),
        },
    )


def _principal(context: Any) -> str | None:
    """A trusted scalar user identity; shared group membership or an email is not job ownership."""
    if isinstance(context, dict):
        for key in ("sub", "userId", "principalId"):
            value = context.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _readable_job(job: dict[str, Any], event: dict[str, Any], grant: metric_grant.MetricGrant) -> bool:
    """Prove this owner's whole strictly admitted scope is still granted before exposing progress.

    Every target was checked against the admission scope before a schema-2 job was queued. Requiring that entire
    scope remains granted is conservative when an unused permission was revoked, but does not need an unbounded
    target list in the job record or a second read of its source document.
    """
    caller = _principal((event.get("requestContext") or {}).get("authorizer"))
    if not caller or caller != _principal(job.get("grantCaller")) or job.get("jobSchema") != 2:
        return False
    if grant.allowed is None or not grant.strict:
        return True  # Data restrictions still withhold diagnostics, which have no table or column provenance.
    record = job.get("metricGrant")
    if not isinstance(record, dict) or record.get("strict") is not True:
        return False
    allowed = record.get("allowedMetrics")
    return (
        isinstance(allowed, list)
        and bool(allowed)
        and all(isinstance(name, str) and grant.permits(name) for name in allowed)
    )


def _restricted_diagnostics(job: dict[str, Any], member: str) -> list[str]:
    """Free-text diagnostics lack per-metric provenance, even when the job's progress is readable."""
    count = max(len(job.get(member, [])), int(job.get(f"{member}Total", 0)))
    return [f"Import reported {count} {member}; details are withheld for restricted callers"] if count else []


def _answered(job: dict[str, Any], member: str) -> list[str]:
    """The ``member`` (warnings or errors) the job kept, then how many more it counted but did not keep."""
    kept = list(job.get(member, []))
    more = int(job.get(f"{member}Total", 0)) - len(kept)
    return [*kept, f"and {more} more {member} not stored"] if more > 0 else kept
