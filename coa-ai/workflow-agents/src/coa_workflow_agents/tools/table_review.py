# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The OnboardingAgent's tools for reviewing a database source's tables before approval.

The direct tools list and read tables, review a table or column, and edit keys and business metadata. The file
tools batch that work: ``dump_source_review`` and ``dump_table_review`` write the review file, a person or agent
edits it, and ``apply_source_review`` and ``apply_table_review`` validate it as a whole before writing to COA.
The server owns the directory the files live in and names them from the ids, so no tool takes a path.

``tools/source_review.py`` holds the pure build, parse and plan logic; this module does the I/O.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

import requests
import structlog
from coa_control_plane_server.models.review_source_column_request_content import ReviewSourceColumnRequestContent
from coa_control_plane_server.models.review_source_table_request_content import ReviewSourceTableRequestContent
from coa_control_plane_server.models.update_source_column_metadata_request_content import (
    UpdateSourceColumnMetadataRequestContent,
)
from coa_control_plane_server.models.update_source_table_metadata_request_content import (
    UpdateSourceTableMetadataRequestContent,
)
from strands import tool
from strands.types.tools import AgentTool

from coa_workflow_agents.auth.caller import CallerTokenExpiredError
from coa_workflow_agents.clients.coa_api_client import (
    LIST_SOURCE_TABLES_MAX_RESULTS,
    CoaApiClient,
    CoaApiError,
    check_path_segment,
)
from coa_workflow_agents.config import DEFAULT_REVIEW_DIR
from coa_workflow_agents.tools import source_review
from coa_workflow_agents.tools._shared import as_list, build_model, clamp, collect_pages, open_regular_file

logger = structlog.get_logger(__name__)

# COA has no batch table-detail endpoint, so a wide source is one GetSourceTable per table; a small pool over
# the client's session turns N serial round trips into N/8 waves without flooding the API. The threads share
# the session, which holds no per-request state, and the token provider only reads.
_MAX_TABLE_FETCH_WORKERS = 8
# The largest review file: a table of 100 columns is about 64 KiB, so a source of a few hundred wide tables
# reaches it. A dump over the limit is refused, because apply would not read it.
_MAX_REVIEW_FILE_BYTES = 20 * 1024 * 1024
# A refusal lists at most this many errors of at most this many characters each: an error echoes the value
# that was wrong, and one slip can make tens of thousands.
_MAX_REPORTED_ERRORS = 25
_MAX_ERROR_CHARS = 300
_MAX_FILE_STEM_CHARS = 200


@dataclass
class _Listing:
    """A source's table summaries, and whether COA's listing is degraded."""

    tables: list[dict[str, Any]]
    skipped: int = 0  # tables COA could not load (``skippedAssets``)
    truncated: bool = False  # the pager stopped on a repeated page token

    @property
    def partial(self) -> bool:
        """True when some of the source's tables are missing from ``tables``."""
        return self.skipped > 0 or self.truncated

    def note(self) -> dict[str, Any]:
        """The reply fields that say the listing is partial."""
        return {
            **({"skippedAssets": self.skipped} if self.skipped else {}),
            **({"truncated": True} if self.truncated else {}),
        }

    def reason(self) -> str:
        """Why the listing is partial, for an error message."""
        if self.skipped:
            return f"COA could not load {self.skipped} of this source's tables"
        return "COA's table listing did not finish"


def _list_tables(
    client: CoaApiClient,
    namespace_id: str,
    source_id: str,
    *,
    page_size: int = LIST_SOURCE_TABLES_MAX_RESULTS,
    review_status: str | None = None,
) -> _Listing:
    """Every table summary of a source: the listing is paged through to the end, never cut at one page."""
    listing = _Listing([])
    last_token: Any = None

    def fetch(token: str | None) -> Any:
        nonlocal last_token
        page = client.list_source_tables(
            namespace_id, source_id, max_results=page_size, next_token=token, review_status=review_status
        )
        skipped = page.get("skippedAssets")
        if isinstance(skipped, int) and skipped > 0:
            listing.skipped += skipped
        last_token = page.get("nextToken")
        return page

    listing.tables = collect_pages(fetch, "tables")
    # A normal end leaves the last page without a token; a pager that stopped on a repeated one leaves it set.
    listing.truncated = bool(last_token)
    return listing


