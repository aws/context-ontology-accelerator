# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""DynamoDB metadata store for ontology workbench.

Table: ontology-engine (PK/SK single-table design, override via DYNAMODB_TABLE env)

Item patterns (namespace-prefixed for multi-tenant isolation):
  PK={namespace}#JOB#{job_id}         SK=STATUS              — induction job status + details
  PK={namespace}#PROPOSAL#{id}        SK=META                — standalone proposal record
  PK={namespace}#STUDIOGRAPHS         SK=CLOSED              — namespace deletion began: no new designer draft graph

Namespace registry patterns (one partition per namespace, sort key patterns):
  PK=NAMESPACE#{namespace}            SK=META                — namespace descriptor
  PK=NAMESPACE#{namespace}            SK=ONTOLOGY#{ontology_id}
                                                             — one per ontology in the namespace
  PK=NAMESPACE#{namespace}            SK=VERSION#{n:06d}     : published ontology version (versions/registry.py)
  PK=NAMESPACE#{namespace}            SK=ACTIVE              : version currently deployed (versions/registry.py)
  PK=NAMESPACE#{namespace}            SK=DEPLOY#{id}         : one deploy / rollback attempt (versions/registry.py)
  PK=NAMESPACE#{namespace}            SK=DEPLOYLOCK          : running-deployment lock (versions/registry.py)
