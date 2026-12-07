# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pre-processing - first step in the Context Ontology Accelerator unstructured ingestion pipeline.

Reads files from one or more source S3 prefixes (our bucket or cross-account),
converts each to clean text based on format, writes the processed content plus
a JSON metadata sidecar to the staging prefix in our bucket, and records summary
statistics.

Runs as a Fargate task through ``main``. ``handler`` keeps the event/context
signature of the Lambda it replaced.

Staging key layout preserves the full source key path to avoid collisions when
multiple prefixes contain files with the same name, under one prefix per
ingestion run, so a later run never
reads text that an earlier, stopped or failed run staged:
  source key:  reports/2024/summary.pdf
  staging key: <ns>/staging/<ds>/<run>/reports/2024/summary.txt
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

import boto3
from botocore.exceptions import ClientError
from coa_common import async_boto_config
from coa_common.bedrock import make_bedrock_runtime_client
from coa_common.config import resolve_region
from coa_common.constants import (
    DEFAULT_MAX_FILE_SIZE_MB,
    DEFAULT_PDF_TEXT_EXTRACTION,
    DEFAULT_VISION_MODEL_ID,
    MAX_VISION_PAGES_PER_SOURCE,
    RUN_FENCE_CONDITION,
    RUN_FENCE_NAMES,
    RUN_TAG_GENERATION,
    RUN_TAG_RUN_ID,
    SAFE_ID_RE,
    SUPPORTED_EXTENSIONS,
    PdfTextExtraction,
    bucket_grants_namespace,
    bucket_namespace_tag_key,
    run_fence_values,
    run_staging_prefix,
    staged_document_key,
    validate_id,
    validate_s3_prefix,
)
from coa_common.dao import DynamoDBDAO
from coa_common.s3 import (
    get_bucket_tags,
    get_object_metadata_and_tags,
    get_s3_client,
    list_objects,
    parse_bucket_from_arn,
    read_file_bytes,
    upload_file,
)
from coa_common.s3 import (
    upload_json as upload_metadata,
)
from coa_control_plane_server.models.source_status import SourceStatus

from coa_sources.client_errors import client_safe_error
from coa_sources.documents.preprocessing.processors import (
    _PROCESSORS,
    get_page_count,
    process_pdf,
    vision_concurrency,
    vision_page_limit,
)
from coa_sources.documents.preprocessing.vision_usage import VisionUsage, publish_vision_usage

#: Attributes ``logging`` puts on every record. Anything outside this set arrived
#: through ``extra=`` and is therefore ours to emit.
_LOG_RECORD_BUILTINS = frozenset(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {
    "message",
    "asctime",
    "taskName",
}


class _JsonFormatter(logging.Formatter):
    """Emit each log record as a single JSON line, with every ``extra=`` field."""

    def format(self, record: logging.LogRecord) -> str:
        log_entry: dict[str, Any] = {
            "timestamp": self.formatTime(record),
            "level": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
        }
        for key, val in record.__dict__.items():
            if key in _LOG_RECORD_BUILTINS or key.startswith("_") or val is None:
                continue
            log_entry[key] = val
        if record.exc_info and record.exc_info[1]:
            log_entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_entry, default=str)


_handler = logging.StreamHandler()
_handler.setFormatter(_JsonFormatter())

logger = logging.getLogger()
logger.handlers.clear()
logger.addHandler(_handler)
logger.setLevel(logging.INFO)


def _require_env(key: str) -> str:
    """Return the value of a required environment variable, or raise at import time."""
    value = os.environ.get(key)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {key}. Check the task definition.")
    return value


try:
    _MAX_FILE_SIZE_MB = int(os.environ.get("MAX_FILE_SIZE_MB", str(DEFAULT_MAX_FILE_SIZE_MB)))
    if _MAX_FILE_SIZE_MB <= 0:
        raise ValueError("MAX_FILE_SIZE_MB must be a positive integer")
except ValueError as _e:
    logger.warning(
        "Invalid MAX_FILE_SIZE_MB value, falling back to default %d MB: %s",
        DEFAULT_MAX_FILE_SIZE_MB,
        _e,
    )
    _MAX_FILE_SIZE_MB = DEFAULT_MAX_FILE_SIZE_MB