def _fetch_tables_concurrently(
    client: CoaApiClient, namespace_id: str, source_id: str, table_ids: list[str], *, missing_ok: bool = False
) -> list[dict[str, Any] | None]:
    """GetSourceTable for each id, concurrently, in input order; with ``missing_ok`` a missing table is ``None``.

    A failure, whichever table it is, cancels the fetches not yet started and is raised. Each fetch runs in a
    copy of the caller's context, so the run's ``run_id`` stays on the log lines the client writes from the
    pool threads.
    """

    def get(table_id: str) -> dict[str, Any] | None:
        try:
            return client.get_source_table(namespace_id, source_id, table_id)
        except CoaApiError as exc:
            if missing_ok and exc.status_code == 404:
                return None
            raise

    if not table_ids:
        return []
    workers = min(_MAX_TABLE_FETCH_WORKERS, len(table_ids))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="review_tables") as pool:
        futures = [pool.submit(contextvars.copy_context().run, get, tid) for tid in table_ids]
        done, _ = wait(futures, return_when=FIRST_EXCEPTION)
        failures = [e for f in futures if f in done and (e := f.exception()) is not None]
        if failures:
            for future in futures:
                future.cancel()
            raise failures[0]
        return [future.result() for future in futures]


def _review_file(directory: str, source_id: str, table_id: str | None = None) -> str:
    """The review file of a source, or of one of its tables, in the server's review directory.

    Raises ``ValueError`` for an id that cannot be a path segment. The name is the quoted ids, so the caller
    never chooses a path.
    """
    check_path_segment(source_id)
    stem = quote(source_id, safe="")
    if table_id is not None:
        check_path_segment(table_id)
        stem += f"--{quote(table_id, safe='')}"
    if len(stem) > _MAX_FILE_STEM_CHARS:
        stem = f"{stem[: _MAX_FILE_STEM_CHARS - 17]}-{hashlib.sha256(stem.encode()).hexdigest()[:16]}"
    return os.path.join(directory, f"{stem}.json")


def _write_review(path: str, doc: source_review.ReviewDocument) -> None:
    """Write the review file whole, replacing an earlier one. Raises ``ValueError`` when it cannot.

    The file is written beside the target and renamed over it, so a failed write never leaves a half-written
    file where the caller's edits were.
    """
    text = json.dumps(doc, indent=2)
    if len(text.encode("utf-8")) > _MAX_REVIEW_FILE_BYTES:
        raise ValueError(
            f"the review file would be more than {_MAX_REVIEW_FILE_BYTES // (1024 * 1024)} MiB, which apply will "
            "not read: review a few tables at a time with dump_table_review"
        )
    temporary = f"{path}.tmp"
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with os.fdopen(open_regular_file(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC), "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(temporary, path)
    except (OSError, ValueError) as exc:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        reason = exc.strerror if isinstance(exc, OSError) else str(exc)
        raise ValueError(f"could not write the review file: {reason or type(exc).__name__}") from exc


def _read_review(path: str) -> str:
    """The review file's text. Raises ``FileNotFoundError``, or ``ValueError`` for a file apply will not read."""
    try:
        with os.fdopen(open_regular_file(path, os.O_RDONLY), "rb") as f:
            data = f.read(_MAX_REVIEW_FILE_BYTES + 1)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(f"could not read the review file: {exc.strerror or type(exc).__name__}") from exc
    if not data or len(data) > _MAX_REVIEW_FILE_BYTES:
        raise ValueError(f"the review file must be 1 byte to {_MAX_REVIEW_FILE_BYTES} bytes")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"could not read the review file: {exc}") from exc


