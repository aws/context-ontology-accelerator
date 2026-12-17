# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The values a governed SQL segment's entity parameter takes, read from the segment's own SQL source.

The SQL counterpart of ``graph_values``, with the same two reads and the same answer: (value, label) pairs that
``matcher_view`` names by their label and their local name, under the parameter's class.

- The class read: when the compared column has a declared many-to-one relationship to a dataset keyed on it (a lookup
  table such as ``genres``), every key of that dataset, with its label: the dataset is the class. A label is the
  dataset's first string field named like one (``label``, ``name``, ``title``: the names Tier 2 reads as labels).
- The pattern read: otherwise, or when the class read finds nothing, the column's distinct values, with the lookup's
  label when there is one.

Each read is one ``SELECT``, authorized as the caller through the SQL firewall (a principal binds only values it could
read itself) and bounded: a read past the cap binds no value, as a partial dictionary could bind a name a member past
the cap shares. A failed read is retried shortly and never cached with the catalog.

The answer is still the EvaluateMetrics route's: this read only lets the matcher recognise a value in a question.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog
from coa_common.governed_model.bodies import Param, SqlBody
from coa_common.governed_model.entities import SqlKeyIdentity

from ..clients.ttl_cache import TtlLruCache
from ..tier2.sparql.vocabulary import LABEL_SUFFIXES
from ..timeouts import GRAPH_VALUE_TIMEOUT_S
from .value_index import _profile_key  # the firewall's inputs only: one caller's values are not another's

if TYPE_CHECKING:
    from coa_common.governed_model.datasets import Dataset
    from coa_common.governed_model.segments import Segment

    from ..deadline import Deadline
    from .matcher_catalog import GovernedObjects

logger = structlog.get_logger(__name__)

LIMIT_ENV = "TIER1_SQL_VALUE_LIMIT"
DEFAULT_VALUE_LIMIT = 10_000
"""The most values one read binds. A read that returns more binds none (``governed_tier1_value_read_capped``)."""
VALUE_TTL_S = 900.0
VALUE_FAILURE_TTL_S = 10.0
PATTERN_FAILURE_TTL_S = 300.0
VALUE_CACHE_MAX_SIZE = 256
VALUE_READ_TIMEOUT_S = GRAPH_VALUE_TIMEOUT_S
_EQUALS = frozenset({"EQ", "="})
_MANY_TO_ONE = frozenset({"many_to_one", "one_to_one"})

Rows = tuple[tuple[str, str | None], ...]


class ValueReadRefused(Exception):
    """The firewall refused the read for this caller (denied or unsafe): the same every time, never an outage."""


# Sentinel read results, compared by identity (never a real row: a value is non-empty).
_REFUSED: Rows = (("", None),)  # the firewall refused the read for this caller
_CAPPED: Rows = (("", "capped"),)  # more values than the cap, so none binds
_TIMED_OUT: Rows = (("", "timeout"),)  # the read ran out of the time it was given
REFUSED_TTL_S = 60.0  # a refusal is the caller's grants (or a policy store that was down): asked again soon
RunSql = Callable[[str, str, str, dict[str, Any], int, float], Awaitable[list[dict[str, Any]]]]
"""``run_sql(sql, namespace, data_source_id, profile, max_rows, timeout_s)``: the caller-authorized rows."""


def value_limit() -> int:
    """The cap on one read's values: ``TIER1_SQL_VALUE_LIMIT``, else the default; a bad setting is the default."""
    raw = os.environ.get(LIMIT_ENV, "").strip()
    try:
        value = int(raw) if raw else DEFAULT_VALUE_LIMIT
    except ValueError:
        logger.warning("tier1_sql_value_limit_invalid", value=raw[:20])
        return DEFAULT_VALUE_LIMIT
    return value if value > 0 else DEFAULT_VALUE_LIMIT


@dataclass(frozen=True)
class SqlValueRead:
    """One SQL segment's entity parameter whose values come from the source.

    ``query`` is the column read (with the lookup's label when there is one), ``class_query`` the lookup read, and
    ``plain_query`` the column read without the lookup: what a caller the lookup table is refused to still reads.
    """

    segment: str
    parameter: str
    query: str
    class_query: str | None = None
    entity_class: str | None = None
    plain_query: str | None = None


@dataclass(frozen=True)
class _Lookup:
    """The dataset a column names a member of (its class): its table, key column and label column."""

    table: str
    key: str
    label: str | None