"""

import json
import logging
import math
import os
import random
import time
from collections.abc import Callable, Collection
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from coa_common.constants import RESOURCE_PREFIX
from coa_common.s3 import regional_s3_client
from coa_control_plane_server.models.proposal_status import ProposalStatus

TABLE_NAME = os.getenv("DYNAMODB_TABLE", "ontology-engine")
REGION = os.getenv("DYNAMODB_REGION", os.getenv("NA_REGION", "us-east-1"))
DEFAULT_NAMESPACE = os.getenv("DYNAMODB_DEFAULT_NAMESPACE", "default")
_S3_PROPOSALS_PREFIX = "proposals"
_S3_UPLOADS_PREFIX = "ontology-uploads"

_log = logging.getLogger(__name__)


def resolve_ontology_bucket() -> str:
    """Resolve the ontology-artifacts S3 bucket name.

    ``ONTOLOGY_ARTIFACTS_BUCKET`` if set, else ``{RESOURCE_PREFIX}-{env}-ontology-artifacts-{account}``
    with the account from STS (matching the CDK name), else ``""`` so the first S3
    call fails loudly instead of touching another account.
    """
    env_val = os.getenv("ONTOLOGY_ARTIFACTS_BUCKET")
    if env_val:
        return env_val
    try:
        account = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]
        scl_env = os.getenv("SCL_ENVIRONMENT", "dev")
        # CDK injects RESOURCE_PREFIX into deployed compute as "{prefix}-{env}-",
        # so it already carries the env there; outside it (integ tests, CLI) it
        # carries the bare prefix. Only append the env when it isn't present.
        stem = RESOURCE_PREFIX if RESOURCE_PREFIX.endswith(f"-{scl_env}") else f"{RESOURCE_PREFIX}-{scl_env}"
        derived = f"{stem}-ontology-artifacts-{account}"
        _log.warning(
            "ONTOLOGY_ARTIFACTS_BUCKET unset; derived %s from current account (not a hardcoded default)",
            derived,
        )
        return derived
    except Exception as e:  # noqa: BLE001 — degrade to empty so S3 fails loudly, never cross-account
        _log.error("ONTOLOGY_ARTIFACTS_BUCKET unset and account lookup failed: %s", e)
        return ""


_S3_BUCKET = resolve_ontology_bucket()

_table = None
_s3 = None


def _get_s3():
    global _s3
    if _s3 is None:
        # SigV4 (set by regional_s3_client) lets a presigned PUT accept any Content-Type.
        _s3 = regional_s3_client(REGION)
    return _s3


def _proposal_s3_key(namespace: str, proposal_id: str, artifact: str, version: str = "latest") -> str:
    return f"{_S3_PROPOSALS_PREFIX}/{namespace}/{proposal_id}/{version}/{artifact}.ttl"


def _put_artifact_s3(namespace: str, proposal_id: str, artifact: str, content: str, version: str = "latest") -> str:
    """Store artifact content in S3, return the S3 key."""
    key = _proposal_s3_key(namespace, proposal_id, artifact, version)
    _get_s3().put_object(
        Bucket=_S3_BUCKET,
        Key=key,
        Body=content.encode("utf-8"),
        ContentType="text/turtle",
    )
    return key


def _get_artifact_s3(namespace: str, proposal_id: str, artifact: str, version: str = "latest") -> str | None:
    """Retrieve artifact content from S3."""
    return _get_s3_text(_proposal_s3_key(namespace, proposal_id, artifact, version))


def _get_s3_text(key: str) -> str | None:
    """Retrieve a UTF-8 text object by its authoritative stored key."""
    try:
        resp = _get_s3().get_object(Bucket=_S3_BUCKET, Key=key)
        return resp["Body"].read().decode("utf-8")
    except _get_s3().exceptions.NoSuchKey:
        return None
    except Exception as e:
        _log.error("S3 read failed for %s: %s", key, e)
        raise


def presign_proposal_artifact(
    namespace: str,
    proposal_id: str,
    artifact: str = "ontology",
    version: str = "latest",
    expires_in: int = 3600,
    *,
    s3_key: str | None = None,
) -> str | None:
    """Presigned S3 GET URL for a proposal Turtle artifact (``None`` if absent).

    Lets the browser fetch large Turtle directly from S3, bypassing the 6 MB
    API Gateway / Lambda response cap.
    """
    key = s3_key or _proposal_s3_key(namespace, proposal_id, artifact, version)
    s3 = _get_s3()
    try:
        s3.head_object(Bucket=_S3_BUCKET, Key=key)
    except ClientError as e:
        # A genuine "object not found" (404 / NoSuchKey) means there is simply
        # nothing to offer -> return None. Any other error (permissions,
        # throttling, network) is a real failure and must propagate rather than
        # be silently swallowed.
        code = e.response.get("Error", {}).get("Code")
        if code in ("404", "NoSuchKey", "NotFound"):
            return None
        raise
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": _S3_BUCKET, "Key": key},
        ExpiresIn=expires_in,
    )


def presign_proposal_artifact_put(
    namespace: str,
    proposal_id: str,
    artifact: str = "ontology",
    version: str = "latest",
    expires_in: int = 600,
) -> str:
    """Presign a create-only S3 PUT for one proposal artifact key.

    The mirror of :func:`presign_proposal_artifact` lets the browser upload a
    large edited ontology or R2RML artifact directly to S3, bypassing the 6 MB
    API Gateway and Lambda request cap.

    ``IfNoneMatch="*"`` is part of the signature, so callers must send
    ``If-None-Match: *``. S3 accepts only the first object creation at the key;
    a conflicting write returns 409 or 412 and must not be treated as success.
    ``Content-Type`` remains unsigned so callers may send ``text/turtle``.

    Callers should pass a fresh revision as ``version``. ``latest`` remains for
    backward-compatible internal callers, but it cannot overwrite an existing
    key under this create-only contract.
    """
    key = _proposal_s3_key(namespace, proposal_id, artifact, version)
    return _get_s3().generate_presigned_url(
        "put_object",
        Params={"Bucket": _S3_BUCKET, "Key": key, "IfNoneMatch": "*"},
        ExpiresIn=expires_in,
    )


_S3_DOWNLOADS_PREFIX = "downloads"


def _ontology_download_s3_key(namespace: str, ontology_id: str) -> str:
    # ontology_id is an IRI (contains ://, #, /) — percent-encode it so it is a
    # single safe S3 key segment.
    return f"{_S3_DOWNLOADS_PREFIX}/{namespace}/{quote(ontology_id, safe='')}.ttl"


def write_and_presign_ontology_download(
    namespace: str,
    ontology_id: str,
    turtle: str,
    expires_in: int = 3600,
) -> str:
    """Write serialized ontology Turtle to the artifacts bucket, return a presigned GET URL.

    ``/download`` must not inline a large ontology: a 6+ MB Turtle body exceeds
    the API Gateway / Lambda response limit and 502s the call. Mirroring
    the proposal read path, the graph is serialized, written to S3, and served
    out-of-band via a presigned URL the client fetches directly. The graph is
    the source of truth (it reflects post-acceptance edits), so this writes fresh
    bytes each call rather than presigning a pre-existing induction artifact.

    Content-Type / Content-Disposition are set on the S3 object so the browser
    download is correctly typed and named regardless of the API response.
    """
    key = _ontology_download_s3_key(namespace, ontology_id)
    s3 = _get_s3()
    s3.put_object(
        Bucket=_S3_BUCKET,
        Key=key,
        Body=turtle.encode("utf-8"),
        ContentType="text/turtle",
        ContentDisposition='attachment; filename="ontology.ttl"',
    )
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": _S3_BUCKET, "Key": key},
        ExpiresIn=expires_in,
    )


def _get_table():
    global _table
    if _table is None:
        _table = boto3.resource("dynamodb", region_name=REGION).Table(TABLE_NAME)
    return _table


# DynamoDB refuses a plain write to an item that a transaction holds with TransactionConflictException,
# and botocore does not retry it. The conflict lasts as long as the transaction, so a write that can meet
# one is tried again with the jittered exponential backoff of ``studio.draft._transact``.
CONFLICT_ATTEMPTS = 5
CONFLICT_BACKOFF_SECONDS = 0.1
_sleep = time.sleep  # tests patch this to skip the wait
# Jitter only, but from the system RNG so security scanners have nothing to flag.
_JITTER = random.SystemRandom()


def _retry_conflicts(write: Callable[..., Any], **kwargs: Any) -> Any:
    """``write(**kwargs)``, one plain put, update or delete, tried again while a transaction holds its item.

    Up to ``CONFLICT_ATTEMPTS`` attempts in all. Any other error, or a conflict that persists, propagates.
    """
    attempt = 1
    while True:
        try:
            return write(**kwargs)
        except ClientError as e:
            conflict = e.response.get("Error", {}).get("Code") == "TransactionConflictException"
            if not conflict or attempt >= CONFLICT_ATTEMPTS:
                raise
        _sleep(_JITTER.uniform(0, CONFLICT_BACKOFF_SECONDS * 2 ** (attempt - 1)))
        attempt += 1


_dao = None


def _get_dao():
    """Shared DynamoDBDAO (lib/common) over the same table.

    Used by the async ingest-job helpers so they get the DAO's reserved-word
    aliasing + condition handling for free instead of hand-rolling it.
    """
    global _dao
    if _dao is None:
        from coa_common import DynamoDBDAO

        _dao = DynamoDBDAO(TABLE_NAME, region=REGION)
    return _dao


def _job_pk(namespace: str, job_id: str) -> str:
    return f"{namespace}#JOB#{job_id}"


# Infix every standalone-proposal PK carries (``{namespace}#PROPOSAL#{id}``).
PROPOSAL_PK_MARKER = "#PROPOSAL#"


def _proposal_pk(namespace: str, proposal_id: str) -> str:
    return f"{namespace}{PROPOSAL_PK_MARKER}{proposal_id}"


def _ingest_job_pk(namespace: str, job_id: str) -> str:
    # Distinct prefix from induction jobs (``#JOB#``) so async ontology-ingest
    # status rows are never picked up by ``list_jobs``' induction scan.
    return f"{namespace}#INGESTJOB#{job_id}"


def _namespace_pk(namespace: str) -> str:
    return f"NAMESPACE#{namespace}"


def _ontology_sk(ontology_id: str) -> str:
    return f"ONTOLOGY#{ontology_id}"


def _studio_graphs_closed_key(namespace: str) -> dict[str, str]:
    # Namespace deletion writes it before it drops the designer draft graphs; no draft graph load starts
    # while it exists (studio/queries.py). ``delete_all_namespace_items`` deletes it after the proposal rows.
    return {"PK": f"{namespace}#STUDIOGRAPHS", "SK": "CLOSED"}


# ── Per-namespace induction lock (PK={namespace}#INDUCTIONLOCK) ──────────
#
# One sentinel item per namespace, acquired with a conditional put at trigger
# time and released when the worker exits. Acquire also succeeds when the
# existing lock is older than ``_STALE_INDUCTION_LOCK_SECONDS`` (worker recycled).


class InductionLockHeldError(Exception):
    """Raised by ``acquire_induction_lock`` when a live lock exists; carries the in-flight ``job_id``."""

    def __init__(self, job_id: str) -> None:
        """Store the in-flight job id and build the error message."""
        super().__init__(f"induction already in flight (job {job_id})")
        self.job_id = job_id


# A lock older than this with no live worker is treated as orphaned (its worker
# died with a recycled task) and can be taken over by a new induction. Kept
# generous because induction is long-running.
_STALE_INDUCTION_LOCK_SECONDS = int(os.getenv("INDUCTION_LOCK_STALE_SECONDS", "3600"))  # 1h


def _induction_lock_pk(namespace: str) -> str:
    return f"{namespace}#INDUCTIONLOCK"


def acquire_induction_lock(namespace: str, job_id: str) -> None:
    """Acquire the per-namespace induction lock, or raise ``InductionLockHeldError``.

    Conditional ``put_item`` on the sentinel ``{ns}#INDUCTIONLOCK`` / ``STATUS``
    item. Succeeds when no lock exists OR the existing lock is stale (older than
    ``_STALE_INDUCTION_LOCK_SECONDS`` — orphaned worker takeover). On a live
    lock the ConditionExpression fails and we raise with the holder's job_id.
    """
    now = datetime.now(UTC)
    stale_before = now.timestamp() - _STALE_INDUCTION_LOCK_SECONDS
    try:
        _get_table().put_item(
            Item={
                "PK": _induction_lock_pk(namespace),
                "SK": "STATUS",
                "job_id": job_id,
                "namespace": namespace,
                "acquired_at": now.isoformat(),
                # Epoch seconds for the stale comparison (avoids parsing ISO in
                # a ConditionExpression, which DynamoDB can't do).
                "acquired_ts": Decimal(str(now.timestamp())),
            },
            # Acquire if: no lock item, OR the item lacks a timestamp (defensive),
            # OR the existing lock is older than the stale cutoff.
            ConditionExpression="attribute_not_exists(PK) OR attribute_not_exists(acquired_ts) OR acquired_ts < :stale",
            ExpressionAttributeValues={":stale": Decimal(str(stale_before))},
        )
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            existing = _get_table().get_item(Key={"PK": _induction_lock_pk(namespace), "SK": "STATUS"}).get("Item", {})
            raise InductionLockHeldError(str(existing.get("job_id", ""))) from e
        raise


def release_induction_lock(namespace: str, job_id: str | None = None) -> None:
    """Release the per-namespace induction lock (idempotent).

    Without ``job_id`` the delete is unconditional. With it, the lock is deleted
    only while that job still holds it: a job that outlived the stale cutoff and
    lost the lock to a newer induction must not release the newer one's lock.
    """
    key = {"PK": _induction_lock_pk(namespace), "SK": "STATUS"}
    if job_id is None:
        _get_table().delete_item(Key=key)
        return
    try:
        _get_table().delete_item(Key=key, ConditionExpression="job_id = :j", ExpressionAttributeValues={":j": job_id})
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        _log.warning("induction lock for %s is no longer held by job %s; left in place", namespace, job_id)


def put_job(
    job_id: str,
    status: str,
    request_body: dict,
    datasource_details: list[dict],
    namespace: str = DEFAULT_NAMESPACE,
    source_type: str = "STRUCTURED",
):
    """Write the initial induction job record; ``source_type`` defaults to ``"STRUCTURED"``."""
    _get_table().put_item(
        Item={
            "PK": _job_pk(namespace, job_id),
            "SK": "STATUS",
            "job_id": job_id,
            "namespace": namespace,
            "status": status,
            "source_type": source_type,
            "ontology_uri_prefix": request_body.get("ontology_uri_prefix", ""),
            "label": request_body.get("label", ""),
            "datasource_ids": request_body.get("datasource_ids", []),
            "datasources": datasource_details,
            "confidence_threshold": str(request_body.get("confidence_threshold", 0.80)),
            "rerank_max_tokens": str(request_body.get("rerank_max_tokens", 1000)),
            "scoring_strategy": request_body.get("scoring_strategy", "lexical"),
            "created_at": datetime.now(UTC).isoformat(),
            "updated_at": datetime.now(UTC).isoformat(),
        }
    )


def update_job_status(job_id: str, status: str, namespace: str = DEFAULT_NAMESPACE, **extra):
    """Update job status and optional extra fields.

    Every ``**extra`` name is aliased through ``ExpressionAttributeNames`` because
    DynamoDB rejects reserved words such as ``error`` in a SET clause.
    """
    expr_parts = ["#s = :s", "updated_at = :ts"]
    names = {"#s": "status"}
    values = {":s": status, ":ts": datetime.now(UTC).isoformat()}
    for k, v in extra.items():
        placeholder = k.replace("#", "_")
        names[f"#{placeholder}"] = k
        expr_parts.append(f"#{placeholder} = :{placeholder}")
        values[f":{placeholder}"] = v
    _get_table().update_item(
        Key={"PK": _job_pk(namespace, job_id), "SK": "STATUS"},
        UpdateExpression="SET " + ", ".join(expr_parts),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


def touch_job(job_id: str, namespace: str = DEFAULT_NAMESPACE) -> None:
    """Bump an induction job's ``updated_at`` liveness timestamp — nothing else.

    Never touches ``status``, so a late watchdog tick cannot un-terminate a job.

    Raises:
        botocore.exceptions.ClientError: On DynamoDB failures.
    """
    _get_table().update_item(
        Key={"PK": _job_pk(namespace, job_id), "SK": "STATUS"},
        UpdateExpression="SET updated_at = :ts",
        ExpressionAttributeValues={":ts": datetime.now(UTC).isoformat()},
    )


def put_job_datasources_s3(namespace: str, job_id: str, datasources: list[dict]) -> str:
    """Offload a job's datasources manifest to S3, return the S3 key.

    The manifest carries per-datasource table-name lists that routinely exceed
    the DynamoDB 400KB item limit at scale (20k tables -> ~575KB), so it is
    stored in S3 and only the key lands on the job item. Mirrors
    put_proposal_matches_s3.
    """
    key = f"jobs/{namespace}/{job_id}/datasources.json"
    _get_s3().put_object(
        Bucket=_S3_BUCKET,
        Key=key,
        # Built fresh in-process and never round-tripped through a DDB read, so it carries no
        # Decimals (unlike put_proposal_matches_s3); default=str is just a defensive fallback.
        Body=json.dumps(datasources, default=str).encode("utf-8"),
        ContentType="application/json",
    )
    return key


def get_job(job_id: str, namespace: str = DEFAULT_NAMESPACE) -> dict | None:
    """Fetch a job's STATUS item from DynamoDB."""
    return _get_table().get_item(Key={"PK": _job_pk(namespace, job_id), "SK": "STATUS"}).get("Item")


def _status_str(status) -> str:
    """Normalize a status to its stored string value.

    ``IngestJobState`` is a plain ``(str, Enum)`` (not StrEnum), so ``str(member)``
    yields ``'IngestJobState.RUNNING'`` — not the wire value ``'running'``. Use
    ``.value`` for enum members; pass plain strings through unchanged. Storing
    the bare value keeps the DDB item re-validatable as an ``IngestJob``.
    """
    return status.value if hasattr(status, "value") else str(status)


def put_ingest_job(
    job_id: str,
    ontology_id: str,
    status: str,
    namespace: str = DEFAULT_NAMESPACE,
) -> None:
    """Write the initial async ontology-ingest job record.

    Like ``put_job`` but on a separate ``#INGESTJOB#`` partition, written through
    the shared ``DynamoDBDAO``.
    """
    now = datetime.now(UTC).isoformat()
    _get_dao().put(
        {
            "PK": _ingest_job_pk(namespace, job_id),
            "SK": "STATUS",
            "job_id": job_id,
            "namespace": namespace,
            "ontology_id": ontology_id,
            "status": _status_str(status),
            "error": None,
            "result": None,
            "created_at": now,
            "updated_at": now,
        },
        auto_timestamp=False,
    )