def _request(op: source_review.PlannedOp) -> Any:
    """The generated request body for a planned call, or None for the whole-source decision."""
    match op.kind:
        case "column_metadata":
            overrides = source_review.metadata_overrides(op.item.overrides)
            return UpdateSourceColumnMetadataRequestContent(overrides=overrides)
        case "table_metadata":
            return UpdateSourceTableMetadataRequestContent(
                overrides=source_review.metadata_overrides(op.item.overrides)
            )
        case "keys":
            return source_review.keys_request(op.item.primary_key, op.item.foreign_keys, op.item.table_name)
        case "column_review":
            return ReviewSourceColumnRequestContent(decision=op.item.decision)
        case "table_review":
            return ReviewSourceTableRequestContent(decision=op.item.decision)
    return None


def _send(client: CoaApiClient, namespace_id: str, source_id: str, op: source_review.PlannedOp) -> None:
    """Make one planned call."""
    request = _request(op)
    match op.kind:
        case "column_metadata":
            client.update_source_column_metadata(namespace_id, source_id, op.table_id, op.column_name, request)
        case "table_metadata":
            client.update_source_table_metadata(namespace_id, source_id, op.table_id, request)
        case "keys":
            client.update_source_table_keys(namespace_id, source_id, op.table_id, request)
        case "column_review":
            client.review_source_column(namespace_id, source_id, op.table_id, op.column_name, request)
        case "table_review":
            client.review_source_table(namespace_id, source_id, op.table_id, request)
        case "source":
            (client.approve_source if op.item == "APPROVE" else client.reject_source)(namespace_id, source_id)


def _check_plan_ids(plan: source_review.ReviewPlan) -> None:
    """Raise ``ValueError`` if an id the plan puts in a request path cannot be a path segment (``..``)."""
    for op in plan.operations():
        for segment in (op.table_id, op.column_name):
            if segment:
                check_path_segment(segment)


def _execute_review_plan(
    client: CoaApiClient, namespace_id: str, plan: source_review.ReviewPlan
) -> tuple[list[str], str | None]:
    """Run the plan's calls in order. Returns ``(applied, error)``.

    COA has no multi-table rollback, so ``applied`` lists the edits that landed and ``error`` says why the
    run stopped: an API error, a transport error or an expired caller token. A programming bug propagates.
    """
    applied: list[str] = []
    try:
        for op in plan.operations():
            _send(client, namespace_id, plan.source_id, op)
            applied.append(op.label)
    except CoaApiError as exc:
        return applied, str(exc)
    except requests.RequestException as exc:
        return applied, f"{type(exc).__name__}: the request to COA failed"
    except CallerTokenExpiredError as exc:
        return applied, str(exc)
    return applied, None


def _changed_since_dump(plan: source_review.ReviewPlan, table_id: str, live: dict[str, Any] | None) -> str | None:
    """Why the file no longer describes this table in COA, or None when the plan can apply to it."""
    if live is None:
        return "it is no longer in the source"
    dumped = plan.dumped.get(table_id, source_review.DumpedTable())
    ops = [op for op in plan.operations() if op.table_id == table_id]
    status = live.get("reviewStatus")
    planned = next((op.item.decision.value for op in ops if op.kind == "table_review"), None)
    if status == "REJECTED" and any(op.kind in ("column_metadata", "table_metadata", "keys") for op in ops):
        return "it is REJECTED in COA, which refuses metadata and key edits to it: remove those edits from the file"
    if dumped.review_status and status not in (dumped.review_status, planned):
        return f"its review status is now {status}, not {dumped.review_status}"
    columns = {c.get("name") for c in as_list(live.get("columns"))}
    if dumped.columns is not None and columns != dumped.columns:
        return "its columns changed (a re-scan)"
    keys = next((op.item for op in ops if op.kind == "keys"), None)
    if keys is None:
        return None
    live_pk = tuple(source_review.pk_columns(live.get("primaryKey")) or ())
    if (
        keys.primary_key is not None
        and dumped.primary_key is not None
        and live_pk
        not in (
            dumped.primary_key,
            tuple(keys.primary_key),
        )
    ):
        return "its primary key changed"
    if keys.dumped_foreign_keys is not None:
        current = source_review.fk_identities(live.get("foreignKeys"))
        # Matching the planned list is a re-run after a partial apply that already landed this table.
        if current not in (keys.dumped_foreign_keys, source_review.fk_identities(keys.foreign_keys)):
            return "its foreign keys changed"
    return None