def sql_value_reads(catalog: GovernedObjects, namespace: str, segments: Iterable[Segment]) -> list[SqlValueRead]:
    """The SQL segments with exactly one entity parameter compared for equality and no declared values."""
    datasets = {d.name: d for d in catalog.datasets(namespace)}
    entities = {e.entity_id: e for e in catalog.entities(namespace)}
    relationships = list(catalog.relationships(namespace))
    limit = value_limit()
    out = []
    for segment in segments:
        body = segment.body
        if not isinstance(body, SqlBody):
            continue
        scope = _scope_dataset(segment, datasets, entities)
        if scope is None or not scope.source.table:
            continue
        compared = {c.value.name: c.field for c in body.conditions if isinstance(c.value, Param) and c.op in _EQUALS}
        entity = [p for p in segment.parameters if p.type == "entity" and p.name in compared]
        if len(entity) != 1 or entity[0].allowed_values:
            continue
        p = entity[0]
        field = compared[p.name]
        column = _column(scope, field)  # a field's name is not its column: the dataset maps it (``expr.column``)
        if column is None:
            continue
        lookup = _lookup(scope, field, datasets, relationships)
        plain = pattern_query(scope.source.table, column, None, limit)
        out.append(
            SqlValueRead(
                segment.name,
                p.name,
                pattern_query(scope.source.table, column, lookup, limit),
                class_query(lookup, limit) if lookup else None,
                p.entity_class,
                plain if lookup is not None and lookup.label is not None else None,
            )
        )
    return out


def _column(dataset: Dataset, field_name: str) -> str | None:
    found = dataset.field(field_name)
    return found.column if found is not None else None


def _scope_dataset(segment: Segment, datasets: dict[str, Dataset], entities: dict[str, Any]) -> Dataset | None:
    if segment.scope.dataset:
        return datasets.get(segment.scope.dataset)
    entity = entities.get(segment.scope.entity_id or "")
    identity = getattr(entity, "identity", None)
    return datasets.get(identity.dataset) if isinstance(identity, SqlKeyIdentity) else None


def _lookup(scope: Dataset, field: str, datasets: dict[str, Dataset], relationships: list[Any]) -> _Lookup | None:
    """The dataset the field names a member of (its class), when exactly one declared relationship says so.

    A many-to-one relationship from the field to a dataset keyed on the related field. Two candidates name no class:
    which one the author meant is not guessed.
    """
    found: list[_Lookup] = []
    for r in relationships:
        if (
            r.from_dataset != scope.name
            or tuple(r.from_columns) != (field,)
            or str(r.cardinality).lower() not in _MANY_TO_ONE
        ):
            continue
        target = datasets.get(r.to_dataset)
        if target is None or not target.source.table or tuple(target.primary_key) != tuple(r.to_columns):
            continue
        if target.source.data_source_id != scope.source.data_source_id:
            continue  # one read runs on one source
        key = _column(target, r.to_columns[0])
        if key is None:
            continue
        label = _label_field(target, r.to_columns[0])
        found.append(_Lookup(target.source.table, key, _column(target, label) if label else None))
    return found[0] if len(found) == 1 else None


def _label_field(dataset: Dataset, key: str) -> str | None:
    """The dataset's first string field, other than its key, named as a label (``label``, ``genre_name``, ``title``).

    The whole name or its last ``_`` part, so ``filename`` or ``username`` is not one.
    """
    return next(
        (
            f.name
            for f in dataset.fields
            if f.name != key and f.datatype == "string" and f.name.lower().rsplit("_", 1)[-1] in LABEL_SUFFIXES
        ),
        None,
    )


def _quote(name: str) -> str:
    """A quoted identifier, as the metric compiler writes columns: a reserved word (``order``) stays a column."""
    return '"' + name.replace('"', '""') + '"'


def class_query(lookup: _Lookup, limit: int) -> str:
    """Every key of the lookup dataset with its label, one row past the cap."""
    key = _quote(lookup.key)
    labelled = f", {_quote(lookup.label)} AS label" if lookup.label else ""
    return f"SELECT DISTINCT {key} AS v{labelled} FROM {lookup.table} WHERE {key} IS NOT NULL LIMIT {limit + 1}"


