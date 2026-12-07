# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pure logic for the review file: build it from COA's tables, and turn an edited one into a plan.

No I/O: ``tools/table_review.py`` reads COA and the file. The file is JSON. A whole-source file has a
``sourceDecision``; a one-table file has ``singleTable`` and no ``sourceDecision``. Each table carries a
``tableDecision``, business ``metadata`` (diffed against a frozen ``metadataBaseline``), a ``primaryKey``
and per-column and per-foreign-key decisions. The ``decisionLegend`` in the file lists the tokens.

Applying is all-or-nothing in its checks: the whole file is validated, and every problem is reported, before
the first COA call. The plan then runs finest first: column metadata, table metadata, keys, column reviews,
table reviews, and the whole-source decision last. ``ReviewPlan.operations`` is the one place that order lives.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict

from coa_control_plane_server.models.foreign_key_input import ForeignKeyInput
from coa_control_plane_server.models.metadata_overrides import MetadataOverrides
from coa_control_plane_server.models.primary_key_input import PrimaryKeyInput
from coa_control_plane_server.models.review_decision import ReviewDecision
from coa_control_plane_server.models.review_status import ReviewStatus
from coa_control_plane_server.models.update_source_table_keys_request_content import (
    UpdateSourceTableKeysRequestContent,
)

from coa_workflow_agents.tools._shared import as_list, build_model

_REVIEW_DECISIONS = frozenset({"KEEP", "APPROVE", "REJECT"})  # source, table and column
_FK_DECISIONS = frozenset({"KEEP", "APPROVE", "DELETE", "REPOINT", "ADD"})  # ADD appends a new key
_DECISION_TO_REVIEW = {"APPROVE": ReviewDecision.APPROVED, "REJECT": ReviewDecision.REJECTED}
# The steward-editable business metadata (MetadataOverrides); everything else COA reports is read-only context.
_METADATA_FIELDS = ("description", "synonyms", "glossaryTerms", "tags")
# COA's limits on a table id and a column name; a longer one is a 400 in the middle of an apply.
MAX_TABLE_ID_CHARS = 512
MAX_COLUMN_NAME_CHARS = 256

_DECISION_LEGEND = {
    "sourceDecision": (
        "KEEP (do nothing) | APPROVE (bulk-approve the whole source; only valid when no table is left KEEP and "
        "the file lists every table of the source) | REJECT (bulk-reject). Applied last."
    ),
    "tableDecision": "KEEP (leave reviewStatus as is) | APPROVE | REJECT",
    "columnDecision": "per column 'decision': KEEP | APPROVE | REJECT",
    "metadata": (
        "table and column 'metadata' {description, synonyms, glossaryTerms, tags}: edit a field to override it. "
        "Only fields that differ from the frozen 'metadataBaseline' are sent; do not edit the baseline. "
        "synonyms, glossaryTerms and tags are lists; [] clears a field."
    ),
    "primaryKey": (
        "per table 'primaryKey' {columns, decision}: KEEP | SET (apply 'columns' as the primary key). "
        "'baseline' is the dumped key, used to detect a change in COA since the dump."
    ),
    "rescan": (
        "read-only during a re-scan review: table 'pendingDeletion' (the re-scan no longer found it; approving "
        "deletes it unless kept with keep_rescan_removal), 'added', 'rescanDiff'; column 'pendingDeletion' and "
        "'rescanChange'. Editing them does nothing."
    ),
    "fkDecision": (
        "KEEP | APPROVE | DELETE | REPOINT (set repointTarget to 'table.column'; a database.table.column target "
        "is split at its last dot) | ADD (append an object with decision=ADD, column, targetTable, targetColumn)."
    ),
}


class ReviewForeignKey(TypedDict):
    """One foreign key in a review document (editable ``decision``/``repointTarget``)."""

    column: str | None
    targetTable: str | None
    targetColumn: str | None
    source: str | None
    confidence: Any
    reviewStatus: str | None
    flags: list[str]
    decision: str
    repointTarget: str | None


class ReviewColumn(TypedDict):
    """One column: read-only context plus an editable decision and metadata."""

    name: str | None
    dataType: str | None
    nullable: bool | None
    isPartitionKey: bool | None
    reviewStatus: str | None
    pendingDeletion: bool
    rescanChange: dict[str, Any] | None
    decision: str
    metadata: dict[str, Any]
    metadataBaseline: dict[str, Any]


class ReviewPrimaryKey(TypedDict):
    """A table's primary key: the editable columns and decision, and the dumped columns."""

    columns: list[str] | None
    baseline: list[str] | None
    decision: str