MAX_FILE_SIZE_BYTES = _MAX_FILE_SIZE_MB * 1024 * 1024

# Validate required env vars at cold start so misconfiguration fails immediately
_BUCKET_NAME = _require_env("BUCKET_NAME")
_DOC_SOURCES_TABLE = _require_env("DOC_SOURCES_TABLE")
_ROLE_PREFIX = os.environ.get("CROSS_ACCOUNT_ROLE_PREFIX", "coa")

# Cap on the per-file issue entries stored inline in the source's DynamoDB item.
# The full list is unbounded and could pass DynamoDB's 400 KB item limit.
_ISSUES_PREVIEW_MAX = 20

# The preview bounds per-entry bytes too: an error reason is str(exc) (unbounded)
# and filename is the full S3 key, so both are capped. The full text stays in the
# S3 report.
_PREVIEW_FILENAME_MAX = 256
_PREVIEW_REASON_MAX = 500

# The page-boundary and failed-page comments the PDF processors write. They are
# not document content: a PDF whose every page failed holds nothing else.
# Anchored to whole lines, where the processors always write them, so a long
# line of model output cannot make the match quadratic. The payload stops at the
# first ``-->``, so marker text inside a line, or after a marker that opens it,
# is left alone; a model-written line that is exactly a marker still matches.
_PIPELINE_PAGE_MARKER_RE = re.compile(r"^<!-- (?:coa-page: \d+|page \d+:(?:(?!-->)[^\n])*?) -->$", re.MULTILINE)


def _bounded_issues(issues: list[dict[str, str]], *, namespace_id: str, doc_source_id: str) -> dict[str, Any]:
    """Bound the issues list stored on the source record.

    Returns a capped ``issues_preview`` inline, an ``issues_truncated`` flag, and,
    only when truncated, an ``issues_s3_key`` for the complete report (written
    best-effort). ``issues_s3_key`` is an empty string, never null, when absent.
    """
    preview = [
        {
            "filename": i.get("filename", "")[:_PREVIEW_FILENAME_MAX],
            "type": i.get("type", ""),
            "reason": i.get("reason", "")[:_PREVIEW_REASON_MAX],
        }
        for i in issues[:_ISSUES_PREVIEW_MAX]
    ]
    truncated = len(issues) > _ISSUES_PREVIEW_MAX
    s3_key = ""
    # Persist the full report only when truncated and the ids are safe for an S3
    # key (no path separators).
    if truncated and SAFE_ID_RE.match(namespace_id) and SAFE_ID_RE.match(doc_source_id):
        # Millisecond precision + a short random suffix so two scans of one
        # source in the same second cannot overwrite each other's report.
        key = (
            f"{namespace_id}/scan-results/{doc_source_id}/{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}-issues.json"
        )
        try:
            get_s3_client().put_object(
                Bucket=_BUCKET_NAME,
                Key=key,
                Body=json.dumps(issues).encode("utf-8"),
                ContentType="application/json",
            )
            s3_key = key
        except Exception as exc:
            # Best-effort: never fail the job over a diagnostics write, but log the
            # error code so a throttle can be told from a permissions fault.
            code = (
                exc.response.get("Error", {}).get("Code", "Unknown")
                if isinstance(exc, ClientError)
                else type(exc).__name__
            )
            logger.error("Failed to persist full issues report to s3://%s/%s [%s]: %s", _BUCKET_NAME, key, code, exc)
    return {
        "issues_preview": preview,
        "issues_truncated": truncated,
        "issues_s3_key": s3_key,
    }


# ECS, unlike Lambda, does not set AWS_REGION, and boto3 raises NoRegionError
# without one. Pass this explicitly to every client.
_AWS_REGION = resolve_region()


def _make_bedrock_client() -> Any:
    """Build the bedrock-runtime client for the vision fan-out.

    The pool is VISION_CONCURRENCY, the thread count process_pdf_vision uses, and
    adaptive retries cover ThrottlingException, which botocore's legacy mode does not.
    """
    return make_bedrock_runtime_client(
        region=_AWS_REGION,
        pool_size=vision_concurrency(),
        # A dense page can take minutes to generate; 60 s would time it out.
        read_timeout=300,
        max_attempts=5,
    )