def pattern_query(table: str, column: str, lookup: _Lookup | None, limit: int) -> str:
    """The column's distinct values, with the lookup's label when it declares one, one row past the cap."""
    col = _quote(column)
    if lookup is not None and lookup.label is not None:
        return (
            f"SELECT DISTINCT s.{col} AS v, l.{_quote(lookup.label)} AS label FROM {table} s "
            f"LEFT JOIN {lookup.table} l ON l.{_quote(lookup.key)} = s.{col} "
            f"WHERE s.{col} IS NOT NULL LIMIT {limit + 1}"
        )
    return f"SELECT DISTINCT {col} AS v FROM {table} WHERE {col} IS NOT NULL LIMIT {limit + 1}"


class SqlValueReader:
    """Reads and caches each SQL segment's entity values from the view's SQL source, as the caller."""

    def __init__(
        self,
        run_sql: RunSql,
        *,
        ttl_s: float = VALUE_TTL_S,
        max_size: int = VALUE_CACHE_MAX_SIZE,
        time_fn: Callable[[], float] = time.monotonic,
        timeout_s: float = VALUE_READ_TIMEOUT_S,
    ) -> None:
        """Read through ``run_sql`` (authorized as the caller); the clock and timeout are injectable."""
        self._run_sql = run_sql
        self._timeout_s = timeout_s
        self._cache: TtlLruCache[tuple[str, ...], Rows] = TtlLruCache(ttl_s=ttl_s, max_size=max_size, time_fn=time_fn)
        # A failed read is remembered briefly, so a slow or failing source does not cost every request its timeout.
        self._failed: TtlLruCache[tuple[str, ...], bool] = TtlLruCache(
            ttl_s=VALUE_FAILURE_TTL_S, max_size=max_size, time_fn=time_fn
        )
        # One lookup's class read, per source and caller, shared by every segment and every entity's view that names it.
        self._classes: TtlLruCache[tuple[str, ...], Rows] = TtlLruCache(ttl_s=ttl_s, max_size=max_size, time_fn=time_fn)
        # A read the firewall refused for this caller: no values, read as complete, asked again after a minute.
        self._refused: TtlLruCache[tuple[str, ...], bool] = TtlLruCache(
            ttl_s=REFUSED_TTL_S, max_size=max_size, time_fn=time_fn
        )
        # A failed scan of the fact column should not delay recovery of the class read.
        self._failed_patterns: TtlLruCache[tuple[str, ...], bool] = TtlLruCache(
            ttl_s=PATTERN_FAILURE_TTL_S, max_size=max_size, time_fn=time_fn
        )

    async def values(
        self,
        namespace: str,
        data_source_id: str,
        reads: Iterable[SqlValueRead],
        profile: dict[str, Any] | None,
        deadline: Deadline | None = None,
    ) -> tuple[dict[str, Rows], bool]:
        """Each read segment's values, and whether every one was read; the missing ones are read concurrently."""
        requested = tuple(reads)
        if not requested:
            return {}, True
        caller = _profile_key(profile or {})
        keyed = {(*_key(namespace, data_source_id, read), caller): read for read in requested}
        refused = {k for k in keyed if self._refused.get(k)}
        missing = [k for k in keyed if k not in refused and self._cache.get(k) is None and self._failed.get(k) is None]
        complete = all(self._failed.get(k) is None for k in keyed)
        timeout_s = self._timeout_s if deadline is None else min(self._timeout_s, deadline.remaining_s())
        class_reads: dict[str, asyncio.Task[Rows | None]] = {}
        results = await asyncio.gather(
            *(
                self._read(namespace, data_source_id, profile or {}, keyed[k], k, timeout_s, class_reads)
                for k in missing
            )
        )
        for key, rows in zip(missing, results, strict=True):
            if rows is _REFUSED:
                # The caller's grants (or a policy store that was down), not an outage of the source: no values, read
                # as complete, asked again after ``REFUSED_TTL_S``.
                self._refused.set(key, True)
                refused.add(key)
            elif rows is _CAPPED:
                self._cache.set(key, ())  # more values than the cap: none binds, and the source is not asked again
            elif rows is _TIMED_OUT:
                # Out of the time it was given: the source is slow only when that was its whole allowance.
                if timeout_s >= self._timeout_s:
                    self._failed.set(key, True)
                complete = False
            elif rows is None:
                self._failed.set(key, True)  # an error is not made better by a shorter wait: not asked again at once
                complete = False
            else:
                self._cache.set(key, rows)
        available = {read.segment: rows for key, read in keyed.items() if (rows := self._cache.get(key)) is not None}
        available |= {keyed[k].segment: () for k in refused}
        return available, len(available) == len(keyed) and complete

    async def _read(
        self,
        namespace: str,
        data_source_id: str,
        profile: dict[str, Any],
        read: SqlValueRead,
        key: tuple[str, ...],
        timeout_s: float,
        class_reads: dict[str, asyncio.Task[Rows | None]],
    ) -> Rows | None:
        if timeout_s <= 0:
            return _TIMED_OUT
        started = time.monotonic()
        column_query = read.query
        if read.class_query is not None:
            # Segments on one lookup share its read, as graph segments of one class share theirs.
            class_key = (namespace, data_source_id, read.class_query, _profile_key(profile))
            rows = self._classes.get(class_key)
            if rows is None:
                task = class_reads.get(read.class_query)
                if task is None:
                    task = asyncio.create_task(
                        self._query(namespace, data_source_id, profile, read, read.class_query, timeout_s)
                    )
                    class_reads[read.class_query] = task
                rows = await task
                if rows is not None and all(rows is not marker for marker in (_REFUSED, _CAPPED, _TIMED_OUT)):
                    self._classes.set(class_key, rows)
            if rows is _REFUSED:
                # The caller may not read the lookup table: read the column alone, without its labels.
                column_query = read.plain_query or read.query
            elif rows is _CAPPED:
                pass  # a lookup larger than the cap is no class: the column's own (distinct, smaller) values
            elif rows is None or rows is _TIMED_OUT or rows != ():
                return rows
        remaining = timeout_s - (time.monotonic() - started)
        fallback = read.class_query is not None  # the column scan backs up an empty class: its failure waits longer
        if remaining <= 0 or (fallback and self._failed_patterns.get(key)):
            return _TIMED_OUT if remaining <= 0 else None
        rows = await self._query(namespace, data_source_id, profile, read, column_query, remaining)
        if rows is None and fallback and timeout_s >= self._timeout_s:
            self._failed_patterns.set(key, True)
        return rows

    async def _query(
        self,
        namespace: str,
        data_source_id: str,
        profile: dict[str, Any],
        read: SqlValueRead,
        query: str,
        timeout_s: float,
    ) -> Rows | None:
        """The rows, or a sentinel (refused, capped, timed out), or None for an error."""
        limit = value_limit()
        try:
            rows = await asyncio.wait_for(
                self._run_sql(query, namespace, data_source_id, profile, limit + 1, timeout_s), timeout=timeout_s
            )
        except ValueReadRefused as e:
            logger.info("governed_tier1_value_read_refused", namespace=namespace, segment=read.segment, status=str(e))
            return _REFUSED
        except TimeoutError:
            logger.warning("governed_tier1_value_read_timeout", namespace=namespace, segment=read.segment)
            return _TIMED_OUT
        except Exception as e:  # source boundary: a failed read binds no values
            logger.warning(
                "governed_tier1_value_read_failed",
                namespace=namespace,
                segment=read.segment,
                error=type(e).__name__,
                detail=str(e)[:200],
            )
            return None
        if len(rows) > limit:
            # Only part of the values: a name shared with a member past the cap would bind the one read, so none binds.
            logger.warning("governed_tier1_value_read_capped", namespace=namespace, segment=read.segment, cap=limit)
            return _CAPPED
        return _rows(rows)


def _key(namespace: str, data_source_id: str, read: SqlValueRead) -> tuple[str, ...]:
    """Per (namespace, source, segment, parameter), and the queries themselves, so an edited segment is read afresh."""
    digest = hashlib.sha256(((read.class_query or "") + "\n" + read.query).encode()).hexdigest()[:16]
    return namespace, data_source_id, read.segment, read.parameter, digest


def _rows(rows: list[dict[str, Any]]) -> Rows:
    pairs = set()
    for row in rows:
        value = row.get("v")
        if value is None or str(value).strip() == "":
            continue
        label = row.get("label")
        pairs.add((str(value).strip(), str(label).strip() if label not in (None, "") else None))
    return tuple(sorted(pairs, key=lambda pair: (pair[0], pair[1] or "")))


__all__ = [
    "DEFAULT_VALUE_LIMIT",
    "LIMIT_ENV",
    "SqlValueRead",
    "SqlValueReader",
    "ValueReadRefused",
    "class_query",
    "pattern_query",
    "sql_value_reads",
    "value_limit",
]