class ReviewTable(TypedDict):
    """One table in a review document."""

    name: str | None
    tableId: str | None
    reviewStatus: str | None
    pendingDeletion: bool
    added: bool
    rescanDiff: dict[str, Any] | None
    tableDecision: str
    metadata: dict[str, Any]
    metadataBaseline: dict[str, Any]
    primaryKey: ReviewPrimaryKey
    columns: list[ReviewColumn]
    foreignKeys: list[ReviewForeignKey]


class ReviewDocument(TypedDict, total=False):
    """A review document. ``sourceDecision`` is absent from a one-table document, which has ``singleTable``."""

    generatedAt: str
    namespaceId: str
    sourceId: str
    sourceName: str
    sourceDecision: str
    singleTable: bool
    decisionLegend: dict[str, str]
    tables: list[ReviewTable]


class ReviewValidationError(Exception):
    """A review document is invalid. ``errors`` holds every problem found, not just the first."""

    def __init__(self, errors: list[str]) -> None:
        """Keep every problem and build one message from them."""
        self.errors = errors
        super().__init__("Review document is invalid:\n  - " + "\n  - ".join(errors))


@dataclass
class TableKeyUpdate:
    """One UpdateSourceTableKeys call. ``None`` leaves that side of the table's keys unchanged."""

    table_id: str
    table_name: str
    foreign_keys: list[dict[str, Any]] | None = None
    primary_key: list[str] | None = None
    # The foreign keys as dumped. COA replaces the whole list, so apply refuses a table whose keys differ.
    dumped_foreign_keys: list[tuple[str, str, str]] | None = None


@dataclass
class TableReview:
    """One ReviewSourceTable call."""

    table_id: str
    table_name: str
    decision: ReviewDecision


@dataclass
class ColumnReview:
    """One ReviewSourceColumn call."""

    table_id: str
    table_name: str
    column_name: str
    decision: ReviewDecision


@dataclass
class MetadataUpdate:
    """One UpdateSource{Table,Column}Metadata call; ``column_name`` is None for a table's metadata."""

    table_id: str
    table_name: str
    overrides: dict[str, Any]
    column_name: str | None = None


@dataclass
class DumpedTable:
    """What the file records of a table as dumped; ``None`` where the file does not say (a hand-written one)."""

    review_status: str | None = None
    columns: frozenset[str] | None = None
    primary_key: tuple[str, ...] | None = None


@dataclass(frozen=True)
class PlannedOp:
    """One COA call of a plan, in apply order: what to call, what to report, and what to say in a dry run."""

    kind: Literal["column_metadata", "table_metadata", "keys", "column_review", "table_review", "source"]
    label: str  # the entry in apply's ``applied`` list
    text: str  # the line in a dry run
    item: Any  # the planned MetadataUpdate, TableKeyUpdate, ColumnReview, TableReview or "APPROVE"/"REJECT"
    table_id: str = ""  # empty for the whole-source decision
    column_name: str = ""  # empty unless the call is about a column


def _plain(value: Any) -> str:
    """A database name as one line of plain text for a dry run: no line breaks, no invisible characters."""
    return "".join(ch for ch in " ".join(str(value).split()) if unicodedata.category(ch) not in ("Cf", "Cc"))


