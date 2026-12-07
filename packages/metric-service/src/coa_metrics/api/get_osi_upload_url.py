# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Get OSI Upload URL Lambda handler.

POST /namespaces/{namespaceId}/import-osi/upload-url → 200 OK

Generates a pre-signed S3 PUT URL for uploading large OSI YAML files.
After uploading, the client calls POST /import-osi with the returned s3Key.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

import structlog
from coa_common import resolve_region
from coa_common.logging import setup_logging
from coa_common.response import api_response, get_caller_identity
from coa_common.s3 import regional_s3_client

from coa_metrics import metric_grant
from coa_metrics.api.contract import FILENAME_MAX_LENGTH, FILENAME_MIN_LENGTH, check_string
from coa_metrics.api.import_s3_key import upload_key, upload_owner

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)

PRESIGN_EXPIRY_SECONDS = 900  # 15 minutes
ALLOWED_EXTENSIONS = {".yaml", ".yml"}

_s3_client: Any = None


def _get_s3_client() -> Any:
    global _s3_client  # noqa: PLW0603
    if _s3_client is None:
        _s3_client = regional_s3_client(resolve_region())
    return _s3_client


def _upload_owner(event: dict[str, Any], namespace: str) -> str | dict[str, Any]:
    """The identity the upload key is bound to, or the refusal for a caller no import could serve."""
    if not namespace:
        return api_response(400, {"message": "namespaceId is required"})
    try:
        grant = metric_grant.for_caller(event, namespace, "GetOsiUploadUrl")
    except metric_grant.GrantRefusedError as refused:
        return refused.response
    owner = upload_owner(event)
    if not owner or (grant.strict and grant.allowed is not None and not grant.allowed):  # it permits no metric
        return api_response(403, {"message": "Access denied"})
    return owner


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Generate a pre-signed S3 PUT URL for OSI YAML upload."""
    namespace = event.get("pathParameters", {}).get("namespaceId", "")
    caller = get_caller_identity(event)
    logger.info("get_osi_upload_url", namespace=namespace, caller=caller)

    owner = _upload_owner(event, namespace)
    if isinstance(owner, dict):
        return owner

    try:
        body = json.loads(event.get("body") or "null")
    except (ValueError, TypeError, RecursionError):  # a decode error, too many digits, too deep
        return api_response(400, {"message": "Invalid JSON in request body"})

    if body is None or not isinstance(body, dict):
        return api_response(400, {"message": "Request body is required"})

    filename = body.get("filename", "")
    if not filename:
        return api_response(400, {"message": "'filename' is required"})
    filename_error = check_string(filename, "filename", min_length=FILENAME_MIN_LENGTH, max_length=FILENAME_MAX_LENGTH)
    if filename_error:
        return api_response(400, {"message": filename_error})

    # Reject path traversal — filename must be a bare name with no separators
    if "/" in filename or "\\" in filename or filename != os.path.basename(filename):
        return api_response(400, {"message": "Invalid filename: must not contain path separators"})

    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        return api_response(
            400,
            {"message": f"Invalid file extension. Allowed: {sorted(ALLOWED_EXTENSIONS)}"},
        )

    bucket_name = os.environ.get("OSI_BUCKET_NAME", "")
    if not bucket_name:
        logger.error("OSI_BUCKET_NAME not configured")
        return api_response(500, {"message": "S3 bucket not configured"})

    upload_id = str(uuid.uuid4())
    s3_key = upload_key(namespace, owner, upload_id, filename)

    try:
        s3_client = _get_s3_client()
        upload_url = s3_client.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": bucket_name,
                "Key": s3_key,
                "ContentType": "application/x-yaml",
            },
            ExpiresIn=PRESIGN_EXPIRY_SECONDS,
        )
    except Exception as exc:
        logger.warning("presign_failed", error=type(exc).__name__)
        return api_response(500, {"message": "Failed to generate upload URL"})

    logger.info(
        "upload_url_generated",
        namespace=namespace,
        expires_in=PRESIGN_EXPIRY_SECONDS,
    )

    return api_response(
        200,
        {
            "uploadUrl": upload_url,
            "s3Key": s3_key,
            "expiresIn": PRESIGN_EXPIRY_SECONDS,
        },
    )
