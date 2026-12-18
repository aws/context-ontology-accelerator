# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""DynamoDB rows for ontology versions, the ACTIVE pointer, deployments and the deploy lock.

Every row lives under ``PK=NAMESPACE#{ns}``, so namespace deletion's partition
purge (:func:`dynamo_store.delete_all_namespace_items`) removes them with the
ontology registry rows::

    SK=VERSION#{n:06d}        one published version (PUBLISHING -> PUBLISHED | PUBLISH_FAILED)
    SK=ACTIVE                 the version Neptune currently serves
    SK=DEPLOY#{deploymentId}  one deploy or rollback attempt (DEPLOYING -> DEPLOYED | DEPLOY_FAILED)
    SK=DEPLOYLOCK             at most one running deployment per namespace

Liveness: a PUBLISHING / DEPLOYING row's ``updated_at`` is its heartbeat, and the
lock's heartbeat is ``heartbeat_ts``. A row or lock whose heartbeat is older than
the stale threshold belongs to a dead worker and is swept / taken over.

Consistency: every read here is strongly consistent because each one feeds a write
decision. Status transitions are conditional writes, so a worker that lost a race
(stale sweep, lock takeover) gets :class:`VersionStateError` /
:class:`DeployLockLostError` instead of silently overwriting the winner's state.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from coa_ontology import dynamo_store

PUBLISHING = "PUBLISHING"
PUBLISHED = "PUBLISHED"
PUBLISH_FAILED = "PUBLISH_FAILED"
DEPLOYING = "DEPLOYING"
DEPLOYED = "DEPLOYED"
DEPLOY_FAILED = "DEPLOY_FAILED"

# A PUBLISHING row with no update for this long belongs to a dead worker (ECS task
# recycled mid-publish): a live publish refreshes it (touch_version) several times
# within the threshold.
PUBLISH_STALE_SECONDS = int(os.getenv("ONTOLOGY_PUBLISH_STALE_SECONDS", "900"))
# A DEPLOYING row or a deploy lock with no heartbeat for this long belongs to a dead
# worker and is swept / taken over. Deployments checkpoint between stages, which
# can be long (graph load, embeddings), so the threshold is more generous.
STALE_SECONDS = int(os.getenv("ONTOLOGY_VERSION_STALE_SECONDS", "1800"))

_VERSION_PREFIX = "VERSION#"
_DEPLOY_PREFIX = "DEPLOY#"
# The DEPLOY rows serving_deployment reads per page. A deployment that fails before its swap is
# rare, so the first page nearly always holds the answer.
_SERVING_PAGE = 10
_ACTIVE_SK = "ACTIVE"
_LOCK_SK = "DEPLOYLOCK"
# Holder ids of the deploy lock a single-ontology delete takes (``DELETE /ontologies?ontology_id=``).
DELETE_LOCK_PREFIX = "delete-"


class PublishInProgressError(Exception):
    """Another publish holds the next version number in this namespace."""


class DeployLockHeldError(Exception):
    """Another deployment, or an ontology delete, holds this namespace's deploy lock."""

    def __init__(self, deployment_id: str) -> None:
        """Record which deployment (or delete) holds the lock."""
        if not deployment_id:  # the holder released the lock before it could be read
            super().__init__("another deployment or delete is in progress in this namespace")
        elif deployment_id.startswith(DELETE_LOCK_PREFIX):
            super().__init__("an ontology delete is in progress in this namespace")
        else:
            super().__init__(f"deployment {deployment_id} is in progress")
        self.deployment_id = deployment_id


class BootstrapSupersededError(Exception):
    """A version is already published, so a first-version (bootstrap) reservation no longer applies."""

    def __init__(self, head_version: int) -> None:
        """Record the published version that superseded the bootstrap."""
        super().__init__(f"version {head_version} is already published")
        self.head_version = head_version


class ActiveExistsError(Exception):
    """The ACTIVE row already exists, so the bootstrap commit must not overwrite it."""


class VersionStateError(Exception):
    """A version or deployment row is no longer in the status this transition requires."""


class OntologyDeleteInProgress(Exception):
    """An ontology delete holds this namespace's deploy lock, so an upload's registry row may not be written."""


class OntologyDeleteUnfinished(Exception):
    """A delete of this ontology began and has not finished (:func:`acquire_delete_lock`)."""


class DeployLockLostError(Exception):
    """The deployment no longer holds the namespace deploy lock (or its DEPLOY row is no longer running)."""

    def __init__(self, deployment_id: str) -> None:
        """Record which deployment was fenced out."""
        super().__init__(f"deployment {deployment_id} no longer holds the deploy lock")
        self.deployment_id = deployment_id


def _now() -> datetime:
    return datetime.now(UTC)


def _pk(namespace: str) -> str:
    return dynamo_store._namespace_pk(namespace)


def _version_sk(version: int) -> str:
    return f"{_VERSION_PREFIX}{version:06d}"


def _deploy_sk(deployment_id: str) -> str:
    return f"{_DEPLOY_PREFIX}{deployment_id}"


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _public(item: dict[str, Any]) -> dict[str, Any]:
    return {k: _plain(v) for k, v in item.items() if k not in ("PK", "SK")}


def _conditional_failed(e: ClientError) -> bool:
    return e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _get(namespace: str, sk: str) -> dict[str, Any] | None:
    item: dict[str, Any] | None = (
        dynamo_store._get_table().get_item(Key={"PK": _pk(namespace), "SK": sk}, ConsistentRead=True).get("Item")
    )
    return item