@dataclass
class ReviewPlan:
    """The validated COA operations a review document implies. A table or column left KEEP adds nothing."""

    source_id: str
    namespace_id: str
    key_updates: list[TableKeyUpdate] = field(default_factory=list)
    metadata_updates: list[MetadataUpdate] = field(default_factory=list)
    column_reviews: list[ColumnReview] = field(default_factory=list)
    table_reviews: list[TableReview] = field(default_factory=list)
    source_decision: Literal["APPROVE", "REJECT"] | None = None
    dumped: dict[str, DumpedTable] = field(default_factory=dict)  # by table id

    def is_empty(self) -> bool:
        """True when the plan would make no COA calls."""
        return not self.operations()

    def operations(self) -> list[PlannedOp]:
        """Every COA call of the plan, finest first: the one definition of the apply order."""
        ops: list[PlannedOp] = []
        for mu in self.metadata_updates:
            if mu.column_name is not None:
                where = f"{mu.table_name}.{mu.column_name}"
                text = f"UpdateSourceColumnMetadata {_plain(where)}: {', '.join(sorted(mu.overrides))}"
                ops.append(PlannedOp("column_metadata", f"meta:col={where}", text, mu, mu.table_id, mu.column_name))
        for mu in self.metadata_updates:
            if mu.column_name is None:
                text = f"UpdateSourceTableMetadata {_plain(mu.table_name)}: {', '.join(sorted(mu.overrides))}"
                ops.append(PlannedOp("table_metadata", f"meta:table={mu.table_name}", text, mu, mu.table_id))
        for ku in self.key_updates:
            parts: list[str] = []
            if ku.primary_key is not None:
                parts.append(f"primaryKey={_plain(ku.primary_key)}")
            if ku.foreign_keys is not None:
                described = ", ".join(
                    _plain(f"{fk['column']}->{fk.get('targetTable')}.{fk.get('targetColumn', '?')}")
                    for fk in ku.foreign_keys
                )
                parts.append(f"foreignKeys=[{described or '(cleared)'}]")
            text = f"UpdateSourceTableKeys {_plain(ku.table_name)}: {'; '.join(parts)}"
            ops.append(PlannedOp("keys", f"keys:{ku.table_name}", text, ku, ku.table_id))
        for cr in self.column_reviews:
            where = f"{cr.table_name}.{cr.column_name}"
            text = f"ReviewSourceColumn {_plain(where)} -> {cr.decision.value}"
            ops.append(
                PlannedOp(
                    "column_review", f"review:col={where}={cr.decision.value}", text, cr, cr.table_id, cr.column_name
                )
            )
        for tr in self.table_reviews:
            text = f"ReviewSourceTable {_plain(tr.table_name)} -> {tr.decision.value}"
            ops.append(PlannedOp("table_review", f"review:{tr.table_name}={tr.decision.value}", text, tr, tr.table_id))
        if self.source_decision == "APPROVE":
            text = f"ApproveSource {self.source_id} (bulk approve, fire-and-return)"
            ops.append(PlannedOp("source", "source=APPROVE", text, "APPROVE"))
        elif self.source_decision == "REJECT":
            text = f"RejectSource {self.source_id} (bulk reject, fire-and-return)"
            ops.append(PlannedOp("source", "source=REJECT", text, "REJECT"))
        return ops

    def touched_table_ids(self) -> list[str]:
        """The ids of the tables the plan writes to, once each, in apply order."""
        return list(dict.fromkeys(op.table_id for op in self.operations() if op.table_id))


def describe_plan(plan: ReviewPlan) -> str:
    """The dry-run text: one line per COA call, in apply order."""
    if plan.is_empty():
        return "No changes: every table, column, key and metadata field is KEEP."
    header = f"Plan for source {_plain(plan.source_id)} (namespace {_plain(plan.namespace_id)}):"
    return "\n".join([header, *(f"  {op.text}" for op in plan.operations())])


def metadata_overrides(overrides: Any) -> MetadataOverrides:
    """``overrides`` as the generated MetadataOverrides: non-empty, known fields only, lists of strings."""
    if not isinstance(overrides, dict) or not overrides:
        raise ValueError("overrides must be a non-empty object with description, synonyms, glossaryTerms and/or tags")
    return build_model(MetadataOverrides, "overrides", **overrides)


def keys_request(
    primary_key: list[str] | None, foreign_keys: list[dict[str, Any]] | None, label: str
) -> UpdateSourceTableKeysRequestContent:
    """An UpdateSourceTableKeys body: only the sides given (``[]`` clears one)."""
    fields: dict[str, Any] = {}
    if primary_key is not None:
        fields["primary_key"] = build_model(PrimaryKeyInput, f"{label} primary_key", columns=primary_key)
    if foreign_keys is not None:
        fields["foreign_keys"] = [
            build_model(ForeignKeyInput, f"{label} foreign_keys[{i}]", **fk) for i, fk in enumerate(foreign_keys)
        ]
    return build_model(UpdateSourceTableKeysRequestContent, f"{label} keys", **fields)


def _current_metadata(obj: dict[str, Any]) -> dict[str, Any]:
    """The business metadata of a COA table or column, so the file starts from the current values."""
    bm = obj.get("businessMetadata") or {}
    return {f: bm.get(f) for f in _METADATA_FIELDS}


def pk_columns(pk: Any) -> list[str] | None:
    """The column-name list of COA's primaryKey structure, or None."""
    cols = pk.get("columns") if isinstance(pk, dict) else None
    return cols if isinstance(cols, list) else None