def _clear_staging_prefix(s3: Any, bucket: str, prefix: str) -> int:
    """Remove every artifact from a previous ingestion of this source."""
    deleted = 0
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        objects = [{"Key": item["Key"]} for item in page.get("Contents", [])]
        if not objects:
            continue
        response = s3.delete_objects(Bucket=bucket, Delete={"Objects": objects})
        errors = response.get("Errors", [])
        if errors:
            first = errors[0]
            # The S3 message can name role ARNs and account ids, and the raised
            # text reaches the API-visible errorMessage. Log the message only.
            logger.error(
                "Could not clear previous staging artifacts",
                extra={
                    "failed_objects": len(errors),
                    "first_key": first.get("Key", ""),
                    "first_code": first.get("Code", "Unknown"),
                    "first_message": first.get("Message", ""),
                },
            )
            raise RuntimeError(
                "Could not clear previous staging artifacts: "
                f"{len(errors)} object(s) failed deletion ({first.get('Code', 'Unknown')})"
            )
        deleted += len(response.get("Deleted", objects))
    return deleted


def handler(event: dict, context: Any) -> dict:
    """Process every file of one document source. ``main`` builds the event."""
    start_ts = time.time()

    # -- Extract & validate inputs -----------------------------------------
    namespace_id: str = event.get("namespace_id", "")
    doc_source_id: str = event.get("doc_source_id", "")
    run_id: str = event.get("run_id", "")
    # Logged, and written into every sidecar as the run tag;
    # the run fence itself is enforced by the workflow's writes.
    generation = event.get("ingestion_generation")
    # s3_prefixes: list of prefixes to ingest. Empty list means whole bucket.
    s3_prefixes: list[str] = event.get("s3_prefixes") or []
    source_bucket_arn: str | None = event.get("source_bucket_arn")
    role_arn: str | None = event.get("role_arn")
    # extraction_config values arrive as strings; the KG-build task reads the rest.
    ec = event.get("extraction_config") or {}
    enable_table_extraction = str(ec.get("enable_table_extraction", "false")).lower() == "true"
    raw_pdf_text_extraction = str(ec.get("pdf_text_extraction") or DEFAULT_PDF_TEXT_EXTRACTION)
    # Never read from the event, so a source cannot choose a model the
    # deployment did not configure.
    vision_model_id: str = os.environ.get("VISION_MODEL_ID", "") or DEFAULT_VISION_MODEL_ID

    try:
        try:
            pdf_text_extraction = PdfTextExtraction(raw_pdf_text_extraction)
        except ValueError:
            allowed = ", ".join(m.value for m in PdfTextExtraction)
            raise ValueError(f"pdf_text_extraction must be one of: {allowed}") from None
        validate_id(namespace_id, "namespace_id")
        validate_id(doc_source_id, "doc_source_id")
        validate_id(run_id, "run_id")
        # The generation is a run tag on every sidecar, so it must be the
        # positive integer the trigger sends (a bool is an int in Python).
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
            raise ValueError("ingestion_generation must be a positive integer")
        for prefix in s3_prefixes:
            validate_s3_prefix(prefix, "s3_prefixes")
        # Upload-type sources read from the shared platform bucket, so a
        # foreign-namespace prefix is refused (S3-type prefixes live in the
        # customer's bucket and are exempt). The reason is generic so it does not
        # echo the prefix back through GetSource.
        if not source_bucket_arn:
            for prefix in s3_prefixes:
                if not prefix.startswith(f"{namespace_id}/"):
                    raise ValueError("source prefix is not scoped to the namespace")
        # Validated inside the try so a non-conforming name returns a structured
        # SCAN_FAILED. The message names the required prefix only.
        if source_bucket_arn and role_arn:
            role_name = role_arn.rsplit("/", 1)[-1] if "/" in role_arn else ""
            if not role_name.startswith(f"{_ROLE_PREFIX}-"):
                raise ValueError(f"role_arn role name must start with '{_ROLE_PREFIX}-'")
    except ValueError as exc:
        logger.error("Input validation failed: %s", exc)
        return {
            "status": SourceStatus.SCAN_FAILED,
            "doc_source_id": doc_source_id,
            "namespace_id": namespace_id,
            "staging_prefix": "",
            "files_total": 0,
            "files_preprocessed": 0,
            "files_skipped": 0,
            "files_errored": 0,
            **_bounded_issues(
                [{"filename": "", "type": "error", "reason": str(exc)}],
                namespace_id=namespace_id,
                doc_source_id=doc_source_id,
            ),
            "elapsed_seconds": 0,
        }

    staging_prefix = run_staging_prefix(namespace_id, doc_source_id, run_id)
    our_bucket = _BUCKET_NAME

    logger.info(
        "Preprocessing started",
        extra={
            "namespace_id": namespace_id,
            "doc_source_id": doc_source_id,
            "run_id": run_id,
            "generation": generation,
            "s3_prefixes": s3_prefixes,
            "staging_prefix": staging_prefix,
            "cross_account": bool(source_bucket_arn),
        },
    )

    # -- Determine source bucket & S3 clients ------------------------------
    if source_bucket_arn:
        source_bucket = parse_bucket_from_arn(source_bucket_arn)
        # The bucket is caller-named, and manageSource on a namespace does not say
        # the caller may read it. The bucket's own namespace tag is the
        # authorization (setting it takes a bucket-level write); it is metadata, so
        # the ambient client reads it. Checked here as well as at registration
        # because this handler is a separate entry point. Kept outside the
        # validation try so an S3 throttle stays retryable; an unauthorized bucket
        # raises and the state machine's Catch turns it into SCAN_FAILED.
        bucket_tags = get_bucket_tags(get_s3_client(), source_bucket)
        if not bucket_grants_namespace(bucket_tags, namespace_id):
            raise ValueError(
                f"bucket {source_bucket!r} does not authorize namespace {namespace_id}: "
                f"tag the bucket {bucket_namespace_tag_key()}=<namespaceId> "
                f"(space-separated for several namespaces)"
            )
        source_s3 = get_s3_client(role_arn=role_arn)
    else:
        source_bucket = our_bucket
        source_s3 = get_s3_client()

    dest_s3 = get_s3_client()
    textract_client: Any | None = None
    bedrock_client: Any | None = None
    cloudwatch_client: Any | None = None

    # -- List source files across all prefixes -----------------------------
    # Empty s3_prefixes means ingest the whole bucket (prefix="").
    effective_prefixes = s3_prefixes if s3_prefixes else [""]
    source_files: list[dict] = []
    for prefix in effective_prefixes:
        try:
            source_files.extend(list_objects(source_s3, source_bucket, prefix))
        except Exception as exc:
            logger.error("Failed to list source files for prefix %r: %s", prefix, exc, exc_info=True)
            return {
                "status": SourceStatus.SCAN_FAILED,
                "doc_source_id": doc_source_id,
                "namespace_id": namespace_id,
                "staging_prefix": staging_prefix,
                "files_total": 0,
                "files_preprocessed": 0,
                "files_skipped": 0,
                "files_errored": 0,
                **_bounded_issues(
                    [{"filename": "", "type": "error", "reason": "Failed to list source files"}],
                    namespace_id=namespace_id,
                    doc_source_id=doc_source_id,
                ),
                "elapsed_seconds": round(time.time() - start_ts, 2),
            }

    # Deduplicate in case prefixes overlap (e.g. "" and "reports/")
    seen_keys: set[str] = set()
    unique_files: list[dict] = []
    for f in source_files:
        if f["Key"] not in seen_keys:
            seen_keys.add(f["Key"])
            unique_files.append(f)
    source_files = unique_files

    logger.info(
        "Found %d files across %d prefix(es)",
        len(source_files),
        len(effective_prefixes),
        extra={
            "namespace_id": namespace_id,
            "doc_source_id": doc_source_id,
            "run_id": run_id,
            "generation": generation,
        },
    )

    # Clear the previous run's output so KG build reads only this run's files.
    # Done after listing succeeds, so a listing fault keeps the last snapshot.
    cleared = _clear_staging_prefix(dest_s3, our_bucket, staging_prefix)
    logger.info(
        "Cleared previous staging artifacts",
        extra={
            "namespace_id": namespace_id,
            "doc_source_id": doc_source_id,
            "objects_deleted": cleared,
        },
    )

    # -- Process each file --------------------------------------------------
    files_preprocessed = 0
    files_skipped = 0
    issues: list[dict[str, str]] = []
    files_total = len(source_files)
    vision_pages_admitted = 0
    if files_total == 0:
        issues.append(
            {
                "filename": "",
                "type": "error",
                "reason": "No source files were found under the configured S3 prefix(es).",
            }
        )

    for file_obj in source_files:
        source_key: str = file_obj["Key"]
        filename = PurePosixPath(source_key).name
        ext = PurePosixPath(filename).suffix.lower()

        log_extra = {
            "namespace_id": namespace_id,
            "doc_source_id": doc_source_id,
            "run_id": run_id,
            "generation": generation,
            "doc_filename": filename,
        }

        try:
            # 0. Check supported extension -------------------------
            if ext not in SUPPORTED_EXTENSIONS:
                logger.info("Unsupported extension, skipping", extra={**log_extra, "extension": ext})
                files_skipped += 1
                issues.append(
                    {
                        "filename": source_key,
                        "type": "skipped",
                        "reason": f"Unsupported format: {ext}. Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}",
                    }
                )
                continue

            # 1. Check file size BEFORE reading ------------------------
            file_size = file_obj.get("Size", 0)
            if file_size > MAX_FILE_SIZE_BYTES:
                reason = f"Exceeds {_MAX_FILE_SIZE_MB} MB file size limit (size: {file_size / (1024 * 1024):.1f} MB)"
                logger.warning(
                    "File exceeds size limit, skipping",
                    extra={**log_extra, "size_bytes": file_size, "limit_mb": _MAX_FILE_SIZE_MB},
                )
                files_skipped += 1
                issues.append({"filename": source_key, "type": "skipped", "reason": reason})
                continue

            # 2. Read --------------------------------------------------
            logger.info("Read file", extra=log_extra)
            content_bytes = read_file_bytes(source_s3, source_bucket, source_key)

            # 3. Get page count (PDF only) ---------------------------------
            page_count = get_page_count(content_bytes, ext)
            failed_pages: list[int] = []

            # 4. Process ---------------------------------------------------
            if ext == ".pdf":
                if pdf_text_extraction == PdfTextExtraction.VISION_LLM:
                    per_file_limit = vision_page_limit()
                    planned_reads = min(page_count, per_file_limit) if per_file_limit else page_count
                    if vision_pages_admitted + planned_reads > MAX_VISION_PAGES_PER_SOURCE:
                        raise ValueError(
                            "Vision extraction source page limit exceeded: "
                            f"this run would read more than {MAX_VISION_PAGES_PER_SOURCE} pages"
                        )
                    # Never refunded, so pages that fail to read cannot be retried
                    # past the cap.
                    vision_pages_admitted += planned_reads
                if textract_client is None:
                    textract_client = boto3.client("textract", region_name=_AWS_REGION, config=async_boto_config())
                # Text-layer runs build no Bedrock or CloudWatch client.
                vision_usage: VisionUsage | None = None
                if pdf_text_extraction == PdfTextExtraction.VISION_LLM:
                    if bedrock_client is None:
                        bedrock_client = _make_bedrock_client()
                    if cloudwatch_client is None:
                        cloudwatch_client = boto3.client("cloudwatch", region_name=_AWS_REGION)
                    vision_usage = VisionUsage()
                try:
                    processed_text, out_ext, failed_pages = process_pdf(
                        content_bytes,
                        filename,
                        textract_client,
                        enable_table_extraction=enable_table_extraction,
                        mode=pdf_text_extraction,
                        bedrock_client=bedrock_client,
                        vision_model_id=vision_model_id,
                        vision_usage=vision_usage,
                    )
                finally:
                    if vision_usage is not None:
                        publish_vision_usage(
                            vision_usage,
                            cloudwatch_client,
                            namespace_id=namespace_id,
                            source_id=doc_source_id,
                            log_extra={**log_extra, "model_id": vision_model_id},
                        )
                if failed_pages:
                    # An error, because files_errored counts only errors. The reason
                    # names the pages and the reader that missed them.
                    shown = ", ".join(str(p) for p in failed_pages[:10])
                    more = f" (+{len(failed_pages) - 10} more)" if len(failed_pages) > 10 else ""
                    if pdf_text_extraction == PdfTextExtraction.VISION_LLM:
                        cause = (
                            "read in full by the vision model (failed to render or read, truncated "
                            "at the output token cap, or left out by a size or page limit)"
                        )
                    else:
                        cause = "read by OCR (failed to render, or Textract refused or errored on them)"
                    issues.append(
                        {
                            "filename": source_key,
                            "type": "error",
                            "reason": (
                                f"{len(failed_pages)} of {page_count} pages were not {cause}; "
                                f"the extracted text is incomplete. Pages: {shown}{more}"
                            ),
                        }
                    )
                if pdf_text_extraction == PdfTextExtraction.VISION_LLM:
                    processing_method = "vision_llm"
                elif enable_table_extraction:
                    processing_method = "textract_analyze_document_tables"
                elif out_ext == ".txt":
                    processing_method = "textract"
                else:
                    processing_method = "unstructured_partition_pdf"
            else:
                processed_text, out_ext = _PROCESSORS[ext](content_bytes, filename)
                processing_method = (
                    "passthrough" if ext in {".txt", ".md"} else f"unstructured_partition_{ext.lstrip('.')}"
                )

            # 4b. Refuse to stage an empty extraction. Processors can return ""
            # without raising (e.g. `unstructured` abandoning text extraction on
            # drawing-heavy pages), which would stage a 0-byte file counted as a
            # success. Count it as skipped and say which file and how it was read.
            substantive_text = _PIPELINE_PAGE_MARKER_RE.sub("", processed_text) if ext == ".pdf" else processed_text
            if not substantive_text.strip():
                if failed_pages:
                    # Already reported as an error above; stage nothing.
                    logger.error(
                        "PDF extraction produced only failure markers",
                        extra={**log_extra, "failed_pages": failed_pages[:20]},
                    )
                    continue
                logger.warning(
                    "Extraction produced no text, skipping file",
                    extra={**log_extra, "processing_method": processing_method},
                )
                files_skipped += 1
                reason = f"No text extracted ({processing_method})."
                # Only a PDF read from its text layer has another mode to try.
                if ext == ".pdf" and pdf_text_extraction != PdfTextExtraction.VISION_LLM:
                    reason += (
                        " For a drawing-heavy PDF, set pdfTextExtraction to 'vision_llm' "
                        "to read the pages with a multimodal model."
                    )
                issues.append({"filename": source_key, "type": "skipped", "reason": reason})
                continue

            # 5. Determine output key — preserve full source path to avoid
            #    collisions when multiple prefixes contain same-named files.
            #    e.g. reports/2024/doc.pdf → <staging>/reports/2024/doc.txt
            #    read_document derives the same key with the same helper.
            staging_key = staged_document_key(staging_prefix, source_key, out_ext)
            metadata_key = staged_document_key(staging_prefix, source_key, ".metadata.json")

            # 6. Build metadata sidecar ------------------------------------
            char_count = len(processed_text)
            s3_user_metadata, s3_tags = get_object_metadata_and_tags(source_s3, source_bucket, source_key)
            metadata = {
                "original_format": ext,
                "staging_format": out_ext,
                "source_s3_key": source_key,
                "doc_source_id": doc_source_id,
                # Run tags: the run that staged
                # this document. The KG build task sets the same values from
                # its own input, so a sidecar it cannot read loses nothing.
                RUN_TAG_RUN_ID: run_id,
                RUN_TAG_GENERATION: generation,
                "namespace_id": namespace_id,
                "page_count": page_count,
                "char_count": char_count,
                "processing_method": processing_method,
                # Provenance fields
                "provenance": {
                    "source_s3_key": f"s3://{source_bucket}/{source_key}",
                    "uploader_identity": s3_tags.get("coa:uploader", s3_user_metadata.get("uploader", "unknown")),
                    "ingestion_timestamp": datetime.now(UTC).isoformat(),
                    "content_hash_sha256": hashlib.sha256(content_bytes).hexdigest(),
                },
            }
            # Flatten S3 user metadata and tags with prefixed keys so the
            # sidecar structure matches what gets passed to GraphRAG directly.
            # Use underscores (not dots) so keys are valid OpenCypher property names.
            for k, v in s3_user_metadata.items():
                safe_k = k.replace("-", "_")
                metadata[f"s3_metadata_{safe_k}"] = str(v)
            for k, v in s3_tags.items():
                safe_k = k.replace("-", "_")
                metadata[f"s3_tags_{safe_k}"] = str(v)

            # 7. Publish sidecar first, content last ------------------------
            # KG build finds documents by their text file and ignores a lone
            # sidecar, so the text upload is what commits the file.
            upload_metadata(dest_s3, our_bucket, metadata_key, metadata)
            upload_file(dest_s3, our_bucket, staging_key, processed_text)

            files_preprocessed += 1
            logger.info(
                "File processed successfully",
                extra={**log_extra, "char_count": char_count},
            )

        except Exception as exc:
            error_msg = f"Error processing {filename}: {exc}"
            logger.error(error_msg, extra=log_extra, exc_info=True)
            # The reason is returned to callers in preprocessingIssues; the full
            # exception is in the log line above.
            issues.append({"filename": source_key, "type": "error", "reason": client_safe_error(exc)})
            # Continue with remaining files

    elapsed = round(time.time() - start_ts, 2)
    files_errored = sum(1 for i in issues if i["type"] == "error")

    # SCAN_FAILED when no usable document was produced, an empty prefix included,
    # so a rescan cannot report COMPLETED over the previous graph.
    all_failed = files_preprocessed == 0
    status = SourceStatus.SCAN_FAILED if all_failed else SourceStatus.SCANNING

    logger.info(
        "Preprocessing complete",
        extra={
            "namespace_id": namespace_id,
            "doc_source_id": doc_source_id,
            "run_id": run_id,
            "generation": generation,
            "files_total": files_total,
            "files_preprocessed": files_preprocessed,
            "files_skipped": files_skipped,
            "files_errored": files_errored,
            "status": status,
            "elapsed_seconds": elapsed,
        },
    )

    return {
        "status": status,
        "doc_source_id": doc_source_id,
        "namespace_id": namespace_id,
        "staging_prefix": staging_prefix,
        "files_total": files_total,
        "files_preprocessed": files_preprocessed,
        "files_skipped": files_skipped,
        "files_errored": files_errored,
        **_bounded_issues(issues, namespace_id=namespace_id, doc_source_id=doc_source_id),
        "elapsed_seconds": elapsed,
    }