def _stale_tables(client: CoaApiClient, namespace_id: str, plan: source_review.ReviewPlan) -> dict[str, Any] | None:
    """A ``stale`` error if COA's version of a table the plan writes to differs from the file's.

    UpdateSourceTableKeys replaces a table's whole key list and a metadata edit on a rejected table is a 409,
    so each table is read first: a removed table, a changed review status, columns, primary key or foreign
    keys would make the apply fail or overwrite a change. A re-run after a partial apply is not stale.
    """
    ids = plan.touched_table_ids()
    names = {op.table_id: op.item.table_name for op in plan.operations() if op.table_id}
    live = _fetch_tables_concurrently(client, namespace_id, plan.source_id, ids, missing_ok=True)
    problems = [
        f"table {names[tid]}: {why}"
        for tid, table in zip(ids, live, strict=True)
        if (why := _changed_since_dump(plan, tid, table))
    ]
    if not problems:
        return None
    return {"error": "stale", "errors": [*problems, "Dump again, redo the edits that still apply, then apply"]}


def _unreviewed_source_tables(listing: _Listing, plan: source_review.ReviewPlan) -> dict[str, Any] | None:
    """An ``incomplete`` error if a whole-source APPROVE would approve a table the file does not decide.

    The plan only sees the tables in the file, so a file with tables deleted, or one dumped while COA could
    not load some, would otherwise approve tables nobody reviewed.
    """
    if listing.partial:
        return {
            "error": "incomplete",
            "errors": [
                f"{listing.reason()}, so the file cannot be checked against the whole source: "
                "no sourceDecision APPROVE until COA lists every table"
            ],
        }
    ids = {tid for s in listing.tables if (tid := source_review.summary_table_id(s))}
    unnamed = sum(1 for s in listing.tables if not source_review.summary_table_id(s))
    missing = sorted(ids - {tr.table_id for tr in plan.table_reviews})
    if not missing and not unnamed:
        return None
    return {
        "error": "incomplete",
        "errors": [
            "sourceDecision APPROVE needs every table of the source in the file as APPROVE or REJECT; "
            f"{len(missing) + unnamed} table(s) are not decided there, for example {missing[:5]}. "
            "Dump the review again, or decide them"
        ],
    }


def _refused(tool_name: str, namespace_id: str, source_id: str, response: dict[str, Any]) -> dict[str, Any]:
    """Log that an apply was refused, and return the response."""
    logger.info(
        "review_apply_refused",
        tool=tool_name,
        reason=response["error"],
        namespace_id=namespace_id,
        source_id=source_id,
    )
    return response