def _build_foreign_keys(t: dict[str, Any], names: set[str]) -> list[ReviewForeignKey]:
    """The table's foreign keys, flagging a self link and a target outside the source."""
    own = {t.get("name"), t.get("tableId")} - {None}
    keys: list[ReviewForeignKey] = []
    for fk in as_list(t.get("foreignKeys")):
        target = fk.get("targetTable")
        flags = ["SELF_LINK"] if target in own else [] if target in names else ["TARGET_NOT_IN_SOURCE"]
        keys.append(
            {
                "column": fk.get("column"),
                "targetTable": target,
                "targetColumn": fk.get("targetColumn"),
                "source": fk.get("source"),
                "confidence": fk.get("confidence"),
                "reviewStatus": fk.get("reviewStatus"),
                "flags": flags,
                "decision": "KEEP",
                "repointTarget": None,
            }
        )
    return keys


def _build_columns(t: dict[str, Any], rescan_diff: dict[str, Any] | None) -> list[ReviewColumn]:
    """The table's columns with their current metadata, re-scan drift and an inert decision."""
    changes = {ch.get("name"): ch for ch in as_list((rescan_diff or {}).get("columns")) if isinstance(ch, dict)}
    columns: list[ReviewColumn] = []
    for c in as_list(t.get("columns")):
        meta = _current_metadata(c)
        columns.append(
            {
                "name": c.get("name"),
                "dataType": c.get("dataType") or c.get("type"),
                "nullable": c.get("nullable"),
                "isPartitionKey": c.get("isPartitionKey"),
                "reviewStatus": c.get("reviewStatus") or (c.get("businessMetadata") or {}).get("reviewStatus"),
                "pendingDeletion": bool(c.get("pendingDeletion")),
                "rescanChange": changes.get(c.get("name")),
                "decision": "KEEP",
                "metadata": meta,
                "metadataBaseline": dict(meta),
            }
        )
    return columns


def build_review_document(
    *,
    namespace_id: str,
    source_id: str,
    source_name: str,
    tables: list[dict[str, Any]],
    source_table_names: Collection[str] | None = None,
) -> ReviewDocument:
    """Turn GetSourceTable responses into the review document, every decision at its inert KEEP.

    Editable fields start at COA's current values, with a frozen baseline beside the metadata and the primary
    key so apply can tell what was edited and what changed in COA since. ``source_table_names`` names every
    table of the source (names and ids), for a document that holds only some of them.
    """
    names: set[str] = set(source_table_names or ())
    for t in tables:
        names |= {n for n in (t.get("name"), t.get("tableId")) if n}
    doc_tables: list[ReviewTable] = []
    for t in sorted(tables, key=lambda x: str(x.get("name"))):
        rescan_diff = t.get("rescanDiff") if isinstance(t.get("rescanDiff"), dict) else None
        meta = _current_metadata(t)
        pk_cols = pk_columns(t.get("primaryKey"))
        doc_tables.append(
            {
                "name": t.get("name"),
                "tableId": t.get("tableId"),
                "reviewStatus": t.get("reviewStatus"),
                "pendingDeletion": bool(t.get("pendingDeletion")),
                "added": bool(t.get("added")),
                "rescanDiff": rescan_diff,
                "tableDecision": "KEEP",
                "metadata": meta,
                "metadataBaseline": dict(meta),
                "primaryKey": {
                    "columns": pk_cols,
                    "baseline": list(pk_cols or []),  # [] for a table with no key, so a key added later shows up
                    "decision": "KEEP",
                },
                "columns": _build_columns(t, rescan_diff),
                "foreignKeys": _build_foreign_keys(t, names),
            }
        )
    return {
        "generatedAt": datetime.now(UTC).isoformat(),
        "namespaceId": namespace_id,
        "sourceId": source_id,
        "sourceName": source_name,
        "sourceDecision": "KEEP",
        "decisionLegend": dict(_DECISION_LEGEND),
        "tables": doc_tables,
    }


def is_single_table(doc: Mapping[str, Any]) -> bool:
    """True for a document written by ``build_table_review_document``."""
    return doc.get("singleTable") is True


def build_table_review_document(
    *,
    namespace_id: str,
    source_id: str,
    source_name: str,
    table: dict[str, Any],
    source_table_names: Collection[str] | None = None,
) -> ReviewDocument:
    """A review document for ONE table: no ``sourceDecision``, and ``singleTable`` set so apply enforces that.

    Everything else (table and column decisions, key edits, metadata) stays editable.
    """
    doc = build_review_document(
        namespace_id=namespace_id,
        source_id=source_id,
        source_name=source_name,
        tables=[table],
        source_table_names=source_table_names,
    )
    doc.pop("sourceDecision", None)
    doc["decisionLegend"] = {k: v for k, v in _DECISION_LEGEND.items() if k != "sourceDecision"}
    doc["singleTable"] = True
    return doc