def _query(
    namespace: str, prefix: str, *, newest_first: bool = False, limit: int | None = None
) -> list[dict[str, Any]]:
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("PK").eq(_pk(namespace)) & Key("SK").begins_with(prefix),
        "ScanIndexForward": not newest_first,
        "ConsistentRead": True,
    }
    if limit:
        kwargs["Limit"] = limit
    table = dynamo_store._get_table()
    items: list[dict[str, Any]] = []
    while True:
        resp = table.query(**kwargs)
        items.extend(resp.get("Items", []))
        if limit or "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _update_args(
    namespace: str,
    sk: str,
    fields: dict[str, Any],
    *,
    expected_status: str | None = None,
    expected_updated_at: str | None = None,
    remove: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Build ``update_item`` arguments that ``SET`` ``fields`` plus ``updated_at`` and ``REMOVE`` ``remove``.

    Every attribute name is aliased (``status``, ``error`` ... are reserved words).
    ``expected_status`` / ``expected_updated_at`` become a ``ConditionExpression``,
    so the write is rejected (``ConditionalCheckFailedException``) when the row is
    missing or no longer matches what the caller read.
    """
    fields = {**fields, "updated_at": _now().isoformat()}
    aliases: dict[str, str] = {}

    def alias(attr: str) -> str:
        return aliases.setdefault(attr, f"#n{len(aliases)}")

    values: dict[str, Any] = {}
    assignments = []
    for i, (attr, value) in enumerate(fields.items()):
        values[f":v{i}"] = value
        assignments.append(f"{alias(attr)} = :v{i}")
    conditions = []
    if expected_status is not None:
        values[":expected_status"] = expected_status
        conditions.append(f"{alias('status')} = :expected_status")
    if expected_updated_at is not None:
        values[":expected_updated_at"] = expected_updated_at
        conditions.append(f"{alias('updated_at')} = :expected_updated_at")
    expression = "SET " + ", ".join(assignments)
    if remove:
        expression += " REMOVE " + ", ".join(alias(attr) for attr in remove)
    args: dict[str, Any] = {
        "Key": {"PK": _pk(namespace), "SK": sk},
        "UpdateExpression": expression,
        "ExpressionAttributeNames": {placeholder: attr for attr, placeholder in aliases.items()},
        "ExpressionAttributeValues": values,
    }
    if conditions:
        args["ConditionExpression"] = " AND ".join(conditions)
    return args


def _set(
    namespace: str,
    sk: str,
    *,
    expected_status: str | None = None,
    expected_updated_at: str | None = None,
    **fields: Any,
) -> None:
    """``SET`` ``fields`` plus ``updated_at`` on one row, optionally only while it still matches the caller's read."""
    dynamo_store._get_table().update_item(
        **_update_args(namespace, sk, fields, expected_status=expected_status, expected_updated_at=expected_updated_at)
    )


def _transition(namespace: str, sk: str, expected_status: str, what: str, **fields: Any) -> None:
    """:func:`_set` that requires ``expected_status``; raises :class:`VersionStateError` if the row moved on."""
    try:
        _set(namespace, sk, expected_status=expected_status, **fields)
    except ClientError as e:
        if _conditional_failed(e):
            raise VersionStateError(f"{what} is no longer {expected_status}") from e
        raise


class _TransactionRejected(Exception):
    """A transaction was cancelled by failed conditions; ``failed[i]`` flags operation ``i``."""

    def __init__(self, failed: list[bool]) -> None:
        super().__init__("transaction condition failed")
        self.failed = failed


def _transact(operations: list[tuple[str, dict[str, Any]]]) -> None:
    """Run ``operations`` (``(kind, args)`` pairs) as one all-or-nothing transaction.

    Raises :class:`_TransactionRejected` when a condition failed. A transaction cancelled only for a conflict or
    throttling wrote nothing and is sent again a few times (``dynamo_store._retry_conflicts``): an upload's transaction
    checks the lock item (:func:`_upload_checks`). Other cancellations propagate as ``ClientError``.
    """
    table = dynamo_store._get_table()
    items = [{kind: {"TableName": table.name, **args}} for kind, args in operations]
    try:
        dynamo_store._retry_conflicts(table.meta.client.transact_write_items, TransactItems=items)
    except ClientError as e:
        reasons = e.response.get("CancellationReasons") or []
        failed = [r.get("Code") == "ConditionalCheckFailed" for r in reasons]
        if e.response.get("Error", {}).get("Code") == "TransactionCanceledException" and any(failed):
            raise _TransactionRejected(failed) from e
        raise


def _fenced(deployment_id: str, operations: list[tuple[str, dict[str, Any]]]) -> None:
    """:func:`_transact` where a failed condition means ``deployment_id`` was fenced out of the lock."""
    try:
        _transact(operations)
    except _TransactionRejected as e:
        raise DeployLockLostError(deployment_id) from e


def _lock_holder_args(namespace: str, deployment_id: str) -> dict[str, Any]:
    """Key plus the condition "``deployment_id`` holds the DEPLOYLOCK" (for delete / fence / condition check)."""
    return {
        "Key": {"PK": _pk(namespace), "SK": _LOCK_SK},
        "ConditionExpression": "deployment_id = :id",
        "ExpressionAttributeValues": {":id": deployment_id},
    }


def _reject_status(fields: dict[str, Any]) -> None:
    if "status" in fields:
        raise ValueError("status changes go through finish_deployment")


# ── Versions ──────────────────────────────────────────────────────────────