# ---------------------------------------------------------------------------
# ECS entry point
# ---------------------------------------------------------------------------


def _is_run_id(value: str) -> bool:
    """True for a lower-case hyphenated UUID, the only form a run ID takes."""
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _write_for_run(ddb: DynamoDBDAO, key: dict[str, str], fields: dict[str, Any], run_id: str, generation: int) -> bool:
    """Write the source item only while it still belongs to this task's run.

    Returns False when the run fence rejects the write (the run was superseded,
    stopped or deleted); any other error propagates.
    """
    try:
        ddb.update(
            key,
            fields,
            condition=RUN_FENCE_CONDITION,
            condition_names=RUN_FENCE_NAMES,
            condition_values=run_fence_values(run_id, generation),
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        logger.warning(
            "fenced_write_rejected",
            extra={"writer": "preprocessing", "run_id": run_id, "generation": generation},
        )
        return False
    return True


def main() -> None:
    """Run preprocessing for one document source, driven by environment variables.

    An ECS task returns nothing to Step Functions, so the summary is written to
    DynamoDB here, as graph_build.main does, under the run fence like every other
    write of the run.
    """
    doc_source_id = _require_env("DOC_SOURCE_ID")
    namespace_id = _require_env("NAMESPACE_ID")
    run_id = os.environ.get("RUN_ID", "")
    raw_generation = os.environ.get("INGESTION_GENERATION", "")
    # handler() refuses a missing or malformed run identity.
    generation = int(raw_generation) if raw_generation.isdigit() else None
    # Empty means the whole bucket, which only a customer bucket may use: upload
    # sources share the platform bucket.
    s3_prefixes = [p for p in os.environ.get("S3_PREFIXES", "").split(",") if p.strip()]
    source_bucket_arn = os.environ.get("SOURCE_BUCKET_ARN") or None
    role_arn = os.environ.get("ROLE_ARN") or None

    event: dict[str, Any] = {
        "namespace_id": namespace_id,
        "doc_source_id": doc_source_id,
        "run_id": run_id,
        "ingestion_generation": generation,
        "s3_prefixes": s3_prefixes,
        "extraction_config": {
            "pdf_text_extraction": os.environ.get("PDF_TEXT_EXTRACTION", "") or DEFAULT_PDF_TEXT_EXTRACTION,
            "enable_table_extraction": os.environ.get("ENABLE_TABLE_EXTRACTION", "false"),
        },
    }
    if source_bucket_arn:
        event["source_bucket_arn"] = source_bucket_arn
    if role_arn:
        event["role_arn"] = role_arn

    ddb = DynamoDBDAO(_DOC_SOURCES_TABLE, region=_AWS_REGION)
    ddb_key = {"PK": f"NS#{namespace_id}", "SK": f"SRC#{doc_source_id}"}

    try:
        if not source_bucket_arn and not s3_prefixes:
            raise ValueError("Upload source requires a namespace-scoped S3 prefix")
        result = handler(event, None)
    except Exception as exc:
        # Record the reason, or the source stays SCANNING with no explanation.
        logger.error("Preprocessing task failed", exc_info=True)
        # Without a valid run identity the task cannot prove it owns the source,
        # so it leaves the write to the workflow's fenced failure state.
        try:
            if generation is not None and _is_run_id(run_id):
                _write_for_run(
                    ddb,
                    ddb_key,
                    {
                        "status": SourceStatus.SCAN_FAILED,
                        # Returned by the API, so no ARNs, account ids or AWS hostnames.
                        "errorMessage": f"SCAN_FAILED_PREPROCESS: {client_safe_error(exc)}",
                    },
                    run_id,
                    generation,
                )
        except Exception:
            logger.error("Could not record the failure in DynamoDB", exc_info=True)
        sys.exit(1)

    # The fields the SavePreprocessingResults state used to write. The issues are
    # the bounded preview, stored as JSON text.
    # handler() reports a missing or malformed run identity as SCAN_FAILED; the
    # task cannot prove it owns the source then, so the workflow's fenced
    # failure state records the failure instead.
    if generation is None or not _is_run_id(run_id):
        sys.exit(1)
    try:
        written = _write_for_run(
            ddb,
            ddb_key,
            {
                "status": result["status"],
                "filesTotal": result["files_total"],
                "filesPreprocessed": result["files_preprocessed"],
                "filesSkipped": result["files_skipped"],
                "filesErrored": result["files_errored"],
                "preprocessingIssues": json.dumps(result["issues_preview"], default=str),
                "preprocessingIssuesTruncated": result["issues_truncated"],
                "preprocessingIssuesS3Key": result["issues_s3_key"],
                "updatedAt": datetime.now(UTC).isoformat(),
            },
            run_id,
            generation,
        )
    except Exception:
        # Exit non-zero so the state machine's Catch sets SCAN_FAILED instead of
        # starting KG build.
        logger.error("Could not persist preprocessing results in DynamoDB", exc_info=True)
        sys.exit(1)
    if not written:
        # The run no longer owns the source: stop before KG build starts.
        sys.exit(1)

    # Non-zero so the state machine's Catch fires instead of starting KG build.
    if result["status"] == SourceStatus.SCAN_FAILED:
        logger.error(
            "Preprocessing produced no usable output",
            extra={"namespace_id": namespace_id, "doc_source_id": doc_source_id},
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