class TableNameResolutionError(Exception):
    """A table name matched no table (``not_found``) or more than one (``ambiguous``).

    ``kind`` carries which, so a caller never parses the message.
    """

    def __init__(self, message: str, *, kind: Literal["not_found", "ambiguous"]) -> None:
        """Keep the human-readable message and the structured ``kind``."""
        super().__init__(message)
        self.kind = kind


def _summary_qualified(summary: dict[str, Any]) -> str | None:
    """The ``database.name`` composite for a summary, or None if either part is absent."""
    database, name = summary.get("database"), summary.get("name")
    return f"{database}.{name}" if database and name else None


def summary_table_id(summary: dict[str, Any]) -> str | None:
    """The table id for a summary: its own ``tableId``, else the ``database.name`` composite."""
    return summary.get("tableId") or _summary_qualified(summary)


def resolve_table_id(summaries: list[dict[str, Any]], requested: str) -> str:
    """Resolve a bare (``orders``) or qualified (``sales.orders``) table name, or an id, to exactly one table id.

    Raises:
        TableNameResolutionError: nothing matched (the message lists the available names), or a bare name
            matched tables in more than one database (it lists the qualified options).
    """
    requested = requested.strip()
    qualified = [s for s in summaries if _summary_qualified(s) == requested or s.get("tableId") == requested]
    if qualified:
        return str(summary_table_id(qualified[0]))
    bare = [s for s in summaries if s.get("name") == requested]
    if not bare:
        available = sorted({n for s in summaries if (n := _summary_qualified(s) or s.get("name")) is not None})
        raise TableNameResolutionError(
            f"no table named {requested!r} in this source. Available tables: {available}", kind="not_found"
        )
    if len(bare) > 1:
        options = sorted({q for s in bare if (q := _summary_qualified(s)) is not None})
        raise TableNameResolutionError(
            f"table name {requested!r} is ambiguous: it exists in multiple databases. "
            f"Specify a qualified 'database.table' name, one of: {options}",
            kind="ambiguous",
        )
    table_id = summary_table_id(bare[0])
    if table_id is None:
        raise TableNameResolutionError(
            f"table {requested!r} matched but has neither a tableId nor a database.name composite", kind="not_found"
        )
    return str(table_id)


def load_review_document(text: str) -> dict[str, Any]:
    """Parse the review JSON text, raising ``ReviewValidationError`` on bad JSON."""
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ReviewValidationError([f"not valid JSON: {exc}"]) from exc
    except RecursionError as exc:
        raise ReviewValidationError(["not valid JSON: nested too deeply"]) from exc
    if not isinstance(doc, dict):
        raise ReviewValidationError(["top-level JSON must be an object"])
    return doc


def fk_identities(fks: Any) -> list[tuple[str, str, str]]:
    """Sorted ``(column, targetTable, targetColumn)`` of each foreign key, the key COA matches rows on."""
    return sorted(
        (str(fk.get("column")), str(fk.get("targetTable")), str(fk.get("targetColumn") or ""))
        for fk in as_list(fks)
        if isinstance(fk, dict)
    )


def _fk_to_input(fk: dict[str, Any], *, repoint: tuple[str, str] | None = None) -> dict[str, Any]:
    """A ForeignKeyInput dict from a review foreign key.

    A KEEP key is re-sent without a verdict so the table's other keys are not dropped; APPROVE stamps
    APPROVED; REPOINT changes the target and marks it steward-specified; ADD builds a steward key. The dumped
    reviewStatus is never echoed: COA keeps an unchanged row's stored status, and echoing would revert a verdict
    another reviewer gave since the dump.
    """
    out: dict[str, Any] = {"column": fk["column"], "targetTable": fk["targetTable"]}
    if fk.get("targetColumn"):
        out["targetColumn"] = fk["targetColumn"]
    if fk.get("source"):
        out["source"] = fk["source"]
    decision = fk.get("decision", "KEEP")
    if decision == "APPROVE":
        out["reviewStatus"] = ReviewStatus.APPROVED.value
    elif decision == "REPOINT" and repoint is not None:
        out["targetTable"], out["targetColumn"] = repoint
        out["source"] = "STEWARD_SPECIFIED"
    elif decision == "ADD":
        out["source"] = "STEWARD_SPECIFIED"
    return out


def _is_token(value: Any, allowed: frozenset[str]) -> bool:
    """``value`` is one of the ``allowed`` tokens; a hand-edited list or number is not."""
    return isinstance(value, str) and value in allowed


