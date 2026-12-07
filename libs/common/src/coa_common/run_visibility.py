# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Which ingestion runs a lexical-graph reader may return.

Every row a document source writes carries the source (``doc_source_id``) and
the run that wrote it (``coa_run_id``). A source with a committed run shows the
rows of that run only. A source without one shows its untagged rows, written
before rows carried a run. A source being deleted shows nothing. The view is
built from one read of the namespace's source items and rendered for OpenSearch
and openCypher queries. Only an ``AVAILABLE`` view has a predicate: an empty
filter would match every row.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, TypeGuard

import structlog
from botocore.exceptions import BotoCoreError, ClientError

from coa_common.constants import (
    RUN_TAG_RUN_ID,
    RUN_TAG_SOURCE_ID,
    SOURCE_STATUS_DELETE_FAILED,
    SOURCE_STATUS_DELETING,
    SOURCE_TYPE_DOCUMENTS,
)

logger = structlog.get_logger(__name__)

# Source, run and namespace IDs are lowercase UUIDs. Anything else is refused
# before it reaches a query, because toolkit 3.18.7 interpolates filter values
# into openCypher without escaping them. Both patterns are used with fullmatch.
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_CYPHER_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_DELETING_STATUSES = frozenset({SOURCE_STATUS_DELETING, SOURCE_STATUS_DELETE_FAILED})

# How many malformed items an unavailable view's reason names.
_MALFORMED_NAMED = 5

# Where the toolkit puts a row's source metadata in the chunk and topic indexes.
OPENSEARCH_SOURCE_METADATA = "metadata.source.metadata"

# A full source item can carry discovered schemas. The projection only trims what
# comes back: DynamoDB still reads whole items, so a page's 1 MB limit and the
# read capacity are counted before it.
_PROJECTION = "#sk, sourceId, sourceType, #status, committedRunId"
_PROJECTION_NAMES = {"#sk": "SK", "#status": "status"}

DEFAULT_READ_TIMEOUT_SECONDS = 5.0


class VisibilityStatus(StrEnum):
    """Whether a reader can query, and with what."""

    AVAILABLE = "available"
    NO_DOCUMENT_SOURCES = "no_document_sources"
    UNAVAILABLE = "unavailable"


class SourceInventoryUnavailable(RuntimeError):
    """The namespace's source items could not be read completely, or could not be trusted."""


@dataclass(frozen=True)
class RunVisibility:
    """The runs a reader may return for one namespace, for one request."""

    status: VisibilityStatus
    committed_run_ids: frozenset[str] = field(default_factory=frozenset)
    legacy_source_ids: frozenset[str] = field(default_factory=frozenset)
    # Document sources hidden because they are being deleted. Reported, not queried.
    deleting_source_ids: frozenset[str] = field(default_factory=frozenset)
    reason: str = ""
    # ``(source ID, committed run ID)`` for each run in ``committed_run_ids``, sorted.
    # Empty when the view was not built from source items.
    committed_runs: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        """Refuse a view the renderers could not trust; raises ``ValueError``.

        Every ID is a lowercase UUID, a source being deleted is not also shown,
        and a view selects rows exactly when it is ``AVAILABLE``. When
        ``committed_runs`` is given, it pairs each committed run with one source
        of its own. The view keeps frozen copies, so a caller's own set cannot
        change it after the check.
        """
        object.__setattr__(self, "status", VisibilityStatus(self.status))
        for name in ("committed_run_ids", "legacy_source_ids", "deleting_source_ids"):
            object.__setattr__(self, name, frozenset(getattr(self, name)))
        object.__setattr__(self, "committed_runs", tuple((source, run) for source, run in self.committed_runs))
        ids = (*self.committed_run_ids, *self.legacy_source_ids, *self.deleting_source_ids)
        if not all(_is_uuid(value) for value in ids):
            raise ValueError("every source and run ID in a view must be a lowercase UUID")
        if self.legacy_source_ids & self.deleting_source_ids:
            raise ValueError("a source being deleted cannot also be shown")
        if (self.status is VisibilityStatus.AVAILABLE) != bool(self.committed_run_ids or self.legacy_source_ids):
            raise ValueError("a view selects rows exactly when it is available")
        if self.committed_runs:
            sources = {source for source, _ in self.committed_runs}
            runs = {run for _, run in self.committed_runs}
            if (
                not all(_is_uuid(value) for value in (*sources, *runs))
                or len(sources) != len(self.committed_runs)
                or len(runs) != len(self.committed_runs)
                or runs != self.committed_run_ids
                or sources & (self.legacy_source_ids | self.deleting_source_ids)
            ):
                raise ValueError("committed_runs must pair each committed run with one source of its own")

    @classmethod
    def unavailable(cls, reason: str) -> RunVisibility:
        """A view for a namespace whose source items could not be read."""
        return cls(VisibilityStatus.UNAVAILABLE, reason=reason)

    def committed_run_of(self, source_id: str) -> str | None:
        """The committed run of ``source_id``; ``None`` for a legacy, hidden or unknown source.

        Raises ``ValueError`` for a view that has committed runs but not their
        sources, because it was not built from source items.
        """
        if self.committed_run_ids and not self.committed_runs:
            raise ValueError("the view does not know which source each committed run belongs to")
        return next((run for source, run in self.committed_runs if source == source_id), None)

    @property
    def fingerprint(self) -> str:
        """A digest of what the view selects, stable across item order."""
        digest = hashlib.sha256(self.status.value.encode())
        for name, ids in (("run", self.committed_run_ids), ("legacy", self.legacy_source_ids)):
            for value in sorted(ids):
                digest.update(f"|{name}:{value}".encode())
        return digest.hexdigest()[:16]

    def summary(self) -> dict[str, Any]:
        """Counts and status for logs and traces."""
        return {
            "status": self.status.value,
            "committed_runs": len(self.committed_run_ids),
            "legacy_sources": len(self.legacy_source_ids),
            "deleting_sources": len(self.deleting_source_ids),
            "reason": self.reason,
        }