def _sweep_version(namespace: str, item: dict[str, Any]) -> dict[str, Any]:
    # The write only lands while the row is still the PUBLISHING row we read; a
    # worker that finished meanwhile wins and the (swallowed) rejection leaves the row alone.
    return dynamo_store.sweep_stale_record(
        item,
        is_in_progress=lambda status: status == PUBLISHING,
        max_age_seconds=PUBLISH_STALE_SECONDS,
        terminal_status=PUBLISH_FAILED,
        error_field="error",
        error_message="Publish worker did not complete (task restarted or timed out)",
        write=lambda fields: _set(
            namespace,
            item["SK"],
            expected_status=PUBLISHING,
            expected_updated_at=item.get("updated_at"),
            **fields,
        ),
        label=f"ontology {item.get('SK')} in {namespace}",
    )


def list_versions(namespace: str) -> list[dict[str, Any]]:
    """Return every version in the namespace, newest first, with dead publishes swept to failed."""
    return [_public(_sweep_version(namespace, item)) for item in _query(namespace, _VERSION_PREFIX, newest_first=True)]


def list_versions_page(
    namespace: str, *, limit: int, after: dict[str, str] | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Return one page of versions, newest first, and the key the next page resumes after (None at the end)."""
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("PK").eq(_pk(namespace)) & Key("SK").begins_with(_VERSION_PREFIX),
        "ScanIndexForward": False,
        "ConsistentRead": True,
        "Limit": limit,
    }
    if after:
        kwargs["ExclusiveStartKey"] = after
    resp = dynamo_store._get_table().query(**kwargs)
    items = [_public(_sweep_version(namespace, item)) for item in resp.get("Items", [])]
    return items, resp.get("LastEvaluatedKey")


def versions_partition_key(namespace: str) -> str:
    """The DynamoDB partition the namespace's version rows live in (for ``nextToken`` checks)."""
    return _pk(namespace)


def get_version(namespace: str, version: int) -> dict[str, Any] | None:
    """Return one version row, or None."""
    item = _get(namespace, _version_sk(version))
    return _public(_sweep_version(namespace, item)) if item else None


def _reset_floor(namespace: str) -> int:
    active = get_active(namespace) or {}
    return int(active.get("reset_after_version") or 0)


def published_head(versions: list[dict[str, Any]], floor: int) -> dict[str, Any] | None:
    """Newest PUBLISHED entry of ``versions`` (newest first) above the reset ``floor``."""
    return next((v for v in versions if v["status"] == PUBLISHED and v["version"] > floor), None)


def head_version(namespace: str) -> dict[str, Any] | None:
    """Return the newest PUBLISHED version the next publish builds on (None after a reset)."""
    return published_head(list_versions(namespace), _reset_floor(namespace))


def reserve_next_version(
    namespace: str,
    *,
    ontology_id: str,
    source: str,
    source_proposal_id: str | None,
    created_by: str,
    require_first: bool = False,
    title: str | None = None,
) -> tuple[int, int | None]:
    """Claim the next version number and return ``(version, parent_version)``.

    Raises :class:`PublishInProgressError` while the newest row is still
    PUBLISHING (its parent would be stale) or when another worker claims the same
    number first. Callers retry; publishes therefore run one at a time.

    With ``require_first`` the reservation is only for a first version (bootstrap):
    if the snapshot already has a head, :class:`BootstrapSupersededError` is raised
    and no row is written.

    ``title`` is recorded on the row for the ontology's registry row, which the first
    deployment creates (see ``deploy._load_target``).
    """
    versions = list_versions(namespace)  # one snapshot: the number and the parent must agree
    if versions and versions[0]["status"] == PUBLISHING:
        raise PublishInProgressError(f"version {versions[0]['version']} is still publishing")
    version = versions[0]["version"] + 1 if versions else 1
    head = published_head(versions, _reset_floor(namespace))
    parent = head["version"] if head else None
    if require_first and head:
        raise BootstrapSupersededError(head["version"])
    now = _now().isoformat()
    try:
        dynamo_store._get_table().put_item(
            Item={
                "PK": _pk(namespace),
                "SK": _version_sk(version),
                "version": version,
                "status": PUBLISHING,
                "parent_version": parent,
                "ontology_id": ontology_id,
                "source": source,
                "source_proposal_id": source_proposal_id,
                "created_by": created_by,
                "created_at": now,
                "updated_at": now,
                **({"title": title} if title else {}),
            },
            ConditionExpression="attribute_not_exists(PK)",
        )
    except ClientError as e:
        if _conditional_failed(e):
            raise PublishInProgressError(f"version {version} was reserved concurrently") from e
        raise
    return version, parent


def _published_fields(
    files: dict[str, Any], diff_summary: dict[str, Any], source_proposals: list[str]
) -> dict[str, Any]:
    return {
        "status": PUBLISHED,
        "files": files,
        "diff_summary": diff_summary,
        "source_proposals": source_proposals,
        "error": "",
    }


def mark_published(
    namespace: str,
    version: int,
    *,
    files: dict[str, Any],
    diff_summary: dict[str, Any],
    source_proposals: list[str],
) -> None:
    """Flip a PUBLISHING version to PUBLISHED with its manifest summary.

    Raises :class:`VersionStateError` when the row is no longer PUBLISHING (for example
    the stale sweep already failed it), so a slow worker cannot resurrect it.
    """
    _transition(
        namespace,
        _version_sk(version),
        PUBLISHING,
        f"version {version}",
        **_published_fields(files, diff_summary, source_proposals),
    )


def touch_version(namespace: str, version: int) -> None:
    """Refresh ``updated_at`` (the publish heartbeat) of a PUBLISHING version.

    A concurrent stale sweep conditions on the ``updated_at`` it read, so it loses to
    this write. Raises :class:`VersionStateError` when the row is no longer PUBLISHING.
    """
    _transition(namespace, _version_sk(version), PUBLISHING, f"version {version}")


def commit_bootstrap_version(
    namespace: str,
    version: int,
    *,
    files: dict[str, Any],
    diff_summary: dict[str, Any],
    source_proposals: list[str],
    deployed_by: str = "system",
) -> None:
    """Publish the first version and make it ACTIVE in one transaction (no deployment ran).

    The adopted ontology is already what Neptune serves, so ACTIVE must point at it
    at the moment it becomes PUBLISHED. Raises :class:`VersionStateError` when the row
    is no longer PUBLISHING and :class:`ActiveExistsError` when an ACTIVE row exists
    (a deployment or a delete ran meanwhile); the first condition is reported first.
    Nothing is written on failure.
    """
    now = _now().isoformat()
    try:
        _transact(
            [
                (
                    "Update",
                    _update_args(
                        namespace,
                        _version_sk(version),
                        _published_fields(files, diff_summary, source_proposals),
                        expected_status=PUBLISHING,
                    ),
                ),
                (
                    "Put",
                    {
                        "Item": {
                            "PK": _pk(namespace),
                            "SK": _ACTIVE_SK,
                            "version": version,
                            "deployment_id": "bootstrap",
                            "deployed_by": deployed_by,
                            "deployed_at": now,
                            "updated_at": now,
                        },
                        "ConditionExpression": "attribute_not_exists(PK)",
                    },
                ),
            ]
        )
    except _TransactionRejected as e:
        if e.failed and e.failed[0]:
            raise VersionStateError(f"version {version} is no longer {PUBLISHING}") from e
        raise ActiveExistsError(f"namespace {namespace} already has an ACTIVE row") from e


def mark_publish_failed(namespace: str, version: int, error: str) -> None:
    """Record a failed publish; the number stays as a gap.

    Raises :class:`VersionStateError` when the row is no longer PUBLISHING.
    """
    _transition(
        namespace, _version_sk(version), PUBLISHING, f"version {version}", status=PUBLISH_FAILED, error=error[:1000]
    )


# ── ACTIVE pointer ────────────────────────────────────────────────────────


def get_active(namespace: str) -> dict[str, Any] | None:
    """Return the ACTIVE row, or None when nothing was ever deployed or bootstrapped."""
    item = _get(namespace, _ACTIVE_SK)
    return _public(item) if item else None


def set_active(
    namespace: str,
    *,
    version: int,
    deployment_id: str,
    deployed_by: str,
    fence_deployment_id: str | None = None,
) -> None:
    """Point ACTIVE at ``version``.

    The reset floor (``reset_after_version``) is kept: the versions at or below it
    belong to a deleted ontology and stay undeployable. ``reset_by_ontology_id`` is
    removed, since serving a version ends any pending delete reset.

    With ``fence_deployment_id`` the write happens in a transaction that also requires
    that deployment to still hold the deploy lock; otherwise
    :class:`DeployLockLostError` is raised and ACTIVE is untouched.
    """
    args = _update_args(
        namespace,
        _ACTIVE_SK,
        {
            "version": version,
            "deployment_id": deployment_id,
            "deployed_by": deployed_by,
            "deployed_at": _now().isoformat(),
        },
        remove=("reset_by_ontology_id",),
    )
    if fence_deployment_id is None:
        dynamo_store._get_table().update_item(**args)
        return
    _fenced(
        fence_deployment_id,
        [
            ("Update", args),
            ("ConditionCheck", _lock_holder_args(namespace, fence_deployment_id)),
        ],
    )


def reset_active(namespace: str, *, ontology_id: str | None = None, fence_deployment_id: str | None = None) -> None:
    """Record that the domain ``ontology_id`` was deleted: nothing is served and the next publish has no parent.

    Every version so far falls at or below the new floor (``reset_after_version``)
    and can no longer be deployed. ``reset_by_ontology_id`` names the deleted
    ontology until a version is deployed again, so a retried delete can finish the
    reset without moving the floor.

    Fenced like :func:`set_active`: with ``fence_deployment_id`` the write requires that
    holder to still hold the deploy lock, otherwise :class:`DeployLockLostError` is
    raised and ACTIVE is untouched.
    """
    versions = list_versions(namespace)
    now = _now().isoformat()
    item = {
        "PK": _pk(namespace),
        "SK": _ACTIVE_SK,
        "version": None,
        "deployment_id": None,
        "deployed_by": None,
        "reset_at": now,
        "reset_after_version": versions[0]["version"] if versions else 0,
        "reset_by_ontology_id": ontology_id,
        "updated_at": now,
    }
    if fence_deployment_id is None:
        dynamo_store._get_table().put_item(Item=item)
        return
    _fenced(
        fence_deployment_id,
        [
            ("Put", {"Item": item}),
            ("ConditionCheck", _lock_holder_args(namespace, fence_deployment_id)),
        ],
    )


# ── Deployments ───────────────────────────────────────────────────────────


def new_deployment_id() -> str:
    """Return a time-sortable deployment id (``YYYYmmddTHHMMSSZ-xxxxxxxx``)."""
    return f"{_now():%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"


def create_deployment(
    namespace: str,
    deployment_id: str,
    *,
    version: int,
    requested_by: str,
    acknowledged_breaking_metrics: list[str],
) -> None:
    """Write a new DEPLOYING row."""
    now = _now().isoformat()
    dynamo_store._get_table().put_item(
        Item={
            "PK": _pk(namespace),
            "SK": _deploy_sk(deployment_id),
            "deployment_id": deployment_id,
            "version": version,
            "status": DEPLOYING,
            "partial": False,
            "progress": {},
            "requested_by": requested_by,
            "acknowledged_breaking_metrics": acknowledged_breaking_metrics,
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
    )


def finish_deployment(
    namespace: str,
    deployment_id: str,
    *,
    status: str,
    partial: bool,
    progress: dict[str, Any],
    error: str,
) -> None:
    """Move a DEPLOYING row to DEPLOYED or DEPLOY_FAILED, once.

    DEPLOYED is fenced on lock ownership: the DEPLOY row update and the release of the
    DEPLOYLOCK happen in one transaction, so a worker that lost the lock to a takeover
    can neither report success nor free the new holder's lock
    (:class:`DeployLockLostError`). DEPLOY_FAILED is not fenced (a stalled worker may
    still record its own failure) and leaves the lock to its worker; it raises
    :class:`VersionStateError` when the row is no longer DEPLOYING (already finished, or
    failed by the stale sweep).
    """
    if status not in (DEPLOYED, DEPLOY_FAILED):
        raise ValueError(f"finish_deployment status must be {DEPLOYED} or {DEPLOY_FAILED}, got {status!r}")
    fields = {"status": status, "partial": partial, "progress": progress, "error": error[:1000]}
    if status == DEPLOY_FAILED:
        _transition(namespace, _deploy_sk(deployment_id), DEPLOYING, f"deployment {deployment_id}", **fields)
        return
    _fenced(
        deployment_id,
        [
            ("Update", _update_args(namespace, _deploy_sk(deployment_id), fields, expected_status=DEPLOYING)),
            ("Delete", _lock_holder_args(namespace, deployment_id)),
        ],
    )


def checkpoint_deployment(namespace: str, deployment_id: str, **fields: Any) -> None:
    """Record progress and refresh the lock heartbeat in one transaction, fenced on lock ownership.

    Both writes happen or neither does: the DEPLOY row must still be DEPLOYING and
    ``deployment_id`` must still hold the lock, otherwise :class:`DeployLockLostError`
    is raised and the worker must stop touching Neptune, AOSS and ACTIVE.
    """
    _reject_status(fields)
    _fenced(
        deployment_id,
        [
            ("Update", _update_args(namespace, _deploy_sk(deployment_id), fields, expected_status=DEPLOYING)),
            ("Update", _heartbeat_args(namespace, deployment_id)),
        ],
    )


def _sweep_deployment(namespace: str, item: dict[str, Any]) -> dict[str, Any]:
    was_running = item.get("status") == DEPLOYING
    # The swap step, which sends the MOVE, starts once staging is checkpointed done, so
    # from then on the served graph may already be the new one. Partial asks for the
    # redeploy that converges; reporting a clean failure could hide a half-swapped graph.
    staged = (item.get("progress") or {}).get("stage") == "done"
    swept = dynamo_store.sweep_stale_record(
        item,
        is_in_progress=lambda status: status == DEPLOYING,
        max_age_seconds=STALE_SECONDS,
        terminal_status=DEPLOY_FAILED,
        error_field="error",
        error_message="Deploy worker did not complete (task restarted or timed out)",
        write=lambda fields: _set(
            namespace,
            item["SK"],
            expected_status=DEPLOYING,
            expected_updated_at=item.get("updated_at"),
            **fields,
        ),
        label=f"ontology {item.get('SK')} in {namespace}",
        extra_fields={"partial": True} if staged else None,
    )
    # Only the read that moved the row DEPLOYING -> DEPLOY_FAILED frees the lock; a row
    # the worker itself failed is released by that worker.
    if was_running and swept.get("status") == DEPLOY_FAILED:
        release_deploy_lock(namespace, str(swept.get("deployment_id", "")))
    return swept


def get_deployment(namespace: str, deployment_id: str) -> dict[str, Any] | None:
    """Return one DEPLOY row, or None."""
    item = _get(namespace, _deploy_sk(deployment_id))
    return _public(_sweep_deployment(namespace, item)) if item else None


def latest_deployment(namespace: str) -> dict[str, Any] | None:
    """Return the most recent DEPLOY row, or None."""
    items = _query(namespace, _DEPLOY_PREFIX, newest_first=True, limit=1)
    return _public(_sweep_deployment(namespace, items[0])) if items else None


def serving_deployment(namespace: str) -> dict[str, Any] | None:
    """Return the most recent DEPLOY row that may have changed what is served, or None.

    A deployment that failed with ``partial`` false failed before any MOVE of it could land,
    so it left serving as the deployments before it did. Such rows are skipped: a ``partial``
    row before them still means serving is half-swapped, which a redeploy or rollback that
    failed early must not hide.

    DEPLOY rows are never deleted and the Versions tab polls this while a deployment runs, so
    the rows are read newest first a page at a time, and no further than the row returned.
    """
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("PK").eq(_pk(namespace)) & Key("SK").begins_with(_DEPLOY_PREFIX),
        "ScanIndexForward": False,
        "ConsistentRead": True,
        "Limit": _SERVING_PAGE,
    }
    table = dynamo_store._get_table()
    while True:
        resp = table.query(**kwargs)
        for item in resp.get("Items", []):
            row = _public(_sweep_deployment(namespace, item))
            if row.get("status") != DEPLOY_FAILED or row.get("partial"):
                return row
        if "LastEvaluatedKey" not in resp:
            return None
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def list_deployments(namespace: str, *, limit: int | None = None) -> list[dict[str, Any]]:
    """Return the namespace's DEPLOY rows newest first (at most ``limit``), with dead workers swept to failed."""
    items = _query(namespace, _DEPLOY_PREFIX, newest_first=True, limit=limit)
    return [_public(_sweep_deployment(namespace, item)) for item in items]


# ── Deploy lock ───────────────────────────────────────────────────────────


def _lock_put(namespace: str, deployment_id: str) -> dict[str, Any]:
    """The put that takes the deploy lock when it is free or its holder's heartbeat is stale."""
    now = _now()
    ts = int(now.timestamp())
    return {
        "Item": {
            "PK": _pk(namespace),
            "SK": _LOCK_SK,
            "deployment_id": deployment_id,
            "heartbeat_ts": ts,
            "updated_at": now.isoformat(),
        },
        "ConditionExpression": (
            "attribute_not_exists(PK) OR attribute_not_exists(heartbeat_ts) OR heartbeat_ts < :stale"
        ),
        "ExpressionAttributeValues": {":stale": ts - STALE_SECONDS},
    }


def _lock_held_by(namespace: str, deployment_id: str) -> None:
    """After the lock's condition failed: return if ``deployment_id`` holds it, else raise :class:`DeployLockHeldError`.

    botocore may have sent again a write that had landed.
    """
    holder = (_get(namespace, _LOCK_SK) or {}).get("deployment_id", "")
    if holder != deployment_id:
        raise DeployLockHeldError(str(holder))


def acquire_deploy_lock(namespace: str, deployment_id: str) -> None:
    """Take the namespace deploy lock, or raise :class:`DeployLockHeldError` naming its live holder."""
    # An upload's stub transaction (:func:`put_ingest_stub`) condition-checks this item; while it is in flight
    # DynamoDB rejects a plain write to the item with TransactionConflict, so the lock's writes are retried.
    try:
        dynamo_store._retry_conflicts(dynamo_store._get_table().put_item, **_lock_put(namespace, deployment_id))
    except ClientError as e:
        if not _conditional_failed(e):
            raise
        _lock_held_by(namespace, deployment_id)


def _cancellation_codes(error: ClientError, count: int) -> list[str]:
    """Each of a cancelled transaction's ``count`` operations' code ("None" for one that passed).

    Raises ``error`` for another error, and for an answer without one code per operation: it does not say what the
    transaction's checks found.
    """
    reasons = error.response.get("CancellationReasons") or []
    codes = [code for code in (reason.get("Code") for reason in reasons) if isinstance(code, str)]
    if (
        error.response.get("Error", {}).get("Code") != "TransactionCanceledException"
        or len(reasons) != count
        or len(codes) != count
    ):
        raise error
    return codes


def _send_decided(operations: list[tuple[str, dict[str, Any]]], decide: Callable[[list[str]], bool | None]) -> bool:
    """Send ``operations`` as one transaction: True once written, else what ``decide`` makes of its cancellation codes.

    ``decide`` may raise; None means the codes do not settle it. Then a transaction cancelled only for conflicts or
    throttling is sent again a few times, and then raised, as is any other.
    """
    table = dynamo_store._get_table()
    items = [{kind: {"TableName": table.name, **args}} for kind, args in operations]
    attempt = 1
    while True:
        try:
            table.meta.client.transact_write_items(TransactItems=items)
            return True
        except ClientError as e:
            codes = _cancellation_codes(e, len(items))
            outcome = decide(codes)
            if outcome is not None:
                return outcome
            held = set(codes) - {"None", "ConditionalCheckFailed"}
            if not held or not held <= dynamo_store.RETRIED_CANCELLATIONS or attempt >= dynamo_store.CONFLICT_ATTEMPTS:
                raise
        dynamo_store._sleep(dynamo_store._JITTER.uniform(0, dynamo_store.CONFLICT_BACKOFF_SECONDS * 2 ** (attempt - 1)))
        attempt += 1


# Beside a namespace's registry rows while a delete of that ontology has not finished: written in the transaction that
# takes the delete's lock (acquire_delete_lock). ``checking_by`` names the delete making the route's checks now, and
# ``passed_by`` the last delete that passed them, whose teardown may have begun; each delete writes, removes or clears
# only what names it, so one whose lock was taken over changes nothing the next one wrote. The mark goes once the
# teardown of ``passed_by`` is done and no delete is checking (finish_delete_mark). Its lock going stale says only
# that the delete stopped, not that the graph is gone. The prefix is as long as the registry rows' ``ONTOLOGY#``, so
# any id a registry row's sort key holds fits DynamoDB's 1024-byte limit here too: keep the two the same length.
_DELETE_MARK_PREFIX = "DELETING#"


def _delete_mark_key(namespace: str, ontology_id: str) -> dict[str, str]:
    return {"PK": _pk(namespace), "SK": f"{_DELETE_MARK_PREFIX}{ontology_id}"}


def acquire_delete_lock(namespace: str, deployment_id: str, ontology_id: str) -> None:
    """:func:`acquire_deploy_lock` for delete ``deployment_id`` of ``ontology_id``, marking it in the same transaction.

    The mark names the delete as the one checking now; a mark an earlier delete of it left keeps its ``passed_by``.
    While the mark is there an upload of the ontology is refused (:func:`put_ingest_stub`), and a delete of it runs
    even when its graph and row are gone.
    """
    lock = _lock_put(namespace, deployment_id)
    mark = (
        "Update",
        {
            "Key": _delete_mark_key(namespace, ontology_id),
            "UpdateExpression": (
                "SET ontology_id = :oid, checking_by = :id, started_at = if_not_exists(started_at, :now)"
            ),
            "ExpressionAttributeValues": {
                ":oid": ontology_id,
                ":id": deployment_id,
                ":now": lock["Item"]["updated_at"],
            },
        },
    )

    def decide(codes: list[str]) -> bool | None:
        if codes[0] != "ConditionalCheckFailed":
            return None
        _lock_held_by(namespace, deployment_id)
        return True

    _send_decided([("Put", lock), mark], decide)


def delete_mark(namespace: str, ontology_id: str) -> dict[str, Any] | None:
    """The mark of a delete of ``ontology_id`` that has not finished (:func:`acquire_delete_lock`), if there is one."""
    return _get(namespace, f"{_DELETE_MARK_PREFIX}{ontology_id}")


def _failed_condition(codes: list[str]) -> bool | None:
    return False if "ConditionalCheckFailed" in codes else None


def pass_delete_checks(namespace: str, ontology_id: str, deployment_id: str) -> bool:
    """Record on the mark that delete ``deployment_id``, the one checking, passed its checks; False when it cannot.

    It cannot when it no longer holds the lock or another delete checks now. Its teardown may begin only then, and a
    later delete of the ontology need not make the checks again.
    """
    operations: list[tuple[str, dict[str, Any]]] = [
        (
            "Update",
            {
                "Key": _delete_mark_key(namespace, ontology_id),
                "UpdateExpression": "SET passed_by = :id REMOVE checking_by",
                "ConditionExpression": "checking_by = :id",
                "ExpressionAttributeValues": {":id": deployment_id},
            },
        ),
        ("ConditionCheck", _lock_holder_args(namespace, deployment_id)),
    ]
    return _send_decided(operations, _failed_condition)


def withdraw_delete_mark(namespace: str, ontology_id: str, deployment_id: str) -> None:
    """Take back the mark of delete ``deployment_id``, refused while it checked.

    The mark goes when no delete passed its checks under it; otherwise only its ``checking_by`` does.
    """
    key = _delete_mark_key(namespace, ontology_id)
    values = {":id": deployment_id}
    steps: list[tuple[str, dict[str, Any]]] = [
        ("Delete", {"ConditionExpression": "checking_by = :id AND attribute_not_exists(passed_by)"}),
        # Only while a delete that passed is named, so the mark never names none.
        (
            "Update",
            {
                "UpdateExpression": "REMOVE checking_by",
                "ConditionExpression": "checking_by = :id AND attribute_exists(passed_by)",
            },
        ),
    ]
    for _ in range(dynamo_store.CONFLICT_ATTEMPTS):
        for kind, args in steps:
            if _send_decided([(kind, {"Key": key, "ExpressionAttributeValues": values, **args})], _failed_condition):
                return
        mark = delete_mark(namespace, ontology_id)
        if not mark or mark.get("checking_by") != deployment_id:
            return  # another delete checks now


def _finish_operation(
    namespace: str, ontology_id: str, deployment_id: str, mark: dict[str, Any] | None
) -> tuple[str, dict[str, Any]] | None:
    """The write that records delete ``deployment_id``'s teardown done on ``mark``; None when the mark is not its own.

    The mark goes, unless a later delete is checking: then only ``passed_by`` does, and that one decides.
    """
    if not mark or mark.get("passed_by") != deployment_id:
        return None
    key = _delete_mark_key(namespace, ontology_id)
    checker = mark.get("checking_by")
    if checker:
        return (
            "Update",
            {
                "Key": key,
                "UpdateExpression": "REMOVE passed_by",
                "ConditionExpression": "passed_by = :id AND checking_by = :checker",
                "ExpressionAttributeValues": {":id": deployment_id, ":checker": checker},
            },
        )
    return (
        "Delete",
        {
            "Key": key,
            "ConditionExpression": "passed_by = :id AND attribute_not_exists(checking_by)",
            "ExpressionAttributeValues": {":id": deployment_id},
        },
    )


def finish_delete_mark(namespace: str, ontology_id: str, deployment_id: str) -> bool:
    """Record that delete ``deployment_id``'s teardown of ``ontology_id`` is done; False when a later delete passed.

    A mark already gone reads as done: a write of its own that landed, its answer lost, or a later delete finished.
    """
    for _ in range(dynamo_store.CONFLICT_ATTEMPTS):
        mark = delete_mark(namespace, ontology_id)
        if mark is None:
            return True
        operation = _finish_operation(namespace, ontology_id, deployment_id, mark)
        if operation is None:
            return False
        if _send_decided([operation], _failed_condition):
            return True
    return False


def finish_registered_delete(namespace: str, ontology_id: str, deployment_id: str) -> bool:
    """Delete the registry row of delete ``deployment_id`` and record its teardown done, in one transaction.

    False when a later delete passed its checks since (one that took this delete's stale lock over finishes it); the
    mark decides, as the row names the last delete that flipped it, which may have been refused after. A row already
    gone reads as done, so a transaction of its own that landed, its answer lost, is not taken for a takeover. With
    no mark, a row there is not this delete's: the one that took it over finished, and the ontology was made again.
    """
    for _ in range(dynamo_store.CONFLICT_ATTEMPTS):
        mark = delete_mark(namespace, ontology_id)
        if mark is not None and mark.get("passed_by") != deployment_id:
            return False
        row = dynamo_store.get_ontology_registry(namespace, ontology_id, consistent=True)
        if mark is None:
            return row is None
        if row is None:
            return finish_delete_mark(namespace, ontology_id, deployment_id)
        # No condition on the row: the mark's says this delete still owns the teardown, and an upload worker still
        # running when the delete began may have rewritten the row since.
        operations: list[tuple[str, dict[str, Any]]] = [
            (
                "Delete",
                {"Key": {"PK": dynamo_store._namespace_pk(namespace), "SK": dynamo_store._ontology_sk(ontology_id)}},
            )
        ]
        operation = _finish_operation(namespace, ontology_id, deployment_id, mark)
        if operation is not None:
            operations.append(operation)
        if _send_decided(operations, _failed_condition):
            return True
    return False


def _upload_checks(namespace: str, ontology_id: str) -> list[tuple[str, dict[str, Any]]]:
    """An upload's checks: no live ontology delete holds the deploy lock, and none of this ontology is unfinished."""
    return [
        (
            "ConditionCheck",
            {
                "Key": {"PK": _pk(namespace), "SK": _LOCK_SK},
                "ConditionExpression": (
                    "attribute_not_exists(PK) OR attribute_not_exists(heartbeat_ts) OR heartbeat_ts < :stale "
                    "OR NOT begins_with(deployment_id, :delete)"
                ),
                "ExpressionAttributeValues": {
                    ":stale": int(_now().timestamp()) - STALE_SECONDS,
                    ":delete": DELETE_LOCK_PREFIX,
                },
            },
        ),
        (
            "ConditionCheck",
            {"Key": _delete_mark_key(namespace, ontology_id), "ConditionExpression": "attribute_not_exists(PK)"},
        ),
    ]


def _upload_decided(codes: list[str]) -> bool | None:
    """An upload transaction ending in :func:`_upload_checks`: False when only its own conditions failed."""
    *own, lock, unfinished = codes
    if lock == "ConditionalCheckFailed":  # a live delete: it may well finish the other on its own
        raise OntologyDeleteInProgress
    if unfinished == "ConditionalCheckFailed":
        raise OntologyDeleteUnfinished
    if "ConditionalCheckFailed" in own and set(codes) <= {"None", "ConditionalCheckFailed"}:
        return False
    return None


def _stub_put(namespace: str, ontology_id: str, fields: dict[str, Any], condition: str) -> tuple[str, dict[str, Any]]:
    now = _now()
    return (
        "Put",
        {
            "Item": {
                "PK": dynamo_store._namespace_pk(namespace),
                "SK": dynamo_store._ontology_sk(ontology_id),
                "namespace": namespace,
                "ontology_id": ontology_id,
                **fields,
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            },
            "ConditionExpression": condition,
        },
    )


def put_ingest_stub(namespace: str, ontology_id: str, fields: dict[str, Any]) -> bool:
    """Write an upload's stub registry row; False when a row is already there.

    One transaction with :func:`_upload_checks`. A delete reads the registry strongly consistently under its lock and
    drops the graph while it holds it, so an upload that wrote its row, and then its graph, in between would leave the
    ontology's old classes beside its new ones or lose the new ones with the drop. Raises
    :class:`OntologyDeleteInProgress` or :class:`OntologyDeleteUnfinished` when a check failed. A row is taken to be
    there only when the checks passed; a transaction cancelled for a conflict or throttling is sent again a few times,
    and then raises, as does one cancelled for no known cause or with an incomplete answer.
    """
    stub = _stub_put(namespace, ontology_id, fields, "attribute_not_exists(PK)")
    return _send_decided([stub, *_upload_checks(namespace, ontology_id)], _upload_decided)


def take_over_ingest_stub(
    namespace: str, ontology_id: str, fields: dict[str, Any], previous_job_id: str, *, unstarted: bool
) -> bool:
    """Replace the stub row an upload that ended, or never started, left; False when it is no longer that stub.

    ``previous_job_id`` names the job of the upload that wrote it ("" for a stub that names none). With ``unstarted``
    that job is recorded failed in the same transaction, unless it started meanwhile, so its worker never starts on
    the stub (``dynamo_store.start_ingest_job``). Checked, and sent, as :func:`put_ingest_stub`.
    """
    owner = "ingest_job_id = :previous" if previous_job_id else "attribute_not_exists(ingest_job_id)"
    stub = _stub_put(namespace, ontology_id, fields, f"#s = :ingesting AND {owner}")
    stub[1]["ExpressionAttributeNames"] = {"#s": "status"}
    stub[1]["ExpressionAttributeValues"] = {":ingesting": "ingesting"}
    if previous_job_id:
        stub[1]["ExpressionAttributeValues"][":previous"] = previous_job_id
    operations = [stub]
    if unstarted and previous_job_id:
        operations.append(("Put", dynamo_store.unstarted_ingest_job_fence(namespace, previous_job_id, ontology_id)))
    return _send_decided([*operations, *_upload_checks(namespace, ontology_id)], _upload_decided)


def _heartbeat_args(namespace: str, deployment_id: str) -> dict[str, Any]:
    now = _now()
    return {
        "Key": {"PK": _pk(namespace), "SK": _LOCK_SK},
        "UpdateExpression": "SET heartbeat_ts = :ts, updated_at = :now",
        "ConditionExpression": "deployment_id = :id",
        "ExpressionAttributeValues": {":ts": int(now.timestamp()), ":now": now.isoformat(), ":id": deployment_id},
    }


def heartbeat_deploy_lock(namespace: str, deployment_id: str) -> bool:
    """Refresh the lock's heartbeat; return False when ``deployment_id`` no longer holds it."""
    try:
        dynamo_store._retry_conflicts(
            dynamo_store._get_table().update_item, **_heartbeat_args(namespace, deployment_id)
        )
    except ClientError as e:
        if _conditional_failed(e):
            return False
        raise
    return True


def release_deploy_lock(namespace: str, deployment_id: str) -> None:
    """Delete the lock if ``deployment_id`` holds it (no-op otherwise)."""
    try:
        dynamo_store._retry_conflicts(
            dynamo_store._get_table().delete_item, **_lock_holder_args(namespace, deployment_id)
        )
    except ClientError as e:
        if not _conditional_failed(e):
            raise


def deploy_lock_holder(namespace: str) -> str | None:
    """Return the deployment id holding a live lock, or None."""
    item = _get(namespace, _LOCK_SK)
    if not item or int(item.get("heartbeat_ts", 0)) < int(_now().timestamp()) - STALE_SECONDS:
        return None
    return str(item["deployment_id"])