def _strings_or_absent(obj: Mapping[str, Any], *keys: str) -> bool:
    """Each of ``keys`` is absent or a string: a hand-edited list or object cannot name a table or column."""
    return all(obj.get(k) is None or isinstance(obj[k], str) for k in keys)


def _overrides_from(meta: Any, where: str, errors: list[str], baseline: Any) -> dict[str, Any]:
    """The metadata fields the steward changed: those that are set and differ from the frozen ``baseline``.

    An unedited dump therefore sends nothing, so AI-inferred metadata is not re-stamped as steward-edited. A
    file without a baseline treats every set field as an override. The generated model checks the types of
    every set field, whether or not it changed.
    """
    if meta is not None and not isinstance(meta, dict):
        errors.append(f"{where} must be an object, got {type(meta).__name__}")
    if not isinstance(meta, dict):
        return {}
    present = {f: meta[f] for f in _METADATA_FIELDS if meta.get(f) is not None}
    if not present:
        return {}
    try:
        build_model(MetadataOverrides, where, **present)
    except ValueError as exc:
        errors.append(str(exc))
        return {}
    base = baseline if isinstance(baseline, dict) else {}
    return {f: v for f, v in present.items() if v != base.get(f)}


@dataclass
class _Context:
    """What the table checks share: the plan being built, the errors found and the names a key may point at."""

    plan: ReviewPlan
    errors: list[str]
    names: set[str]
    single_table: bool
    seen_table_ids: set[str] = field(default_factory=set)
    any_table_kept: bool = False


def _dumped_table(t: dict[str, Any]) -> DumpedTable:
    """What the file records of a table as dumped."""
    status = t.get("reviewStatus")
    columns = frozenset(
        c["name"] for c in as_list(t.get("columns")) if isinstance(c, dict) and isinstance(c.get("name"), str)
    )
    pk = t.get("primaryKey")
    baseline = pk.get("baseline") if isinstance(pk, dict) else None
    return DumpedTable(
        review_status=status if isinstance(status, str) else None,
        columns=columns or None,
        primary_key=tuple(baseline)
        if isinstance(baseline, list) and all(isinstance(c, str) for c in baseline)
        else None,
    )


def plan_from_document(doc: dict[str, Any]) -> ReviewPlan:
    """Validate a review document and produce the plan, or raise ``ReviewValidationError`` with every problem.

    The checks: ids present and strings; every decision a known token; each table, column and key shaped as
    COA's generated models require; a key target that exists in the source (a one-table file leaves that to
    COA); no edit to a table or column the file records as REJECTED, which COA refuses; a whole-source APPROVE
    only when no table is left KEEP.
    """
    errors: list[str] = []
    source_id, namespace_id = doc.get("sourceId"), doc.get("namespaceId")
    if not source_id:
        errors.append("missing sourceId")
    if not namespace_id:
        errors.append("missing namespaceId")
    if not _strings_or_absent(doc, "sourceId", "namespaceId"):
        errors.append("sourceId and namespaceId must be strings")
    tables = doc.get("tables")
    if not isinstance(tables, list):
        raise ReviewValidationError([*errors, "missing or non-list 'tables'"])
    single_table = is_single_table(doc)
    if single_table:
        if len(tables) != 1:
            errors.append(f"single-table review file must contain exactly one table, found {len(tables)}")
        if doc.get("sourceDecision", "KEEP") != "KEEP":
            errors.append(
                f"single-table review file must not carry a sourceDecision (found {doc['sourceDecision']!r}); "
                "a one-table file cannot approve or reject the whole source"
            )
    if errors:
        raise ReviewValidationError(errors)

    names = {n for t in tables if isinstance(t, dict) for n in (t.get("name"), t.get("tableId")) if isinstance(n, str)}
    ctx = _Context(ReviewPlan(str(source_id), str(namespace_id)), errors, names, single_table)
    for table in tables:
        _plan_table(table, ctx)
    _plan_source_decision(doc, ctx)
    if errors:
        raise ReviewValidationError(errors)
    return ctx.plan