def _load_plan(
    path: str, namespace_id: str, source_id: str, *, table_id: str | None = None
) -> source_review.ReviewPlan | dict[str, Any]:
    """Read and validate a review file into a plan, or return the refusal as the tool's response.

    ``table_id`` is set for a one-table file, which must then describe that table.
    """
    single_table = table_id is not None
    try:
        doc = source_review.load_review_document(_read_review(path))
        if single_table != source_review.is_single_table(doc):
            raise ValueError(
                "this is not a single-table review file: write one with dump_table_review"
                if single_table
                else "this is a single-table review file: apply it with apply_table_review"
            )
        plan = source_review.plan_from_document(doc)
        _check_plan_ids(plan)
    except FileNotFoundError:
        return {"error": "not_found", "errors": ["there is no review file for this: dump it first"]}
    except ValueError as exc:
        return {"error": "invalid", "errors": [str(exc)]}
    except source_review.ReviewValidationError as exc:
        errors = [
            e if len(e) <= _MAX_ERROR_CHARS else f"{e[:_MAX_ERROR_CHARS]}..." for e in exc.errors[:_MAX_REPORTED_ERRORS]
        ]
        if len(exc.errors) > len(errors):
            errors.append(f"and {len(exc.errors) - len(errors)} more")
        return {"error": "invalid", "errors": errors}
    if (plan.namespace_id, plan.source_id) != (namespace_id, source_id):
        return {
            "error": "mismatch",
            "errors": [
                f"the review file is for source {plan.source_id} in namespace {plan.namespace_id}, "
                f"not source {source_id} in this agent's namespace {namespace_id}"
            ],
        }
    if single_table and list(plan.dumped) != [table_id]:
        return {
            "error": "mismatch",
            "errors": [f"the review file is for table {next(iter(plan.dumped), None)!r}, not table {table_id!r}"],
        }
    return plan