def update_ingest_job(job_id: str, status: str, namespace: str = DEFAULT_NAMESPACE, **extra) -> None:
    """Update an async ingest job's status (+ optional ``error``/``result``).

    Goes through ``DynamoDBDAO.update``, which aliases every attribute name —
    so DynamoDB reserved words like ``status`` and ``error`` are handled
    automatically without a hand-rolled ``ExpressionAttributeNames`` map.
    """
    update_fields: dict[str, Any] = {
        "status": _status_str(status),
        "updated_at": datetime.now(UTC).isoformat(),
        **extra,
    }
    _get_dao().update(
        {"PK": _ingest_job_pk(namespace, job_id), "SK": "STATUS"},
        update_fields,
        auto_timestamp=False,
    )


def get_ingest_job(job_id: str, namespace: str = DEFAULT_NAMESPACE) -> dict | None:
    """Fetch an async ontology-ingest job's STATUS item."""
    return _get_dao().get({"PK": _ingest_job_pk(namespace, job_id), "SK": "STATUS"})


def list_ingest_jobs(namespace: str, status: str | None = None, limit: int = 1000) -> list[dict]:
    """Scan async ontology-ingest job items in a namespace with an optional status filter.

    Mirrors ``list_jobs``/``list_proposals`` for the ``#INGESTJOB#`` partition
    (created by ``upload ontology file`` / ingest-from-S3, distinct from both
    induction jobs and proposals). The PK pattern is
    ``{namespace}#INGESTJOB#{job_id}`` with SK ``"STATUS"``.
    """
    filter_parts = ["begins_with(PK, :pk_pfx)", "SK = :sk"]
    values: dict[str, Any] = {
        ":pk_pfx": f"{namespace}#INGESTJOB#",
        ":sk": "STATUS",
    }
    names: dict[str, str] = {}
    if status:
        names["#s"] = "status"
        filter_parts.append("#s = :st")
        values[":st"] = status

    kwargs: dict[str, Any] = {
        "FilterExpression": " AND ".join(filter_parts),
        "ExpressionAttributeValues": values,
        "Limit": limit,
    }
    if names:
        kwargs["ExpressionAttributeNames"] = names

    items: list[dict] = []
    last_key = None
    while len(items) < limit:
        if last_key:
            kwargs["ExclusiveStartKey"] = last_key
        resp = _get_table().scan(**kwargs)
        items.extend(resp.get("Items", []))
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
    return items[:limit]


# ── Generic async-job persistence (validate / infer-constraints / …) ───────
#
# Proposal-scoped async jobs (SHACL validation, constraint inference) persist
# under a ``#ASYNCJOB#`` partition so status survives task restarts.

# Statuses past which a job never changes. A job stuck in a non-terminal state
# with no live worker (task recycled mid-run) is swept to ``failed`` on read.
#
# Union of every job family's terminal states (induction ``ingested`` plus the
# async-job set). Lives here because ``induce_catalog`` imports this module.
TERMINAL_JOB_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled", "ingested"})

# A non-terminal job whose ``updated_at`` is older than this is considered
# orphaned (its worker thread died with the task) and reported as failed.
_STALE_JOB_SECONDS = int(os.getenv("ASYNC_JOB_STALE_SECONDS", "1800"))  # 30 min

# A proposal in an in-progress accept state with no ``updated_at`` heartbeat for
# ``_ACCEPT_STALE_SECONDS`` is swept to ``accept_failed`` on read. Statuses come
# from the generated enum because proposals.py imports this module.
_PROPOSAL_IN_PROGRESS_STATUSES: frozenset[str] = frozenset(
    {ProposalStatus.ACCEPTING.value, ProposalStatus.EMBEDDINGS_SYNC.value}
)
_PROPOSAL_ACCEPT_FAILED_STATUS = ProposalStatus.ACCEPT_FAILED.value
_ACCEPT_STALE_SECONDS = int(os.getenv("PROPOSAL_ACCEPT_STALE_SECONDS", "1800"))  # 30 min


def _async_job_pk(namespace: str, kind: str, job_id: str) -> str:
    # ``kind`` (e.g. "VALIDATE", "INFER") keeps the partitions from colliding
    # and never overlaps induction (#JOB#) or ingest (#INGESTJOB#) scans.
    return f"{namespace}#ASYNCJOB#{kind}#{job_id}"