def _plan_table(t: Any, ctx: _Context) -> None:
    """Plan one table: its decision, metadata, primary key, columns and foreign keys."""
    errors, plan = ctx.errors, ctx.plan
    if not isinstance(t, dict):
        errors.append("a table entry is not an object")
        return
    name, tid = t.get("name"), t.get("tableId")
    where = f"table {name!r}"
    if not _strings_or_absent(t, "name", "tableId"):
        errors.append(f"{where}: name and tableId must be strings")
        return
    if tid:
        if len(tid) > MAX_TABLE_ID_CHARS:
            errors.append(f"{where}: tableId is longer than COA accepts ({MAX_TABLE_ID_CHARS} characters)")
        if tid in ctx.seen_table_ids:
            errors.append(f"{where}: tableId {tid!r} appears more than once")
        ctx.seen_table_ids.add(tid)
        plan.dumped[tid] = _dumped_table(t)

    decision = t.get("tableDecision", "KEEP")
    if not _is_token(decision, _REVIEW_DECISIONS):
        errors.append(f"{where}: invalid tableDecision {decision!r} (allowed: {sorted(_REVIEW_DECISIONS)})")
    elif decision == "KEEP":
        ctx.any_table_kept = True
    elif not tid:
        errors.append(f"{where}: tableDecision {decision} but no tableId")
    else:
        plan.table_reviews.append(TableReview(tid, str(name), _DECISION_TO_REVIEW[decision]))

    edits = 0  # edits COA refuses on a REJECTED table: metadata and keys
    table_overrides = _overrides_from(t.get("metadata"), f"{where} metadata", errors, t.get("metadataBaseline"))
    if table_overrides:
        edits += 1
        if tid:
            plan.metadata_updates.append(MetadataUpdate(tid, str(name), table_overrides))
        else:
            errors.append(f"{where}: metadata override but no tableId")
    pk_columns = _plan_primary_key(t, where, errors)
    edits += _plan_columns(t, ctx, where, decision)
    keys = _plan_foreign_keys(t, ctx, where)
    if keys is None:
        return
    new_foreign_keys, fk_changed = keys
    if fk_changed or pk_columns is not None:
        edits += 1
        if tid:
            dumped = [
                fk for fk in as_list(t.get("foreignKeys")) if isinstance(fk, dict) and fk.get("decision") != "ADD"
            ]
            plan.key_updates.append(
                TableKeyUpdate(
                    table_id=tid,
                    table_name=str(name),
                    foreign_keys=new_foreign_keys if fk_changed else None,
                    primary_key=pk_columns,
                    dumped_foreign_keys=fk_identities(dumped) if fk_changed else None,
                )
            )
        else:
            errors.append(f"{where}: key changes (PK or FK) but no tableId")
    if t.get("reviewStatus") == "REJECTED" and edits:
        errors.append(f"{where}: it is REJECTED, and COA refuses metadata and key edits to a rejected table")


def _plan_primary_key(t: dict[str, Any], where: str, errors: list[str]) -> list[str] | None:
    """The new primary key columns when the file sets them, else None."""
    pk = t.get("primaryKey")
    if pk is None:
        return None
    if not isinstance(pk, dict):
        errors.append(f"{where}: primaryKey must be an object with 'columns' and 'decision'")
        return None
    decision = pk.get("decision", "KEEP")
    if decision not in ("KEEP", "SET"):
        errors.append(f"{where}: invalid primaryKey.decision {decision!r} (allowed: ['KEEP', 'SET'])")
        return None
    if decision == "KEEP":
        return None
    try:
        build_model(PrimaryKeyInput, f"{where} primaryKey", columns=pk.get("columns"))
    except ValueError as exc:
        errors.append(str(exc))
        return None
    return list(pk["columns"])


def _plan_columns(t: dict[str, Any], ctx: _Context, where: str, table_decision: Any) -> int:
    """Plan the column reviews and column metadata edits. Returns how many metadata edits there are."""
    errors, plan = ctx.errors, ctx.plan
    tid, tname = t.get("tableId"), str(t.get("name"))
    columns = t.get("columns", [])
    if columns and not isinstance(columns, list):
        errors.append(f"{where}: columns is not a list")
        return 0
    edits, seen = 0, set()
    for col in columns or []:
        if not isinstance(col, dict):
            errors.append(f"{where}: a column entry is not an object")
            continue
        cname = col.get("name")
        cwhere = f"{where} column {cname!r}"
        if not _strings_or_absent(col, "name"):
            errors.append(f"{cwhere}: name must be a string")
            continue
        if cname:
            if len(cname) > MAX_COLUMN_NAME_CHARS:
                errors.append(f"{cwhere}: name is longer than COA accepts ({MAX_COLUMN_NAME_CHARS} characters)")
            if cname in seen:
                errors.append(f"{cwhere}: appears more than once")
            seen.add(cname)
        decision = col.get("decision", "KEEP")
        if not _is_token(decision, _REVIEW_DECISIONS):
            errors.append(f"{cwhere}: invalid decision {decision!r} (allowed: {sorted(_REVIEW_DECISIONS)})")
        elif decision in _DECISION_TO_REVIEW:
            if not tid or not cname:
                errors.append(f"{cwhere}: decision {decision} but missing tableId or column name")
            elif decision == "APPROVE" and table_decision == "REJECT":
                errors.append(f"{cwhere}: cannot approve a column of a table the file rejects")
            else:
                plan.column_reviews.append(ColumnReview(tid, tname, cname, _DECISION_TO_REVIEW[decision]))
        overrides = _overrides_from(col.get("metadata"), f"{cwhere} metadata", errors, col.get("metadataBaseline"))
        if not overrides:
            continue
        if not tid or not cname:
            errors.append(f"{cwhere}: metadata override but missing tableId or column name")
            continue
        edits += 1
        plan.metadata_updates.append(MetadataUpdate(tid, tname, overrides, column_name=cname))
        if col.get("reviewStatus") == "REJECTED":
            errors.append(f"{cwhere}: it is REJECTED, and COA refuses metadata edits to a rejected column")
    return edits