def _run_review_apply(
    client: CoaApiClient,
    namespace_id: str,
    plan: source_review.ReviewPlan,
    *,
    apply: bool,
    tool_name: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The pre-write checks, the dry run and the apply that both apply tools share."""
    summary = {
        "sourceId": plan.source_id,
        "plan": source_review.describe_plan(plan),
        "metadataUpdates": len(plan.metadata_updates),
        "keyUpdates": len(plan.key_updates),
        "columnReviews": len(plan.column_reviews),
        "tableReviews": len(plan.table_reviews),
        **(extra or {}),
    }
    refusal = _stale_tables(client, namespace_id, plan)
    if refusal is None and plan.source_decision == "APPROVE":
        refusal = _unreviewed_source_tables(_list_tables(client, namespace_id, plan.source_id), plan)
    if refusal is not None:
        return {**_refused(tool_name, namespace_id, plan.source_id, refusal), **summary}
    if not apply:
        return {"dryRun": True, **summary}
    applied, error = _execute_review_plan(client, namespace_id, plan)
    if error is None:
        logger.info(
            "review_apply_finished",
            tool=tool_name,
            applied_count=len(applied),
            namespace_id=namespace_id,
            source_id=plan.source_id,
        )
        return {"dryRun": False, "applied": applied, **summary}
    # A half-applied review is a failure an operator must be able to alert on. The failing request itself is
    # logged by the client (method, route, status or error type); exception text is never logged.
    logger.warning(
        "review_apply_partial",
        tool=tool_name,
        applied_count=len(applied),
        namespace_id=namespace_id,
        source_id=plan.source_id,
    )
    return {"dryRun": False, "partial": True, "applied": applied, "error": error, **summary}


def build_table_review_tools(
    client: CoaApiClient, namespace_id: str, *, review_dir: str = DEFAULT_REVIEW_DIR
) -> list[AgentTool]:
    """The table-review tools, bound to one namespace, the caller's client and the review directory."""

    @tool
    def list_source_tables(
        source_id: str,
        max_results: int = 50,
        review_status: Literal["PENDING_REVIEW", "APPROVED", "REJECTED"] | None = None,
    ) -> dict[str, Any]:
        """List every table discovered for a source with its review status (read-only).

        Args:
            source_id: The source to list.
            max_results: Page size, 1-50. Every page is followed, so this is not a cap.
            review_status: Only tables in this status; omit for all.

        Returns:
            ``{tables: [...], count}``. A table has ``tableId``, ``name``, ``database``, ``reviewStatus`` and,
            in a re-scan review, ``pendingDeletion`` / ``added``. ``skippedAssets`` (COA could not load that
            many tables) or ``truncated`` means the list is partial: say so, and do not approve on it.
        """
        listing = _list_tables(
            client,
            namespace_id,
            source_id,
            page_size=clamp(max_results, 1, LIST_SOURCE_TABLES_MAX_RESULTS),
            review_status=review_status,
        )
        return {"tables": listing.tables, "count": len(listing.tables), **listing.note()}

    @tool
    def get_source_table(source_id: str, table_id: str) -> dict[str, Any]:
        """Get one table's columns, keys and business metadata (read-only).

        Args:
            source_id: The table's source.
            table_id: The table id (``database.table``) from ``list_source_tables``.
        """
        return client.get_source_table(namespace_id, source_id, table_id)

    @tool
    def review_table(source_id: str, table_id: str, decision: Literal["APPROVED", "REJECTED"]) -> dict[str, Any]:
        """Approve or reject ONE table. Approving cascades to its pending columns; rejecting rejects all of them.

        Use ``approve_source``/``reject_source`` to decide every table at once.

        Args:
            source_id: The table's source.
            table_id: The table to review.
            decision: ``"APPROVED"`` or ``"REJECTED"``.
        """
        request = build_model(ReviewSourceTableRequestContent, "review_table", decision=decision)
        return client.review_source_table(namespace_id, source_id, table_id, request)

    @tool
    def review_column(
        source_id: str, table_id: str, column_name: str, decision: Literal["APPROVED", "REJECTED"]
    ) -> dict[str, Any]:
        """Approve or reject ONE column.

        Args:
            source_id: The column's source.
            table_id: The column's table.
            column_name: The column to review.
            decision: ``"APPROVED"`` or ``"REJECTED"``.
        """
        request = build_model(ReviewSourceColumnRequestContent, "review_column", decision=decision)
        return client.review_source_column(namespace_id, source_id, table_id, column_name, request)

    @tool
    def update_table_keys(
        source_id: str,
        table_id: str,
        primary_key: list[str] | None = None,
        foreign_keys: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Set a table's primary and/or foreign keys as steward intent (``UpdateSourceTableKeys``).

        ``foreign_keys`` REPLACES the table's whole list, not one key: read the table with ``get_source_table``
        first and send every key to keep, or a key added since is lost. ``primary_key`` likewise replaces the
        primary key. ``None`` leaves that side alone; ``[]`` clears it. Neither changes the table's review status.

        Args:
            source_id: The table's source.
            table_id: The table (``database.table``).
            primary_key: Column names of the new primary key.
            foreign_keys: The table's full foreign key list. Each entry has ``column`` and ``targetTable``
                (required), and optionally ``targetColumn``, ``source``, ``reviewStatus``
                (``"APPROVED"``/``"REJECTED"``), ``targetDatasourceId`` and ``provenance``.

        Raises:
            ValueError: neither side was given, or an entry is malformed. Nothing is sent.
        """
        if primary_key is None and foreign_keys is None:
            raise ValueError("pass primary_key, foreign_keys or both; COA requires at least one")
        request = source_review.keys_request(primary_key, foreign_keys, "update_table_keys")
        return client.update_source_table_keys(namespace_id, source_id, table_id, request)

    @tool
    def update_table_metadata(source_id: str, table_id: str, overrides: dict[str, Any]) -> dict[str, Any]:
        """Edit ONE table's business metadata; only the fields given change, and the review status does not.

        Args:
            source_id: The table's source.
            table_id: The table (``database.table``).
            overrides: ``description`` (string) and/or ``synonyms``, ``glossaryTerms``, ``tags`` (string lists;
                ``[]`` clears).
        """
        request = UpdateSourceTableMetadataRequestContent(overrides=source_review.metadata_overrides(overrides))
        return client.update_source_table_metadata(namespace_id, source_id, table_id, request)

    @tool
    def update_column_metadata(
        source_id: str, table_id: str, column_name: str, overrides: dict[str, Any]
    ) -> dict[str, Any]:
        """Edit ONE column's business metadata, as ``update_table_metadata`` does for a table.

        Args:
            source_id: The column's source.
            table_id: The column's table.
            column_name: The column.
            overrides: As for ``update_table_metadata``.
        """
        if not isinstance(column_name, str) or not column_name.strip():
            raise ValueError("column_name must not be blank")
        request = UpdateSourceColumnMetadataRequestContent(overrides=source_review.metadata_overrides(overrides))
        return client.update_source_column_metadata(namespace_id, source_id, table_id, column_name, request)

    @tool
    def dump_source_review(source_id: str) -> dict[str, Any]:
        """Write every table, key and relationship of a source to its review file, for editing.

        Replaces the source's earlier review file, with any edits in it. The file's ``decisionLegend`` lists
        the decisions; all start at KEEP, which does nothing. Re-scan drift is in the file read-only: show
        the caller a table's ``pendingDeletion`` before they approve a re-scan, which deletes it.

        Args:
            source_id: The source to dump.

        Returns:
            ``{sourceId, reviewFile, tableCount, foreignKeyCount}``. ``skippedAssets`` or ``truncated`` means
            the file is partial, and ``apply_source_review`` refuses a ``sourceDecision`` APPROVE on it.
            ``{error: "invalid", errors}`` for a file that cannot be written or is over 20 MiB.
        """
        try:
            path = _review_file(review_dir, source_id)
        except ValueError as exc:
            return {"error": "invalid", "errors": [str(exc)]}
        listing = _list_tables(client, namespace_id, source_id)
        table_ids = [source_review.summary_table_id(s) for s in listing.tables]
        if None in table_ids:
            raise ValueError("a source table summary lacks a tableId and a usable database.name; cannot build its id")
        fetched = _fetch_tables_concurrently(client, namespace_id, source_id, [str(t) for t in table_ids])
        doc = source_review.build_review_document(
            namespace_id=namespace_id,
            source_id=source_id,
            source_name=f"source {source_id}",
            tables=[t for t in fetched if t is not None],
        )
        try:
            _write_review(path, doc)
        except ValueError as exc:
            return {"error": "invalid", "errors": [str(exc)]}
        return {
            "sourceId": source_id,
            "reviewFile": path,
            "tableCount": len(doc["tables"]),
            "foreignKeyCount": sum(len(t["foreignKeys"]) for t in doc["tables"]),
            **listing.note(),
        }

    @tool
    def apply_source_review(source_id: str, apply: bool = False) -> dict[str, Any]:
        """Apply the edited review file of a source: validate all of it, then write to COA.

        The whole file is validated first and every problem is reported, with no COA call, so a dry run
        (``apply=False``, the default) shows exactly what ``apply=True`` will do. Execution is not
        transactional: if a write fails, ``partial`` and the ``applied`` edits are returned, and nothing is
        rolled back. A ``sourceDecision`` of APPROVE or REJECT approves or rejects the whole source, last.

        Args:
            source_id: The source whose review file to apply.
            apply: ``False`` (default) for a dry run, ``True`` to write.

        Returns:
            ``{dryRun, sourceId, sourceDecision, plan, metadataUpdates, keyUpdates, columnReviews,
            tableReviews}``, plus ``applied`` on a real apply. Otherwise ``partial`` and ``error`` (a write
            failed), or ``{error, errors}`` where ``error`` is ``not_found`` (no file), ``invalid``,
            ``mismatch`` (another source, namespace or table), ``stale`` (COA's table differs from the file: dump
            again) or ``incomplete`` (APPROVE the file does not cover). Those write nothing.
        """
        try:
            path = _review_file(review_dir, source_id)
        except ValueError as exc:
            return _refused("apply_source_review", namespace_id, source_id, {"error": "invalid", "errors": [str(exc)]})
        plan = _load_plan(path, namespace_id, source_id)
        if isinstance(plan, dict):
            return _refused("apply_source_review", namespace_id, source_id, plan)
        return _run_review_apply(
            client,
            namespace_id,
            plan,
            apply=apply,
            tool_name="apply_source_review",
            extra={"sourceDecision": plan.source_decision or "KEEP"},
        )

    @tool
    def dump_table_review(source_id: str, table_name: str) -> dict[str, Any]:
        """Write ONE table to its own review file, to edit it without the rest of the source.

        As ``dump_source_review``, for one table. The file has no ``sourceDecision``: it can never approve or
        reject the whole source.

        Args:
            source_id: The table's source.
            table_name: A bare name (``orders``) or ``database.table`` when the bare name is in several databases.

        Returns:
            ``{sourceId, tableName, tableId, reviewFile, foreignKeyCount}``, plus ``skippedAssets`` or
            ``truncated`` when the listing is partial. ``{error, errors}`` where ``error`` is ``not_found``,
            ``ambiguous`` (the errors list the qualified names), ``incomplete`` (not found, but COA's listing
            is partial so it may exist) or ``invalid`` (file cannot be written).
        """
        listing = _list_tables(client, namespace_id, source_id)
        try:
            table_id = source_review.resolve_table_id(listing.tables, table_name)
        except source_review.TableNameResolutionError as exc:
            if exc.kind == "not_found" and listing.partial:
                reason = f"{table_name!r} is not in COA's listing, but {listing.reason()}, so it may exist"
                return {"error": "incomplete", "errors": [reason]}
            return {"error": exc.kind, "errors": [str(exc)]}
        try:
            path = _review_file(review_dir, source_id, table_id)
        except ValueError as exc:
            return {"error": "invalid", "errors": [str(exc)]}
        table = client.get_source_table(namespace_id, source_id, table_id)
        known = {n for s in listing.tables for n in (s.get("name"), source_review.summary_table_id(s)) if n}
        doc = source_review.build_table_review_document(
            namespace_id=namespace_id,
            source_id=source_id,
            source_name=f"source {source_id}",
            table=table,
            source_table_names=known,
        )
        try:
            _write_review(path, doc)
        except ValueError as exc:
            return {"error": "invalid", "errors": [str(exc)]}
        return {
            "sourceId": source_id,
            "tableName": doc["tables"][0].get("name"),
            "tableId": table_id,
            "reviewFile": path,
            "foreignKeyCount": len(doc["tables"][0]["foreignKeys"]),
            **listing.note(),
        }

    @tool
    def apply_table_review(source_id: str, table_id: str, apply: bool = False) -> dict[str, Any]:
        """Apply the edited review file of ONE table, as ``apply_source_review`` does for a source.

        Same checks, dry run and replies. It edits and approves or rejects that table only.

        Args:
            source_id: The table's source.
            table_id: The ``tableId`` that ``dump_table_review`` returned.
            apply: ``False`` (default) for a dry run, ``True`` to write.
        """
        try:
            path = _review_file(review_dir, source_id, table_id)
        except ValueError as exc:
            return _refused("apply_table_review", namespace_id, source_id, {"error": "invalid", "errors": [str(exc)]})
        plan = _load_plan(path, namespace_id, source_id, table_id=table_id)
        if isinstance(plan, dict):
            return _refused("apply_table_review", namespace_id, source_id, plan)
        return _run_review_apply(client, namespace_id, plan, apply=apply, tool_name="apply_table_review")

    return [
        list_source_tables,
        get_source_table,
        review_table,
        review_column,
        update_table_keys,
        update_table_metadata,
        update_column_metadata,
        dump_source_review,
        apply_source_review,
        dump_table_review,
        apply_table_review,
    ]


# Tools that change COA state: they need the caller's confirmation (see intervention.py).
MUTATING_TOOL_NAMES = frozenset(
    {
        "review_table",
        "review_column",
        "update_table_keys",
        "update_table_metadata",
        "update_column_metadata",
        "apply_source_review",
        "apply_table_review",
    }
)