def _is_uuid(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _UUID_RE.fullmatch(value) is not None


def _malformed_entry(item: Mapping[str, Any], attribute: str) -> str:
    return f"{str(item.get('SK'))[:60]!r} ({attribute})"


def build_run_visibility(items: Iterable[Mapping[str, Any]]) -> RunVisibility:
    """Build the view from a namespace's source items.

    The view is unavailable when a document source item has a source ID or
    committed run that is not a lowercase UUID, a key other than
    ``SRC#<sourceId>``, the source ID of another item, the committed run of
    another source, or a status that is present but not a string. That holds
    even when the source is being deleted: its rows cannot be matched safely,
    and hiding only that source would read as "no documents". The reason names
    the first few such items. A missing status counts as not being deleted.
    """
    committed: dict[str, str] = {}
    legacy: set[str] = set()
    deleting: set[str] = set()
    claims: dict[str, list[Mapping[str, Any]]] = {}
    malformed: list[str] = []
    for item in items:
        if item.get("sourceType") != SOURCE_TYPE_DOCUMENTS:
            continue
        source_id = item.get("sourceId")
        run_id = item.get("committedRunId")
        if not _is_uuid(source_id):
            malformed.append(_malformed_entry(item, "sourceId"))
        elif item.get("SK") != f"SRC#{source_id}":
            malformed.append(_malformed_entry(item, "SK"))
        elif source_id in committed or source_id in legacy or source_id in deleting:
            malformed.append(_malformed_entry(item, "repeated sourceId"))
        elif run_id is not None and not _is_uuid(run_id):
            malformed.append(_malformed_entry(item, "committedRunId"))
        elif not isinstance(item.get("status"), str | None):
            malformed.append(_malformed_entry(item, "status"))
        else:
            if run_id is not None:
                claims.setdefault(run_id, []).append(item)
            if item.get("status") in _DELETING_STATUSES:
                deleting.add(source_id)
            elif run_id is None:
                legacy.add(source_id)
            else:
                committed[source_id] = run_id
    malformed.extend(
        _malformed_entry(item, "shared committedRunId")
        for claimants in claims.values()
        if len(claimants) > 1
        for item in claimants
    )
    if malformed:
        named = ", ".join(malformed[:_MALFORMED_NAMED])
        more = f" and {len(malformed) - _MALFORMED_NAMED} more" if len(malformed) > _MALFORMED_NAMED else ""
        return RunVisibility.unavailable(f"{len(malformed)} document source item(s) cannot be trusted: {named}{more}")
    return RunVisibility(
        VisibilityStatus.AVAILABLE if committed or legacy else VisibilityStatus.NO_DOCUMENT_SOURCES,
        committed_run_ids=frozenset(committed.values()),
        legacy_source_ids=frozenset(legacy),
        deleting_source_ids=frozenset(deleting),
        committed_runs=tuple(sorted(committed.items())),
    )


def _read_error(exc: ClientError | BotoCoreError) -> str:
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code") or type(exc).__name__)
    return type(exc).__name__


def query_source_items(
    table: Any,
    namespace_id: str,
    *,
    timeout_seconds: float = DEFAULT_READ_TIMEOUT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> list[dict[str, Any]]:
    """Read every source item of a namespace, all pages, strongly consistent.

    ``table`` is a boto3 DynamoDB ``Table`` for the sources table and
    ``namespace_id`` the namespace's ID, not its name. Raises
    :class:`SourceInventoryUnavailable` when DynamoDB fails a read, naming its
    error code, or when another page is still to be read after
    ``timeout_seconds``. Any other exception is a programming error and
    propagates. The deadline is checked between pages, so a caller that must not
    wait longer for one slow page bounds the call itself.
    """
    if not _is_uuid(namespace_id):
        raise SourceInventoryUnavailable(f"namespace ID is not a UUID: {namespace_id!r}")
    deadline = clock() + timeout_seconds
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": "PK = :pk AND begins_with(SK, :src)",
        "ExpressionAttributeValues": {":pk": f"NS#{namespace_id}", ":src": "SRC#"},
        "ProjectionExpression": _PROJECTION,
        "ExpressionAttributeNames": dict(_PROJECTION_NAMES),
        "ConsistentRead": True,
    }
    items: list[dict[str, Any]] = []
    while True:
        try:
            page = table.query(**kwargs)
        except (ClientError, BotoCoreError) as exc:
            raise SourceInventoryUnavailable(f"source items read failed: {_read_error(exc)}") from exc
        items.extend(page.get("Items", []))
        last_key = page.get("LastEvaluatedKey")
        if not last_key:
            return items
        if clock() > deadline:
            raise SourceInventoryUnavailable(f"source items not read within {timeout_seconds:g} s")
        kwargs["ExclusiveStartKey"] = last_key


def resolve_run_visibility(
    table: Any,
    namespace_id: str,
    *,
    timeout_seconds: float = DEFAULT_READ_TIMEOUT_SECONDS,
) -> RunVisibility:
    """Read the namespace's source items and build the view.

    A failed or late read, or items the view cannot trust, give an
    ``UNAVAILABLE`` view, logged with the reason. Any other exception is a
    programming error and propagates.
    """
    try:
        items = query_source_items(table, namespace_id, timeout_seconds=timeout_seconds)
    except SourceInventoryUnavailable as exc:
        logger.warning("run_visibility_unavailable", namespace_id=namespace_id, reason=str(exc), exc_info=exc)
        return RunVisibility.unavailable(str(exc))
    view = build_run_visibility(items)
    if view.status is VisibilityStatus.UNAVAILABLE:
        logger.warning("run_visibility_unavailable", namespace_id=namespace_id, reason=view.reason)
    return view


def _require_available(view: RunVisibility) -> None:
    if view.status is not VisibilityStatus.AVAILABLE:
        raise ValueError(f"a {view.status.value} view has no predicate; skip the query instead")


def opensearch_filter(view: RunVisibility, *, field_prefix: str = OPENSEARCH_SOURCE_METADATA) -> dict[str, Any]:
    """The view as an OpenSearch filter clause, for ``knn.filter`` or ``bool.filter``.

    Two branches whatever the number of sources, because a run ID belongs to one
    source. String metadata is mapped as text with a ``.keyword`` subfield, and a
    ``term`` on the text field does not match a UUID, so the matches use ``.keyword``.
    """
    _require_available(view)
    branches: list[dict[str, Any]] = []
    if view.committed_run_ids:
        branches.append({"terms": {f"{field_prefix}.{RUN_TAG_RUN_ID}.keyword": sorted(view.committed_run_ids)}})
    if view.legacy_source_ids:
        branches.append(
            {
                "bool": {
                    "filter": [
                        {"terms": {f"{field_prefix}.{RUN_TAG_SOURCE_ID}.keyword": sorted(view.legacy_source_ids)}},
                        {"bool": {"must_not": {"exists": {"field": f"{field_prefix}.{RUN_TAG_RUN_ID}"}}}},
                    ]
                }
            }
        )
    return {"bool": {"should": branches, "minimum_should_match": 1}}


def cypher_predicate(
    view: RunVisibility,
    *,
    variable: str = "source",
    parameter_prefix: str = "visible",
) -> tuple[str, dict[str, list[str]]]:
    """The view as an openCypher boolean expression on a ``__Source__`` node, and its parameters.

    The IDs travel as list parameters, so the query text does not grow with the
    number of sources.
    """
    _require_available(view)
    if not _CYPHER_NAME_RE.fullmatch(variable) or not _CYPHER_NAME_RE.fullmatch(parameter_prefix):
        raise ValueError("variable and parameter_prefix must be openCypher identifiers")
    clauses: list[str] = []
    parameters: dict[str, list[str]] = {}
    if view.committed_run_ids:
        name = f"{parameter_prefix}_run_ids"
        clauses.append(f"{variable}.{RUN_TAG_RUN_ID} IN ${name}")
        parameters[name] = sorted(view.committed_run_ids)
    if view.legacy_source_ids:
        name = f"{parameter_prefix}_legacy_source_ids"
        clauses.append(f"({variable}.{RUN_TAG_SOURCE_ID} IN ${name} AND {variable}.{RUN_TAG_RUN_ID} IS NULL)")
        parameters[name] = sorted(view.legacy_source_ids)
    return f"({' OR '.join(clauses)})", parameters