def _plan_foreign_keys(t: dict[str, Any], ctx: _Context, where: str) -> tuple[list[dict[str, Any]], bool] | None:
    """The table's new foreign key list and whether the file changes it; None when the keys are malformed."""
    errors = ctx.errors
    fks = t.get("foreignKeys", [])
    if not isinstance(fks, list):
        errors.append(f"{where}: foreignKeys is not a list")
        return None
    inputs: list[dict[str, Any]] = []
    changed = False
    for fk in fks:
        if not isinstance(fk, dict):
            errors.append(f"{where}: a foreignKey entry is not an object")
            continue
        fwhere = f"{where} fk {fk.get('column')!r}"
        if not _strings_or_absent(fk, "column", "targetTable"):
            errors.append(f"{where}: a foreignKey's column and targetTable must be strings")
            continue
        decision = fk.get("decision", "KEEP")
        if not _is_token(decision, _FK_DECISIONS):
            errors.append(f"{fwhere}: invalid decision {decision!r} (allowed: {sorted(_FK_DECISIONS)})")
            continue
        if decision == "DELETE":
            changed = True
            continue
        if not fk.get("column"):
            errors.append(f"{where}: a foreignKey is missing 'column'")
            continue
        if not fk.get("targetTable"):
            errors.append(f"{fwhere}: missing targetTable")
            continue
        changed = changed or decision != "KEEP"
        repoint = _repoint_target(fk, ctx, fwhere) if decision == "REPOINT" else None
        if decision == "REPOINT" and repoint is None:
            continue
        if decision == "ADD" and not ctx.single_table and fk["targetTable"] not in ctx.names:
            errors.append(f"{where}: ADD fk target table {fk['targetTable']!r} not in source")
            continue
        candidate = _fk_to_input(fk, repoint=repoint)
        try:
            build_model(ForeignKeyInput, fwhere, **candidate)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        inputs.append(candidate)
    return inputs, changed


def _repoint_target(fk: dict[str, Any], ctx: _Context, fwhere: str) -> tuple[str, str] | None:
    """The ``(table, column)`` a REPOINT names, split at the last dot so ``db.table.column`` works, or None."""
    target = fk.get("repointTarget")
    table, _, column = target.rpartition(".") if isinstance(target, str) else ("", "", "")
    if not table or not column:
        ctx.errors.append(f"{fwhere}: REPOINT needs repointTarget 'table.column'")
        return None
    if not ctx.single_table and table not in ctx.names:
        ctx.errors.append(f"{fwhere}: REPOINT target table {table!r} not in source")
        return None
    return table, column


def _plan_source_decision(doc: dict[str, Any], ctx: _Context) -> None:
    """The whole-source decision. APPROVE needs every table decided, so none can be left PENDING_REVIEW."""
    decision = doc.get("sourceDecision", "KEEP")
    if not _is_token(decision, _REVIEW_DECISIONS):
        ctx.errors.append(f"sourceDecision: invalid value {decision!r} (allowed: {sorted(_REVIEW_DECISIONS)})")
    elif decision == "APPROVE" and ctx.any_table_kept:
        ctx.errors.append(
            "sourceDecision APPROVE requires every table to be APPROVE or REJECT (no table may be KEEP): "
            "a bulk source approve must not run while a table could still be PENDING_REVIEW"
        )
    elif decision in ("APPROVE", "REJECT"):
        ctx.plan.source_decision = decision