def floats_to_decimal(obj: Any) -> Any:
    """Recursively convert float values to Decimal for DynamoDB compatibility (NaN and infinities become None)."""
    if isinstance(obj, float):
        return None if math.isnan(obj) or math.isinf(obj) else Decimal(str(obj))
    if isinstance(obj, dict):
        return {k: floats_to_decimal(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [floats_to_decimal(i) for i in obj]
    return obj


def put_async_job(kind: str, job_id: str, item: dict, namespace: str = DEFAULT_NAMESPACE) -> None:
    """Persist the initial async-job record. ``item`` is the wire-shape job dict."""
    now = datetime.now(UTC).isoformat()
    # Spread ``item`` FIRST, then stamp the server-controlled fields, so a
    # caller-supplied created_at/updated_at can never override them — the
    # staleness sweep relies on updated_at being a server timestamp.
    # A validation report's metrics are floats, which boto3 refuses.
    _get_dao().put(
        {
            **floats_to_decimal(item),
            "PK": _async_job_pk(namespace, kind, job_id),
            "SK": "STATUS",
            "namespace": namespace,
            "kind": kind,
            "created_at": now,
            "updated_at": now,
        },
        auto_timestamp=False,
    )


def update_async_job(kind: str, job_id: str, fields: dict, namespace: str = DEFAULT_NAMESPACE) -> None:
    """Update an async-job record (status/result/error). Reserved-word safe via the DAO."""
    _get_dao().update(
        {"PK": _async_job_pk(namespace, kind, job_id), "SK": "STATUS"},
        {**floats_to_decimal(fields), "updated_at": datetime.now(UTC).isoformat()},
        auto_timestamp=False,
    )


def sweep_stale_record(
    item: dict,
    *,
    is_in_progress: Callable[[str], bool],
    max_age_seconds: int,
    terminal_status: str,
    error_field: str,
    error_message: str,
    write: Callable[[dict], None],
    label: str,
    extra_fields: dict | None = None,
) -> dict:
    """Move a stale in-progress record to a terminal status, in place and in DDB.

    A worker that died with its ECS task (or hung past the task's lifetime)
    leaves its record non-terminal forever, so the client poll spins with no
    recovery path. On read, a record still reported as in-progress whose
    ``updated_at`` (falling back to ``created_at``) is older than
    ``max_age_seconds`` is written to ``terminal_status`` with ``error_message``
    on ``error_field``.

    ``write`` is called with the field dict and is best-effort: a DDB failure is
    logged and swallowed so it cannot 500 the poll (the next read retries). A
    ``ConditionalCheckFailedException`` means the row changed since it was read
    (a conditional ``write`` lost the race to the worker finishing), which is
    expected: it is logged at INFO and the row is returned unswept.

    Returns the same ``item``, mutated when swept, so callers can return it
    directly.
    """
    status = str(item.get("status", ""))
    if not is_in_progress(status):
        return item
    updated = item.get("updated_at") or item.get("created_at")
    if not updated:
        return item
    try:
        age = (datetime.now(UTC) - datetime.fromisoformat(updated)).total_seconds()
    except (ValueError, TypeError):
        return item
    if age < max_age_seconds:
        return item
    _log.warning("%s stale after %.0fs in status %s; marking %s", label, age, status, terminal_status)
    fields = {"status": terminal_status, error_field: error_message, **(extra_fields or {})}
    try:
        write(fields)
    except Exception as e:  # noqa: BLE001 (transient write failure; next read retries the sweep)
        if isinstance(e, ClientError) and e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            _log.info("%s: lost sweep race; row changed", label)
        else:
            _log.exception("%s: failed to mark stale record as %s", label, terminal_status)
        return item
    # Mirror exactly what was written to DDB onto the returned item.
    item.update(fields)
    return item


def _sweep_if_stale(kind: str, item: dict, namespace: str) -> dict:
    """Mark a non-terminal async job failed if it has gone stale (dead worker)."""
    return sweep_stale_record(
        item,
        is_in_progress=lambda s: s not in TERMINAL_JOB_STATUSES,
        max_age_seconds=_STALE_JOB_SECONDS,
        terminal_status="failed",
        error_field="error",
        error_message="Job worker did not complete (task restarted or timed out)",
        write=lambda fields: update_async_job(kind, item["job_id"], fields, namespace=namespace),
        label=f"Async job {item.get('job_id')} ({kind})",
    )


def get_async_job(kind: str, job_id: str, namespace: str = DEFAULT_NAMESPACE) -> dict | None:
    """Read an async job, sweeping it to ``failed`` if non-terminal but stale."""
    item = _get_dao().get({"PK": _async_job_pk(namespace, kind, job_id), "SK": "STATUS"})
    if item is None:
        return None
    return _sweep_if_stale(kind, item, namespace)


def _async_job_pk_prefix(namespace: str, kind: str) -> str:
    """PK prefix shared by every async-job row of ``kind`` in ``namespace``."""
    return f"{namespace}#ASYNCJOB#{kind}#"


def count_active_async_jobs(kind: str, namespace: str = DEFAULT_NAMESPACE) -> int:
    """Count non-terminal async jobs of ``kind`` in ``namespace``.

    Replaces the old in-memory ``[j for j in _jobs.values() if ...]`` concurrency
    guard once job records move to DynamoDB: a scan over the ``#ASYNCJOB#{kind}#``
    partition (SK ``STATUS``) counting rows whose ``status`` is not terminal. Each
    candidate is run through the staleness sweep so a dead-worker job that would
    otherwise block new submissions forever is first retired to ``failed`` and
    therefore not counted as active.
    """
    filter_parts = ["begins_with(PK, :pk_pfx)", "SK = :sk"]
    values: dict[str, Any] = {
        ":pk_pfx": _async_job_pk_prefix(namespace, kind),
        ":sk": "STATUS",
    }
    kwargs: dict[str, Any] = {
        "FilterExpression": " AND ".join(filter_parts),
        "ExpressionAttributeValues": values,
    }
    items, _ = _scan_page(kwargs, None, None)
    active = 0
    for item in items:
        swept = _sweep_if_stale(kind, item, namespace)
        if str(swept.get("status", "")) not in TERMINAL_JOB_STATUSES:
            active += 1
    return active


def _job_scan_kwargs(namespace: str, status: str | None, source_type: str | None) -> dict[str, Any]:
    """Scan kwargs selecting a namespace's job-status rows, with optional filters."""
    filter_parts: list[str] = ["begins_with(PK, :pk_pfx)", "SK = :sk"]
    values: dict[str, Any] = {
        ":pk_pfx": job_pk_prefix(namespace),
        ":sk": "STATUS",
    }
    names: dict[str, str] = {}
    if status:
        # `status` is a DynamoDB reserved word — must be aliased.
        names["#s"] = "status"
        filter_parts.append("#s = :st")
        values[":st"] = status
    if source_type is not None:
        # Mirror list_proposals' asymmetric backfill rule.
        if source_type == "STRUCTURED":
            filter_parts.append("(source_type = :src OR attribute_not_exists(source_type))")
        else:
            filter_parts.append("source_type = :src")
        values[":src"] = source_type

    kwargs: dict[str, Any] = {
        "FilterExpression": " AND ".join(filter_parts),
        "ExpressionAttributeValues": values,
    }
    if names:
        kwargs["ExpressionAttributeNames"] = names
    return kwargs


def job_pk_prefix(namespace: str) -> str:
    """PK prefix shared by every job row in ``namespace`` (``{namespace}#JOB#``)."""
    return f"{namespace}#JOB#"


def list_jobs(
    namespace: str = DEFAULT_NAMESPACE,
    status: str | None = None,
    source_type: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Scan induction job items in a namespace with optional filters.

    Mirrors ``list_proposals`` for the JOB partition. The PK pattern is
    ``{namespace}#JOB#{job_id}`` with SK ``"STATUS"``; the scan begins-with
    on the PK prefix and matches on the SK so we only return job-status
    rows (not proposal-artifact rows that share the JOB partition).

    ``source_type`` filter semantics match ``list_proposals``:
      - ``None``: no filter.
      - ``"STRUCTURED"``: matches items with the attribute set to
        ``"STRUCTURED"`` AND items that lack the attribute entirely
        (pre-schema-delta data).
      - ``"UNSTRUCTURED"``: matches only items with the attribute set
        to ``"UNSTRUCTURED"`` exactly.
    """
    items, _ = _scan_page(_job_scan_kwargs(namespace, status, source_type), limit, None)
    return items


def list_jobs_page(
    namespace: str = DEFAULT_NAMESPACE,
    status: str | None = None,
    source_type: str | None = None,
    limit: int = 50,
    exclusive_start_key: dict[str, str] | None = None,
) -> tuple[list[dict], dict[str, str] | None]:
    """One page of :func:`list_jobs` for a list route: ``(items, next_key)``.

    ``next_key`` is the DynamoDB key to resume from (pass it back as
    ``exclusive_start_key``), or ``None`` when the scan is exhausted. The read is
    capped at :data:`MAX_SCAN_CALLS_PER_PAGE` scan calls, so a page may hold
    fewer than ``limit`` items — or none — while ``next_key`` is still set; see
    :func:`_scan_page`.
    """
    kwargs = _job_scan_kwargs(namespace, status, source_type)
    return _scan_page(kwargs, limit, exclusive_start_key, max_calls=MAX_SCAN_CALLS_PER_PAGE)


# Upper bound on DynamoDB read calls (each reads at most 1 MB) one list-route
# request makes. Namespace scoping on the job and proposal scans is a filter, not
# a key condition, so without a cap a namespace with few rows in a large table
# would read the whole table in one request. When the cap is hit the page is
# returned short (possibly empty) with a resume key.
MAX_SCAN_CALLS_PER_PAGE = 10


def _item_key(item: dict) -> dict[str, str]:
    return {"PK": item["PK"], "SK": item["SK"]}


def _read_page(
    read: Callable[..., dict],
    kwargs: dict[str, Any],
    limit: int | None,
    exclusive_start_key: dict[str, str] | None,
    *,
    max_calls: int | None,
) -> tuple[list[dict], dict[str, str] | None]:
    """Collect up to ``limit`` filtered matches from ``read`` (a table's ``scan``/``query``).

    Starts after ``exclusive_start_key``. ``limit=None`` collects every match and
    ``max_calls=None`` removes the read budget — internal callers that must see
    the complete set use both.

    DynamoDB applies a ``FilterExpression`` after reading, so one call may hold
    fewer matches than wanted (keep reading) or more (truncate). Whenever the
    page fills, the resume key is the primary key of the last item RETURNED: any
    item key is a valid ``ExclusiveStartKey`` and the read resumes strictly after
    it, so the next page neither skips nor repeats an item. The call's own
    ``LastEvaluatedKey`` is not used there — on truncation it would skip the
    remainder, and it may be a row the filter rejects.

    When ``max_calls`` reads have run without filling the page or reaching the
    end, the matches so far are returned with that ``LastEvaluatedKey`` (a
    position, possibly a filtered-out row) so the next request continues where
    this one stopped. Tokens are scoped to the listing, not to the key's ``PK``
    (see :mod:`coa_ontology.pagination`), so that key round-trips.
    """
    if limit is not None and limit <= 0:
        return [], None
    if exclusive_start_key:
        kwargs["ExclusiveStartKey"] = exclusive_start_key
    items: list[dict] = []
    calls = 0
    while True:
        resp = read(**kwargs)
        calls += 1
        page = resp.get("Items", [])
        last_key = resp.get("LastEvaluatedKey")
        if limit is not None:
            room = limit - len(items)
            if len(page) > room or (len(page) == room and last_key):
                items.extend(page[:room])
                return items, _item_key(items[-1])
        items.extend(page)
        if not last_key:
            return items, None
        if max_calls is not None and calls >= max_calls:
            return items, last_key
        kwargs["ExclusiveStartKey"] = last_key


def _scan_page(
    kwargs: dict[str, Any],
    limit: int | None,
    exclusive_start_key: dict[str, str] | None,
    *,
    max_calls: int | None = None,
) -> tuple[list[dict], dict[str, str] | None]:
    """:func:`_read_page` over a table ``Scan``."""
    return _read_page(_get_table().scan, kwargs, limit, exclusive_start_key, max_calls=max_calls)


def get_reviewed_proposal(job_id: str, kind: str = "ontology", namespace: str = DEFAULT_NAMESPACE) -> dict | None:
    """Retrieve a user-reviewed proposal artifact record.

    Args:
        job_id: ID of the job the proposal belongs to.
        kind: Artifact kind, ``"ontology"`` or ``"r2rml"``.
        namespace: Namespace the proposal belongs to.

    Returns:
        The reviewed-artifact item, or None if none was stored.
    """
    sk = f"PROPOSAL#user_reviewed_{kind}"
    resp = _get_table().get_item(Key={"PK": _job_pk(namespace, job_id), "SK": sk})
    return resp.get("Item")


# ── Proposal storage (PK={namespace}#PROPOSAL#{id}) ─────────────────────


def create_proposal(
    proposal_id: str,
    job_id: str,
    namespace: str,
    ontology_id: str,
    proposal_type: str,
    ontology_turtle: str,
    r2rml_turtle: str,
    source_type: str = "STRUCTURED",
    metadata: dict | None = None,
):
    """Create a new proposal record. Turtle content is stored in S3.

    ``source_type`` is a top-level attribute so ``list_proposals`` can filter on
    it server-side; an item without it counts as ``"STRUCTURED"``.
    """
    ts = datetime.now(UTC).isoformat()

    # Store large content in S3 — both original (immutable) and latest (overwritten on edits)
    _put_artifact_s3(namespace, proposal_id, "ontology", ontology_turtle, version="original")
    onto_key = _proposal_s3_key(namespace, proposal_id, "ontology", "latest")
    _get_s3().copy_object(
        Bucket=_S3_BUCKET,
        Key=onto_key,
        CopySource={"Bucket": _S3_BUCKET, "Key": _proposal_s3_key(namespace, proposal_id, "ontology", "original")},
    )
    if r2rml_turtle:
        _put_artifact_s3(namespace, proposal_id, "r2rml", r2rml_turtle, version="original")
        r2rml_key = _proposal_s3_key(namespace, proposal_id, "r2rml", "latest")
        _get_s3().copy_object(
            Bucket=_S3_BUCKET,
            Key=r2rml_key,
            CopySource={"Bucket": _S3_BUCKET, "Key": _proposal_s3_key(namespace, proposal_id, "r2rml", "original")},
        )
    else:
        r2rml_key = ""

    # Store matches in S3 if present (can be large with candidates + definitions).
    matches_s3_key = ""
    if metadata and "matches" in metadata:
        matches_s3_key = put_proposal_matches_s3(proposal_id, metadata.pop("matches"), namespace=namespace)

    # A full put overwrites the row, so carry over the stub's trigger-time
    # created_at (best-effort; falls back to ``ts``).
    created_at = ts
    try:
        existing = _get_table().get_item(Key={"PK": _proposal_pk(namespace, proposal_id), "SK": "META"}).get("Item")
        if existing and existing.get("created_at"):
            created_at = existing["created_at"]
    except ClientError:
        pass

    item: dict[str, Any] = {
        "PK": _proposal_pk(namespace, proposal_id),
        "SK": "META",
        "proposal_id": proposal_id,
        "job_id": job_id,
        "namespace": namespace,
        "ontology_id": ontology_id,
        "proposal_type": proposal_type,
        "source_type": source_type,
        "status": "pending",
        "ontology_s3_key": onto_key,
        "r2rml_s3_key": r2rml_key,
        "matches_s3_key": matches_s3_key,
        "created_at": created_at,
        "updated_at": ts,
    }
    if metadata:
        item["metadata"] = metadata
    _get_table().put_item(Item=item)


def create_proposal_stub(
    proposal_id: str,
    job_id: str,
    namespace: str,
    ontology_id: str,
    source_type: str = "STRUCTURED",
    label: str = "Induced Structured Ontology",
) -> None:
    """Write an in-progress PROPOSAL stub row at induction TRIGGER time.

    Makes a running induction visible in the proposals list. The stub has
    ``status="inducing"`` and empty S3 keys; the worker upserts it to ``pending``
    via ``create_proposal`` (keeping ``created_at``) or flips it to ``failed`` via
    ``update_proposal``. ``proposal_id`` is the job_id.
    """
    ts = datetime.now(UTC).isoformat()
    _get_table().put_item(
        Item={
            "PK": _proposal_pk(namespace, proposal_id),
            "SK": "META",
            "proposal_id": proposal_id,
            "job_id": job_id,
            "namespace": namespace,
            "ontology_id": ontology_id,
            "proposal_type": "induction",
            "source_type": source_type,
            "status": "inducing",
            "ontology_s3_key": "",
            "r2rml_s3_key": "",
            "matches_s3_key": "",
            "created_at": ts,
            "updated_at": ts,
            "metadata": {"label": label},
        }
    )


def _matches_json_default(o):
    """json.dumps default for DynamoDB-sourced payloads.

    Coerce ``Decimal`` values (matches round-tripped through a DDB read arrive
    as Decimal) into JSON-native numbers, else json.dumps raises
    ``Object of type Decimal is not JSON serializable``.
    """
    if isinstance(o, Decimal):
        return int(o) if o == o.to_integral_value() else float(o)
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


def _proposal_matches_s3_key(namespace: str, proposal_id: str, version: str = "latest") -> str:
    """S3 key for a proposal's offloaded ``matches.json``.

    Distinct from ``_proposal_s3_key`` (which is Turtle-only, suffixing
    ``.ttl``): matches are JSON. Kept as the single source of truth for the key
    so the write (``put_proposal_matches_s3``), the read
    (``get_proposal_by_id``) and the presign (``presign_proposal_matches``) can
    never drift.
    """
    return f"{_S3_PROPOSALS_PREFIX}/{namespace}/{proposal_id}/{version}/matches.json"


def put_proposal_matches_s3(
    proposal_id: str,
    matches: list,
    namespace: str = DEFAULT_NAMESPACE,
    version: str = "latest",
) -> str:
    """Offload a proposal's grounding ``matches`` to S3 and return the key.

    ``matches`` (with candidates + definitions) routinely exceed the DynamoDB
    400 KB item limit, so they live in S3 — ``create_proposal`` does this on
    first write and ``get_proposal_by_id`` hydrates them back. Any path that
    rebuilds matches (e.g. grounding overrides) MUST use this instead of
    writing them inline into ``metadata``, or the UpdateItem fails with
    ``Item size has exceeded the maximum allowed size``.
    """
    key = _proposal_matches_s3_key(namespace, proposal_id, version)
    _get_s3().put_object(
        Bucket=_S3_BUCKET,
        Key=key,
        Body=json.dumps({"matches": matches}, default=_matches_json_default).encode("utf-8"),
        ContentType="application/json",
    )
    return key


def presign_proposal_matches(
    namespace: str,
    proposal_id: str,
    expires_in: int = 3600,
    *,
    s3_key: str | None = None,
) -> str | None:
    """Presigned S3 GET URL for a proposal's ``matches.json`` (``None`` if absent).

    The matches counterpart to :func:`presign_proposal_artifact`: lets the
    browser fetch the full grounding-match list directly from S3, bypassing the
    6 MB API Gateway / Lambda response cap that inlining the list in
    ``GET /proposals/{id}`` would hit on wide schemas (thousands of tables ×
    up-to-30 candidates each). Returns ``None`` when no matches object exists
    (all-novel inductions skip the write; pre-offload legacy proposals carry the
    list inline instead), so the caller can fall back accordingly.
    """
    key = s3_key or _proposal_matches_s3_key(namespace, proposal_id)
    s3 = _get_s3()
    try:
        s3.head_object(Bucket=_S3_BUCKET, Key=key)
    except ClientError as e:
        # A genuine "object not found" (404 / NoSuchKey) means there is nothing
        # to offer -> None. Any other error (permissions, throttling, network)
        # is real and must propagate rather than be silently swallowed.
        code = e.response.get("Error", {}).get("Code")
        if code in ("404", "NoSuchKey", "NotFound"):
            return None
        raise
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": _S3_BUCKET, "Key": key},
        ExpiresIn=expires_in,
    )


def put_proposal_constraints(namespace: str, proposal_id: str, constraint_config_json: str) -> str:
    """Offload a proposal's constraint config to S3 and return the key.

    Public counterpart to ``put_proposal_matches_s3`` — keeps the ``constraints``
    artifact-name contract in one place (it's the same name ``get_proposal_by_id``
    hydrates from) instead of callers reaching into the private ``_put_artifact_s3``.
    """
    return _put_artifact_s3(namespace, proposal_id, "constraints", constraint_config_json)


def presign_proposal_constraints(
    namespace: str,
    proposal_id: str,
    expires_in: int = 3600,
) -> str | None:
    """Presigned S3 GET URL for a proposal's ``constraint_config`` (``None`` if absent).

    The constraints counterpart to :func:`presign_proposal_matches`: lets the
    browser fetch the full constraint config directly from S3, bypassing the
    6 MB API Gateway / Lambda response cap that inlining it in
    ``GET /proposals/{id}`` would hit on wide schemas. Returns ``None`` when no
    constraints artifact exists (proposals without constraints, or legacy
    proposals that never offloaded), so the caller can fall back to the inline
    value or ``null`` accordingly.
    """
    key = _proposal_s3_key(namespace, proposal_id, "constraints")
    s3 = _get_s3()
    try:
        s3.head_object(Bucket=_S3_BUCKET, Key=key)
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code")
        if code in ("404", "NoSuchKey", "NotFound"):
            return None
        raise
    return s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": _S3_BUCKET, "Key": key},
        ExpiresIn=expires_in,
    )


def _sweep_proposal_if_stale(proposal_id: str, namespace: str, item: dict) -> dict:
    """Sweep a proposal stuck in an in-progress accept past ``_ACCEPT_STALE_SECONDS`` to ``accept_failed``."""
    return sweep_stale_record(
        item,
        is_in_progress=lambda s: s in _PROPOSAL_IN_PROGRESS_STATUSES,
        max_age_seconds=_ACCEPT_STALE_SECONDS,
        terminal_status=_PROPOSAL_ACCEPT_FAILED_STATUS,
        error_field="accept_error",
        error_message="Accept worker did not complete (task restarted or timed out); re-accept to retry",
        write=lambda fields: update_proposal(proposal_id, namespace=namespace, **fields),
        label=f"Proposal {proposal_id} (ns={namespace})",
        extra_fields={"accept_progress": {"step": "unknown", "state": "stale"}},
    )


def get_proposal_by_id(
    proposal_id: str,
    namespace: str = DEFAULT_NAMESPACE,
    hydrate_turtle: bool = True,
    hydrate_matches: bool = True,
    hydrate_constraints: bool = True,
    *,
    consistent: bool = False,
) -> dict | None:
    """Fetch a proposal's META item, hydrating S3-offloaded content.

    Args:
        proposal_id: ID of the proposal to fetch.
        namespace: Namespace the proposal belongs to.
        hydrate_turtle: When True, re-read the authoritative ontology/R2RML
            Turtle from S3; skip this (possibly multi-MB) read when only
            metadata is needed.
        hydrate_matches: When True, re-read the offloaded grounding ``matches``
            list from S3 into ``metadata["matches"]``. Server-side consumers
            that operate on the full list (e.g. grounding-override rebuild) need
            this. The detail endpoint sets it False and serves matches
            out-of-band via a presigned S3 URL instead, because the list can
            exceed the 6 MB API Gateway / Lambda response cap on wide schemas.
        hydrate_constraints: When True, re-read the offloaded
            ``constraint_config`` from S3 into ``metadata["constraint_config"]``.
            The detail endpoint sets it False and serves constraints out-of-band
            via a presigned S3 URL instead, because the config can exceed the
            6 MB API Gateway / Lambda response cap on wide schemas.
        consistent: When True, read the META item strongly consistently, for a
            check whose answer decides a write (such as whether a review ended).

    Returns:
        The proposal item (with matches/Turtle/constraints hydrated from S3
        when the corresponding flag is set), or None if no such proposal exists.
    """
    read = {"ConsistentRead": True} if consistent else {}
    resp = _get_table().get_item(Key={"PK": _proposal_pk(namespace, proposal_id), "SK": "META"}, **read)
    item = resp.get("Item")
    if not item:
        return None
    # Recover a proposal orphaned by a dead accept worker before anything else
    # reads its status (the GET poll, the accept in-progress guard, etc.).
    item = _sweep_proposal_if_stale(proposal_id, namespace, item)
    # The S3 copy is authoritative, so it is always re-read.
    if hydrate_turtle and item.get("ontology_s3_key"):
        item["ontology_turtle"] = _get_s3_text(item["ontology_s3_key"]) or ""
    if hydrate_turtle and item.get("r2rml_s3_key"):
        item["r2rml_turtle"] = _get_s3_text(item["r2rml_s3_key"]) or ""
    # Hydrate matches from S3
    if hydrate_matches and item.get("matches_s3_key") and not (item.get("metadata", {}) or {}).get("matches"):
        try:
            key = item["matches_s3_key"]
            raw = _get_s3().get_object(Bucket=_S3_BUCKET, Key=key)["Body"].read().decode("utf-8")
            matches_data = json.loads(raw)
            if "metadata" not in item:
                item["metadata"] = {}
            item["metadata"]["matches"] = matches_data.get("matches", [])
        # Narrow to the actual failure modes (S3 transport, corrupt JSON, shape) so a
        # programming error surfaces instead of being swallowed as a graceful degrade.
        except (ClientError, BotoCoreError, json.JSONDecodeError, KeyError) as e:
            _log.warning("matches hydration failed for %s in %s: %s", proposal_id, namespace, e)
    # Hydrate constraint_config from S3
    if hydrate_constraints and (item.get("metadata") or {}).get("has_constraint_config"):
        try:
            raw = _get_artifact_s3(namespace, proposal_id, "constraints")
            if raw:
                if "metadata" not in item:
                    item["metadata"] = {}
                item["metadata"]["constraint_config"] = json.loads(raw)
        except (ClientError, BotoCoreError, json.JSONDecodeError) as e:
            _log.warning("constraint_config hydration failed for %s in %s: %s", proposal_id, namespace, e)
    return item


def list_proposals(
    namespace: str | None = None,
    ontology_id: str | None = None,
    status: str | None = None,
    proposal_type: str | None = None,
    source_type: str | None = None,
    limit: int | None = 50,
) -> list[dict]:
    """Scan proposals with optional filters, newest first.

    Results are ordered newest first by ``created_at``, and ``limit`` keeps the
    NEWEST ``limit`` matches. Pass ``limit=None`` to return ALL matches — used
    by cleanup paths that must not silently truncate (e.g. deleting every
    proposal grounded against an ontology). ``source_type`` filter semantics:
      - ``None`` (default): no filter on source_type — every proposal
        regardless of source type is returned.
      - ``"STRUCTURED"``: items whose ``source_type`` attribute equals
        ``"STRUCTURED"`` AND items that lack the attribute entirely
        (pre-schema-delta data is treated as structured for backward
        compatibility).
      - ``"UNSTRUCTURED"``: items whose ``source_type`` attribute equals
        ``"UNSTRUCTURED"`` exactly. Pre-delta items that lack the
        attribute are NEVER returned for this filter.
    """
    if limit is not None and limit <= 0:
        return []
    # Drain the scan, then keep the newest ``limit`` matches. A Scan returns
    # items in no useful order, so stopping at the first ``limit`` matches would
    # give an arbitrary subset once a namespace holds more than ``limit`` of them —
    # a caller asking for the latest induction could get only older ones.
    kwargs = _proposal_scan_kwargs(namespace, ontology_id, status, proposal_type, source_type)
    items, _ = _scan_page(kwargs, None, None)
    items.sort(key=_newest_first_key, reverse=True)
    return items if limit is None else items[:limit]


def _proposal_created(item: dict) -> str:
    """``created_at`` for ordering; ISO-8601 UTC sorts chronologically, a row without one sorts last."""
    return str(item.get("created_at") or "-")


def _newest_first_key(item: dict) -> tuple[str, str]:
    # PK breaks ties so the order (and therefore every page boundary) is total.
    return (_proposal_created(item), str(item.get("PK", "")))


def list_proposals_newest_page(
    namespace: str | None = None,
    ontology_id: str | None = None,
    status: str | None = None,
    proposal_type: str | None = None,
    source_type: str | None = None,
    limit: int = 50,
    after: dict[str, str] | None = None,
) -> tuple[list[dict], dict[str, str] | None]:
    """One newest-first page of :func:`list_proposals`: ``(items, next_key)``.

    ``after`` is the ``next_key`` of the previous page: ``{"PK": <proposal PK>,
    "SK": <its created_at>}`` of the last item returned. The page holds the next
    ``limit`` proposals strictly older than it in (created_at, PK) order, so a
    proposal created or deleted between pages never shifts or repeats the rest.
    """
    items = list_proposals(namespace, ontology_id, status, proposal_type, source_type, limit=None)
    if after:
        cursor = (after["SK"], after["PK"])
        items = [i for i in items if _newest_first_key(i) < cursor]
    page = items[:limit]
    if len(items) <= limit or not page:
        return page, None
    last = page[-1]
    return page, {"PK": str(last["PK"]), "SK": _proposal_created(last)}


def proposal_pk_prefix(namespace: str) -> str:
    """PK prefix shared by every proposal row in ``namespace`` (``{namespace}#PROPOSAL#``)."""
    return f"{namespace}{PROPOSAL_PK_MARKER}"


def _proposal_scan_kwargs(
    namespace: str | None,
    ontology_id: str | None,
    status: str | None,
    proposal_type: str | None,
    source_type: str | None,
) -> dict[str, Any]:
    """Scan kwargs selecting proposal META rows, with optional filters."""
    filter_parts, values, names = [], {}, {}
    if namespace:
        filter_parts.append("begins_with(PK, :ns_pfx)")
        values[":ns_pfx"] = proposal_pk_prefix(namespace)
    else:
        filter_parts.append("contains(PK, :proposal_marker)")
        values[":proposal_marker"] = PROPOSAL_PK_MARKER
    if ontology_id:
        filter_parts.append("ontology_id = :oid")
        values[":oid"] = ontology_id
    if status:
        # `status` is a DynamoDB reserved word — must be aliased.
        names["#s"] = "status"
        filter_parts.append("#s = :st")
        values[":st"] = status
    if proposal_type:
        filter_parts.append("proposal_type = :pt")
        values[":pt"] = proposal_type
    if source_type is not None:
        # Pre-delta items lack the attribute entirely. The asymmetric
        # backfill rule treats those as STRUCTURED only; an explicit
        # filter for UNSTRUCTURED never matches them.
        if source_type == "STRUCTURED":
            filter_parts.append("(source_type = :src OR attribute_not_exists(source_type))")
        else:
            filter_parts.append("source_type = :src")
        values[":src"] = source_type

    filter_parts.append("SK = :meta")
    values[":meta"] = "META"

    kwargs: dict = {
        "FilterExpression": " AND ".join(filter_parts),
        "ExpressionAttributeValues": values,
    }
    if names:
        kwargs["ExpressionAttributeNames"] = names

    return kwargs


def update_proposal(
    proposal_id: str,
    namespace: str = DEFAULT_NAMESPACE,
    *,
    expected_status: str | None = None,
    expected_status_not: str | None = None,
    expected_status_in: Collection[str] | None = None,
    expected_studio_revision: int | None = None,
    expected_no_studio: bool = False,
    **fields,
) -> None:
    """Update proposal fields.

    ``expected_status`` makes the write conditional on the stored status (the
    accept handler's ``pending|updated → accepting`` transition, so concurrent
    accepts cannot both spawn workers). ``expected_status_not`` applies the write
    only while the status is NOT that value (``_accept_fail`` cannot downgrade an
    ``accepted`` proposal). A failed condition raises
    ``ConditionalCheckFailedException``.

    ``expected_status_in`` lets the write apply only while the stored status is one of several
    (``#s IN (...)``). The proposal's own Turtle edits use it with the statuses still in review.

    The three status guards are mutually exclusive: passing two is a programming error.

    ``expected_studio_revision`` narrows ``expected_status`` further: the write also needs the
    proposal's designer draft to still be at that revision (``studio.revision``). Accept uses
    it so the revision the user reviewed is the one that is published.

    ``expected_no_studio`` narrows ``expected_status`` or ``expected_status_in`` the other way: the
    write also needs the proposal to have no designer draft (``attribute_not_exists(studio)``). The
    Turtle edits and the accept of a proposal without a draft use it, so an open of the designer
    that lands after their read makes them fail instead of writing past the draft.
    """
    if expected_status is not None and expected_status_not is not None:
        raise ValueError("expected_status and expected_status_not are mutually exclusive")
    if expected_status_in is not None and (expected_status is not None or expected_status_not is not None):
        raise ValueError("expected_status_in excludes expected_status and expected_status_not")
    if expected_studio_revision is not None and expected_status is None:
        raise ValueError("expected_studio_revision needs expected_status")
    if expected_no_studio and expected_status is None and expected_status_in is None:
        raise ValueError("expected_no_studio needs expected_status or expected_status_in")
    fields["updated_at"] = datetime.now(UTC).isoformat()
    expr_parts, values, names = [], {}, {}
    for k, v in fields.items():
        safe = k.replace("#", "_")
        if k == "status":
            names["#s"] = "status"
            expr_parts.append(f"#s = :{safe}")
        else:
            expr_parts.append(f"{k} = :{safe}")
        values[f":{safe}"] = v
    kwargs: dict[str, Any] = {
        "Key": {"PK": _proposal_pk(namespace, proposal_id), "SK": "META"},
        "UpdateExpression": "SET " + ", ".join(expr_parts),
        "ExpressionAttributeValues": values,
    }
    if expected_status is not None:
        names["#s"] = "status"
        values[":expected_status"] = expected_status
        kwargs["ConditionExpression"] = "#s = :expected_status"
        if expected_studio_revision is not None:
            names["#st"] = "studio"
            names["#rev"] = "revision"
            values[":expected_studio_revision"] = expected_studio_revision
            kwargs["ConditionExpression"] += " AND #st.#rev = :expected_studio_revision"
    elif expected_status_in is not None:
        names["#s"] = "status"
        allowed = [f":expected_status_{i}" for i in range(len(expected_status_in))]
        values.update(zip(allowed, expected_status_in, strict=True))
        kwargs["ConditionExpression"] = f"#s IN ({', '.join(allowed)})"
    elif expected_status_not is not None:
        # ``attribute_not_exists`` keeps the guard correct for a legacy row that
        # predates the status field — absent status is not the forbidden value.
        names["#s"] = "status"
        values[":forbidden_status"] = expected_status_not
        kwargs["ConditionExpression"] = "attribute_not_exists(#s) OR #s <> :forbidden_status"
    if expected_no_studio:
        names["#st"] = "studio"
        kwargs["ConditionExpression"] += " AND attribute_not_exists(#st)"
    if names:
        kwargs["ExpressionAttributeNames"] = names
    _get_table().update_item(**kwargs)


# ── Namespace registry (PK=NAMESPACE#{ns}) ──────────────────────────────
#
# These sort-key patterns live under ``PK=NAMESPACE#{namespace}``:
#
#   SK=META                          namespace descriptor (backend, embedding
#                                    model / dims / index, graph URI prefix,
#                                    counters, timestamps).
#   SK=ONTOLOGY#{ontology_id}        one row per ontology imported into the
#                                    namespace, carrying the catalog-level
#                                    metadata (uri, title, counts, graph_uri,
#                                    embedding_index, etc.).
#   SK=VERSION#{n:06d}               one row per published ontology version.
#   SK=ACTIVE                        the version currently deployed.
#   SK=DEPLOY#{deployment_id}        one row per deploy / rollback attempt.
#   SK=DEPLOYLOCK                    the running-deployment lock.
#
# The last four are owned by ``coa_ontology.versions.registry``; this module only
# deletes them with the rest of the partition (``delete_all_namespace_items``).
#
# This registry is the authoritative list of "what ontologies exist in
# namespace X" — it supports a single-partition ``Query`` for the list,
# independent of whether the graph store is reachable.


def put_namespace_meta(namespace: str, data: dict | None = None) -> dict:
    """Upsert the namespace META row. Creates it on first call.

    Only the fields supplied in ``data`` are written; ``created_at`` is
    preserved across updates. Returns the written item.
    """
    ts = datetime.now(UTC).isoformat()
    table = _get_table()
    existing = table.get_item(Key={"PK": _namespace_pk(namespace), "SK": "META"}).get("Item")
    item: dict[str, Any] = {
        "PK": _namespace_pk(namespace),
        "SK": "META",
        "namespace": namespace,
        "created_at": (existing or {}).get("created_at", ts),
        "updated_at": ts,
    }
    if existing:
        item = {**existing, **item}
    if data:
        item.update({k: v for k, v in data.items() if v is not None})
    table.put_item(Item=item)
    return item


def get_namespace_meta(namespace: str) -> dict | None:
    """Fetch a namespace's META item."""
    resp = _get_table().get_item(Key={"PK": _namespace_pk(namespace), "SK": "META"})
    return resp.get("Item")


def put_ontology_registry(namespace: str, ontology_id: str, data: dict) -> dict:
    """Create or replace the ONTOLOGY#{id} registry row.

    ``ontology_id`` is the ontology's identifier within the namespace (the
    ontology IRI, matching the value stored on the proposal and used as
    the primary key of the graph-store ontology node).
    """
    ts = datetime.now(UTC).isoformat()
    existing = _get_table().get_item(Key={"PK": _namespace_pk(namespace), "SK": _ontology_sk(ontology_id)}).get("Item")
    item: dict[str, Any] = {
        "PK": _namespace_pk(namespace),
        "SK": _ontology_sk(ontology_id),
        "namespace": namespace,
        "ontology_id": ontology_id,
        "created_at": (existing or {}).get("created_at", ts),
        "updated_at": ts,
    }
    if existing:
        item = {**existing, **item}
    item.update({k: v for k, v in data.items() if v is not None})
    # A full (re)write completes any transient lifecycle state. If the row being
    # replaced carried a transient ``status`` (``ingesting`` stub written at
    # async-upload trigger time, or ``deleting``) and the caller didn't supply a
    # fresh ``status``, drop it — a fully-ingested ontology has no status (that's
    # the shape every normally-loaded row has). Without this the "ingesting" stub
    # status would survive the merge and the row would look perpetually in-flight.
    if "status" not in data and item.get("status") in ("ingesting", "deleting"):
        item.pop("status", None)
    _get_table().put_item(Item=item)
    return item


def get_ontology_registry(namespace: str, ontology_id: str) -> dict | None:
    """Fetch a single ontology's registry row from a namespace."""
    resp = _get_table().get_item(Key={"PK": _namespace_pk(namespace), "SK": _ontology_sk(ontology_id)})
    return resp.get("Item")


def get_ontology_registry_by_uri(namespace: str, uri: str) -> dict | None:
    """Look up an ontology row by its ``uri`` attribute.

    Implemented as a single-partition Query + client-side filter. For
    namespaces with many ontologies a ``uri``-keyed GSI is the right next
    step; for now the namespaces we operate against carry at most a few
    dozen ontologies so this is fine.
    """
    rows = list_ontologies_registry(namespace=namespace)
    for r in rows:
        if r.get("uri") == uri:
            return r
    return None


def list_ontologies_registry(
    namespace: str,
    ontology_type: str | None = None,
    domain_tag: str | None = None,
    limit: int | None = None,
) -> list[dict]:
    """List ontology rows for a namespace.

    Single-partition ``Query`` on ``PK=NAMESPACE#{ns}`` with SK prefix
    ``ONTOLOGY#``. Additional filters are applied server-side.

    Pagination: a ``FilterExpression`` (e.g. ``ontology_type``) is applied by
    DynamoDB *after* reading up to 1 MB per page, so a single ``query`` page can
    return zero matches even when matching rows exist on a later page. When
    ``limit`` is ``None`` we drain every page (``LastEvaluatedKey`` loop) so
    callers that must not miss a match — notably the delete guard's
    induced-ontology presence check — see the complete set. A positive ``limit``
    keeps the single-page fast path used by the paginated list endpoint.
    """
    expr = "PK = :pk AND begins_with(SK, :skp)"
    values: dict[str, Any] = {":pk": _namespace_pk(namespace), ":skp": "ONTOLOGY#"}
    filter_parts: list[str] = []
    if ontology_type:
        filter_parts.append("ontology_type = :otype")
        values[":otype"] = ontology_type
    if domain_tag:
        filter_parts.append("contains(domain_tags, :dt)")
        values[":dt"] = domain_tag

    kwargs: dict[str, Any] = {
        "KeyConditionExpression": expr,
        "ExpressionAttributeValues": values,
    }
    if filter_parts:
        kwargs["FilterExpression"] = " AND ".join(filter_parts)
    if limit:
        kwargs["Limit"] = limit

    items: list[dict] = []
    seen_keys: set[str] = set()
    while limit is None or len(items) < limit:
        resp = _get_table().query(**kwargs)
        items.extend(resp.get("Items", []))
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
        # Defensive: real DynamoDB always advances the pagination cursor, but a
        # malformed/mocked response returning the same (or a non-serializable)
        # key would otherwise spin forever. Break if the cursor repeats.
        key_id = repr(sorted(last_key.items())) if isinstance(last_key, dict) else repr(last_key)
        if key_id in seen_keys:
            break
        seen_keys.add(key_id)
        kwargs["ExclusiveStartKey"] = last_key
    return items if limit is None else items[:limit]


def list_ontologies_registry_page(
    namespace: str,
    ontology_type: str | None = None,
    domain_tag: str | None = None,
    attribute_equals: dict[str, str] | None = None,
    limit: int = 50,
    exclusive_start_key: dict[str, str] | None = None,
) -> tuple[list[dict], dict[str, str] | None]:
    """One page of a namespace's ontology registry rows: ``(items, next_key)``.

    The paged variant of :func:`list_ontologies_registry` behind the
    ``ListOntologies`` route. ``attribute_equals`` adds exact-match filters on
    further registry attributes (e.g. ``{"uri": ...}``), applied in DynamoDB so
    they page correctly rather than thinning each page afterwards. Same resume
    and read-budget rules as :func:`list_jobs_page`: a page may be short or empty
    while ``next_key`` is still set.
    """
    values: dict[str, Any] = {":pk": _namespace_pk(namespace), ":skp": "ONTOLOGY#"}
    names: dict[str, str] = {}
    filter_parts: list[str] = []
    if ontology_type:
        filter_parts.append("ontology_type = :otype")
        values[":otype"] = ontology_type
    if domain_tag:
        filter_parts.append("contains(domain_tags, :dt)")
        values[":dt"] = domain_tag
    # Alias every extra attribute: several registry attribute names are
    # DynamoDB reserved words.
    for i, (attr, want) in enumerate(sorted((attribute_equals or {}).items())):
        names[f"#f{i}"] = attr
        values[f":f{i}"] = want
        filter_parts.append(f"#f{i} = :f{i}")
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": "PK = :pk AND begins_with(SK, :skp)",
        "ExpressionAttributeValues": values,
    }
    if filter_parts:
        kwargs["FilterExpression"] = " AND ".join(filter_parts)
    if names:
        kwargs["ExpressionAttributeNames"] = names
    return _read_page(_get_table().query, kwargs, limit, exclusive_start_key, max_calls=MAX_SCAN_CALLS_PER_PAGE)


def ontology_registry_pk(namespace: str) -> str:
    """Partition key of ``namespace``'s ontology registry (``NAMESPACE#{namespace}``)."""
    return _namespace_pk(namespace)


def update_ontology_registry(namespace: str, ontology_id: str, **fields) -> dict | None:
    """Patch a subset of attributes on an ontology registry row."""
    if not fields:
        return get_ontology_registry(namespace, ontology_id)
    fields["updated_at"] = datetime.now(UTC).isoformat()

    # Alias every attribute name: registry rows use DynamoDB reserved words
    # (status, name, format, uri, version, license, source, ...).
    expr_parts: list[str] = []
    values: dict[str, Any] = {}
    names: dict[str, str] = {}
    for k, v in fields.items():
        placeholder = k.replace("#", "_")
        names[f"#{placeholder}"] = k
        expr_parts.append(f"#{placeholder} = :{placeholder}")
        values[f":{placeholder}"] = v

    kwargs: dict[str, Any] = {
        "Key": {"PK": _namespace_pk(namespace), "SK": _ontology_sk(ontology_id)},
        "UpdateExpression": "SET " + ", ".join(expr_parts),
        "ExpressionAttributeValues": values,
        "ReturnValues": "ALL_NEW",
    }
    if names:
        kwargs["ExpressionAttributeNames"] = names

    resp = _get_table().update_item(**kwargs)
    return resp.get("Attributes")


def set_ontology_delete_error(
    namespace: str,
    ontology_id: str,
    error: str,
    *,
    delete_lock_id: str | None = None,
    only_unstamped_delete: bool = False,
) -> bool:
    """Set ``delete_error`` on an existing registry row; return False when the row failed the condition.

    Unlike :func:`update_ontology_registry` this never creates a row, so a delete
    that lost a race to a finished teardown cannot leave an error-only stub behind.
    With ``delete_lock_id`` the row must still carry it, so a worker whose delete was
    re-issued (and the row re-flipped) cannot stamp the new attempt. With
    ``only_unstamped_delete`` (the dead-worker sweep) the row must also still be
    ``deleting`` with no ``delete_error``, and a None ``delete_lock_id`` means it has
    none, so a worker that finished, failed or was re-issued meanwhile wins.
    """
    names = {"#de": "delete_error", "#ua": "updated_at"}
    values: dict[str, Any] = {":de": error, ":ua": datetime.now(UTC).isoformat()}
    condition = "attribute_exists(PK)"
    if delete_lock_id is not None:
        names["#lk"] = "delete_lock_id"
        values[":lk"] = delete_lock_id
        condition += " AND #lk = :lk"
    elif only_unstamped_delete:
        names["#lk"] = "delete_lock_id"
        condition += " AND attribute_not_exists(#lk)"
    if only_unstamped_delete:
        names["#st"] = "status"
        values.update({":deleting": "deleting", ":empty": ""})
        condition += " AND #st = :deleting AND (attribute_not_exists(#de) OR #de = :empty)"
    try:
        _get_table().update_item(
            Key={"PK": _namespace_pk(namespace), "SK": _ontology_sk(ontology_id)},
            UpdateExpression="SET #de = :de, #ua = :ua",
            ConditionExpression=condition,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True


def extend_ontology_registry(
    namespace: str,
    ontology_id: str,
    *,
    add_class_count: int = 0,
    add_property_count: int = 0,
    add_axiom_count: int = 0,
    add_embedding_count: int = 0,
    source_proposal: str | None = None,
    **set_fields,
) -> dict | None:
    """Atomic append / accumulate on an existing ontology registry row.

    Used by the ingest "append mode" (``ingest_ontology(allow_append=True)``)
    so repeated loads merge into a single target ontology:

      - ``add_*_count`` values are atomically added (DynamoDB ``ADD``)
        to the corresponding count attributes. Counts become cumulative
        across accepted proposals; they do NOT reflect the deduplicated
        triple cardinality of the merged graph.
      - ``source_proposal``, if given, is appended to the
        ``source_proposals`` list via DynamoDB ``list_append``. Calling
        with the same proposal_id twice will simply append it twice —
        the list is not a set.
      - ``set_fields`` are overwritten via ``SET`` (e.g. ``last_fetched``).
      - ``updated_at`` is refreshed automatically.
    """
    now_iso = datetime.now(UTC).isoformat()

    set_parts: list[str] = []
    add_parts: list[str] = []
    values: dict[str, Any] = {":ts": now_iso}
    names: dict[str, str] = {}
    reserved = {"status", "namespace", "name"}

    set_parts.append("updated_at = :ts")

    for k, v in set_fields.items():
        placeholder = k.replace("#", "_")
        if k in reserved:
            names[f"#{placeholder}"] = k
            set_parts.append(f"#{placeholder} = :{placeholder}")
        else:
            set_parts.append(f"{k} = :{placeholder}")
        values[f":{placeholder}"] = v

    if source_proposal is not None:
        values[":sp_new"] = [source_proposal]
        values[":sp_empty"] = []
        set_parts.append("source_proposals = list_append(if_not_exists(source_proposals, :sp_empty), :sp_new)")

    count_fields = [
        ("class_count", add_class_count),
        ("property_count", add_property_count),
        ("axiom_count", add_axiom_count),
        ("embedding_count", add_embedding_count),
    ]
    for attr, delta in count_fields:
        if delta:
            values[f":add_{attr}"] = delta
            add_parts.append(f"{attr} :add_{attr}")

    expr = "SET " + ", ".join(set_parts)
    if add_parts:
        expr += " ADD " + ", ".join(add_parts)

    kwargs: dict[str, Any] = {
        "Key": {"PK": _namespace_pk(namespace), "SK": _ontology_sk(ontology_id)},
        "UpdateExpression": expr,
        "ExpressionAttributeValues": values,
        "ReturnValues": "ALL_NEW",
    }
    if names:
        kwargs["ExpressionAttributeNames"] = names

    resp = _get_table().update_item(**kwargs)
    return resp.get("Attributes")


def delete_ontology_registry(namespace: str, ontology_id: str) -> bool:
    """Drop the ontology registry row. Returns True if it existed."""
    existing = get_ontology_registry(namespace, ontology_id)
    if not existing:
        return False
    _get_table().delete_item(Key={"PK": _namespace_pk(namespace), "SK": _ontology_sk(ontology_id)})
    return True


def _best_effort_delete_s3_prefix(prefix: str, context: str) -> None:
    """Delete every S3 object under ``prefix``; best-effort, never fatal.

    Paginates ``list_objects_v2`` and batch-deletes (``delete_objects`` caps at
    1000 keys/request). Only AWS-side failures (throttling, transient S3/network)
    are swallowed and logged — an orphaned S3 object is harmless and must not
    block the caller's DynamoDB delete. Logic bugs (AttributeError, KeyError)
    propagate so they surface. ``context`` labels the caller in the warning log.
    """
    try:
        s3 = _get_s3()
        paginator = s3.get_paginator("list_objects_v2")
        to_delete: list[dict[str, str]] = []
        for page in paginator.paginate(Bucket=_S3_BUCKET, Prefix=prefix):
            to_delete.extend({"Key": obj["Key"]} for obj in page.get("Contents", []))
        for i in range(0, len(to_delete), 1000):
            s3.delete_objects(Bucket=_S3_BUCKET, Delete={"Objects": to_delete[i : i + 1000]})
    except (ClientError, BotoCoreError) as e:
        _log.warning("S3 teardown for %s failed: %s", context, e)


def delete_proposal(namespace: str, proposal_id: str, *, keep: Collection[str] = ()) -> bool:
    """Delete a proposal's DynamoDB rows and its S3 artifacts.

    Returns True if the META row existed.
    Removes every item of the proposal's partition (``{ns}#PROPOSAL#{id}``): the
    META item and the Ontology designer rows beside it (``STUDIOCHAT``,
    ``STUDIOCS#...``), META last. Best-effort, it also removes every S3 object
    under ``proposals/{ns}/{id}/`` (ontology + r2rml turtle for both
    ``original`` and ``latest`` versions, matches / constraints JSON, and the
    designer draft and chat). S3 cleanup failures are logged but do not fail the
    delete — an orphaned S3 object is harmless, whereas a lingering DynamoDB
    row would keep the proposal visible in the catalog.

    ``keep`` names sort keys of the partition to leave in place. Ontology
    deletion keeps a designer ``STUDIOGRAPH`` row whose draft graphs could
    not all be dropped, so the namespace purge still finds them.
    """
    table = _get_table()
    pk = _proposal_pk(namespace, proposal_id)
    existing = table.get_item(Key={"PK": pk, "SK": "META"}).get("Item")

    _best_effort_delete_s3_prefix(
        f"{_S3_PROPOSALS_PREFIX}/{namespace}/{proposal_id}/", f"proposal {proposal_id} in {namespace}"
    )

    query: dict[str, Any] = {
        "KeyConditionExpression": "PK = :pk",
        "ExpressionAttributeValues": {":pk": pk},
        "ProjectionExpression": "PK, SK",
    }
    others: list[dict[str, str]] = []
    while True:
        page = table.query(**query)
        others.extend(
            {"PK": i["PK"], "SK": i["SK"]} for i in page.get("Items", []) if i["SK"] != "META" and i["SK"] not in keep
        )
        if "LastEvaluatedKey" not in page:
            break
        query["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    with table.batch_writer() as batch:
        for key in others:
            batch.delete_item(Key=key)

    if not existing:
        return False
    table.delete_item(Key={"PK": pk, "SK": "META"})
    return True


def delete_all_namespace_items(namespace: str) -> int:
    """Delete ALL DynamoDB items belonging to a namespace.

    Covers ontology registry rows, induction jobs, ingest jobs, and proposals,
    then the Ontology designer's marker that the namespace's deletion began.
    Returns the total number of items deleted.
    """
    table = _get_table()
    deleted = 0

    def delete_page(items: list[dict[str, Any]]) -> None:
        nonlocal deleted
        with table.batch_writer() as batch:
            for item in items:
                batch.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
                deleted += 1

    # NAMESPACE#{ns}: the ontology registry and the namespace's other rows. Its exact key, since the
    # prefix has no terminator and would match NAMESPACE#{ns}2 as well.
    query: dict[str, Any] = {
        "KeyConditionExpression": "PK = :pk",
        "ExpressionAttributeValues": {":pk": _namespace_pk(namespace)},
        "ProjectionExpression": "PK, SK",
    }
    while True:
        page = table.query(**query)
        delete_page(page.get("Items", []))
        if "LastEvaluatedKey" not in page:
            break
        query["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    prefixes = [
        f"{namespace}#JOB#",  # induction jobs + proposal artifacts
        proposal_pk_prefix(namespace),  # standalone proposals
        f"{namespace}#INGESTJOB#",  # async ingest jobs
        f"{namespace}#ASYNCJOB#",  # async validate / infer-constraints jobs
    ]

    for prefix in prefixes:
        last_key = None
        while True:
            scan_kwargs: dict[str, Any] = {
                "FilterExpression": "begins_with(PK, :pfx)",
                "ExpressionAttributeValues": {":pfx": prefix},
                "ProjectionExpression": "PK, SK",
            }
            if last_key:
                scan_kwargs["ExclusiveStartKey"] = last_key
            resp = table.scan(**scan_kwargs)
            delete_page(resp.get("Items", []))
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break

    # The designer's marker goes after the proposal rows: without it a first query of a proposal not yet
    # deleted could load a draft graph and track it in a row this purge then deletes, leaving the graph
    # named nowhere. A load that the marker refuses holds it in its transaction while that runs.
    marker = _retry_conflicts(table.delete_item, Key=_studio_graphs_closed_key(namespace), ReturnValues="ALL_OLD")
    if marker.get("Attributes"):
        deleted += 1

    # Best-effort S3 teardown of everything this namespace wrote outside DynamoDB:
    # offloaded job manifests (put_job_datasources_s3), every proposal's turtle,
    # matches and constraints artifacts and its Ontology designer drafts
    # (proposals/{ns}/{id}/studio/), and custom ontology uploads. Deleting the rows above leaves
    # nothing that can reach these objects, so they would otherwise stay forever.
    for s3_prefix, what in (
        ("jobs", "job manifests"),
        (_S3_PROPOSALS_PREFIX, "proposal artifacts"),
        (_S3_UPLOADS_PREFIX, "ontology uploads"),
    ):
        _best_effort_delete_s3_prefix(f"{s3_prefix}/{namespace}/", f"namespace {namespace} {what}")

    return deleted
