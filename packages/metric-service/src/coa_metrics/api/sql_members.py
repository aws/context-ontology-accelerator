# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Members reads on the SQL route.

The call is first bound and compiled as the count read of the same call, so every refusal a count read gives is the
members read's too. With filters (filter-only, or segments and filters), the members are those of that count read,
compiled by tier1's ``compile_members``. With segments only, each segment compiles from the governed store to the
composer's input (``compile_fragment``) and binds with the caller's values; the conditions resolve to one AND/OR
group whose ``SELECT DISTINCT`` returns the members. Either way the shape is the graph route's members read: no
metrics, groupBy or timeRange, ``maxMembers`` from 1 to the source's ``max_rows``, and a member set larger than
``maxMembers`` is refused ``row_limit``, never truncated. A NULL key is no member, as ``COUNT(DISTINCT key)`` does
not count it.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import sqlglot
import structlog
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.fragment_compile import compile_fragment
from coa_common.governed_model.refusals import ModelError
from coa_common.segment_options import polarity, segment_logic
from coa_serve.tier1.call_binding import bind_condition, bind_metric_request, resolve_call
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import compile_members, compile_read
from coa_serve.tier1.metric_evaluate import _engine_timeout, source_access_denied
from coa_serve.tier1.metric_types import (
    ComposeRefusal,
    Condition,
    MeasureCatalog,
    MemberSpace,
    Polarity,
    Read,
    ResolvedCall,
    ResultTruncatedError,
    fragment_from_spec,
    member_space_from_spec,
)

logger = structlog.get_logger(__name__)

IDENTITY_KIND = "SQL_KEY"

Execute = Callable[[str, int], Awaitable[Sequence[Mapping[str, object]]]]  # the statement and its row bound
Guard = Callable[[str], str | None]
Remaining = Callable[[], float]  # seconds left for the submission, read when it is made


def is_members_read(request: Mapping[str, object]) -> bool:
    """Whether the seam request asks for members."""
    return request.get("read") == "members"


async def members_answer(
    catalog: Catalog,
    namespace: str,
    request: dict[str, Any],
    projected: MeasureCatalog,
    execute: Execute,
    guard: Guard,
    remaining: Remaining,
) -> dict[str, Any]:
    """Answer a members read in the seam's spelling, with at most one execution.

    The shared request validator has already checked its shape and its bound (the source's max_rows) on this route
    .
    """
    statement = members_statement(catalog, namespace, request, projected, guard)
    if isinstance(statement, dict):
        return statement
    bound = request.get("limit", request["maxMembers"])
    return await _run(statement, bound, execute, remaining, complete="limit" not in request)


def members_statement(
    catalog: Catalog, namespace: str, request: dict[str, Any], projected: MeasureCatalog, guard: Guard
) -> str | dict[str, Any]:
    """The guarded statement a members read submits, or its refusal with 0 executions; never executed."""
    refused = _count_read_code(request, projected)
    if refused is not None:
        return _refused(refused, 0)
    if request.get("filters") or request.get("segmentGroups"):  # the composer below reads flat segments only
        return _compiled_members(request, projected, guard)
    call = _resolved_call(catalog, namespace, request, projected.max_segments)
    if isinstance(call, str):
        return _refused(call, 0)
    composed = compose(call)
    if isinstance(composed, ComposeRefusal):
        return _refused(str(composed.reason), 0)
    if _composed_shape_error(str(composed.sql), projected) is not None:
        return _refused("final_query_shape", 0)
    return _bounded_statement(
        str(composed.sql),
        call.space.member_column,
        request.get("limit", request["maxMembers"]),
        guard,
        complete="limit" not in request,
    )


_COMPOSED_CLAUSES = frozenset({"expressions", "distinct", "from_", "joins", "where"})


def _composed_shape_error(sql: str, projected: MeasureCatalog) -> str | None:
    """Why the composer's members statement is outside its bound, or None when it is inside it.

    The composer's ``SELECT DISTINCT m.key ... WHERE [NOT] EXISTS (...)`` is not one of ``measure_shape_error``'s
    registered shapes (those alias the key ``member``), so it is held to the same limits: one ``SELECT DISTINCT`` of
    one column, only the catalog's tables, and no subquery other than its EXISTS semi-joins.
    """
    try:
        trees = sqlglot.parse(sql)
    except sqlglot.errors.SqlglotError:
        return "the members statement does not parse"
    select = trees[0] if len(trees) == 1 else None
    if (
        not isinstance(select, sqlglot.exp.Select)
        or select.args.get("distinct") is None
        or len(select.expressions) != 1
    ):
        return "the members statement must be one SELECT DISTINCT of the member key"
    if any(v and k not in _COMPOSED_CLAUSES for k, v in select.args.items()):
        return "the members statement has a clause outside its bound"
    tables = {d.table for d in projected.datasets.values()}
    if any(
        ".".join(p for p in (t.catalog, t.db, t.name) if p) not in tables for t in select.find_all(sqlglot.exp.Table)
    ):
        return "the members statement reads a table outside the catalog"
    if sum(1 for _ in select.find_all(sqlglot.exp.Select)) != 1 + sum(1 for _ in select.find_all(sqlglot.exp.Exists)):
        return "no subquery other than the EXISTS semi-joins is admitted"
    return None


def _refused(code: str, executions: int) -> dict[str, Any]:
    return {"status": "refused", "code": code, "answerExecutions": executions}


def _count_view(request: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in request.items() if k not in ("maxMembers", "limit")} | {"read": "count"}


def _count_read_code(request: dict[str, Any], projected: MeasureCatalog) -> str | None:
    """The refusal the count read of the same segments gets, before anything is composed."""
    read = bind_metric_request(_count_view(request), projected)
    if isinstance(read, ComposeRefusal):
        return str(read.reason)
    compiled = compile_read(read, projected)
    return str(compiled.reason) if isinstance(compiled, ComposeRefusal) else None


def _compiled_members(request: dict[str, Any], projected: MeasureCatalog, guard: Guard) -> str | dict[str, Any]:
    """A members read with filters: the members of its count read, from tier1's compile_members."""
    read = bind_metric_request(_count_view(request), projected)
    compiled = read if isinstance(read, ComposeRefusal) else compile_members(read, projected)
    if isinstance(compiled, ComposeRefusal):
        return _refused(str(compiled.reason), 0)
    if measure_shape_error(compiled.sql, projected, dialect=compiled.dialect) is not None:
        return _refused("final_query_shape", 0)
    return _bounded_statement(
        str(compiled.sql),
        "member",
        request.get("limit", request["maxMembers"]),
        guard,
        complete="limit" not in request,
    )


def _bounded_statement(sql: str, key: str, bound: int, guard: Guard, *, complete: bool) -> str | dict[str, Any]:
    """Return a complete bounded set, or an explicitly requested deterministic sample."""
    order = "" if complete else f"\nORDER BY cohort.{key}"
    limit = bound + 1 if complete else bound
    statement = f"SELECT cohort.{key} FROM (\n{sql}\n) cohort\nWHERE cohort.{key} IS NOT NULL{order}\nLIMIT {limit}"
    if guard(statement) is not None:
        return _refused("guard_denied", 0)
    return statement


def _resolved_call(
    catalog: Catalog, namespace: str, request: dict[str, Any], max_conditions: int
) -> ResolvedCall | str:
    bound: list[tuple[MemberSpace, Condition]] = []
    for entry in request["segments"]:
        condition = _condition(catalog, namespace, entry)
        if isinstance(condition, str):
            return condition
        bound.append(condition)
    logic = segment_logic(request.get("segmentLogic"))
    call = resolve_call(Read.MEMBERS, bound, logic=logic, max_conditions=max_conditions)
    return str(call.reason) if isinstance(call, ComposeRefusal) else call


def _condition(catalog: Catalog, namespace: str, entry: dict[str, Any]) -> tuple[MemberSpace, Condition] | str:
    """One segment (by id, or by its unique name) as a composer condition, compiled from the store and bound."""
    segments = catalog.segments(namespace)
    ref = entry["segment"]
    matches = [s for s in segments if s.segment_id == ref] or [s for s in segments if s.name == ref]
    if len(matches) != 1:
        return "unknown_metric"
    try:
        table, spec = compile_fragment(catalog, namespace, matches[0].segment_id)
    except ModelError as error:
        return error.code
    condition = bind_condition(
        fragment_from_spec(matches[0].name, spec), entry.get("preset"), entry.get("params") or {}
    )
    if isinstance(condition, ComposeRefusal):
        return str(condition.reason)
    if polarity(entry.get("polarity"), "wire") == "EXCLUDE":  # the Smithy spelling, as the handler forwards it
        condition = dataclasses.replace(condition, polarity=Polarity.EXCLUDE)
    return member_space_from_spec(table, spec), condition


async def _run(
    sql: str,
    bound: int,
    execute: Execute,
    remaining: Remaining,
    *,
    complete: bool,
) -> dict[str, Any]:
    """The one execution, typed as tier1 types the count read's; one row past the bound proves too many.

    The budget left after compilation is read just before submission: none left submits nothing.
    """
    left = remaining()
    if left <= 0:
        return _refused("deadline_exhausted", 0)
    try:
        rows = await asyncio.wait_for(execute(sql, bound + 1), left)
    except ResultTruncatedError:
        return _refused("row_limit", 1)
    except TimeoutError as err:
        observed = getattr(err, "remote_cancelled", False) is True
        return {**_refused("timeout", 1), "remoteCancellation": "observed" if observed else "unproven"}
    except Exception as err:  # noqa: BLE001  any engine failure is a typed, counted execution refusal
        if _engine_timeout(err):  # the engine stopped it at its own time limit, by a structured code
            return {**_refused("timeout", 1), "remoteCancellation": "observed"}
        if source_access_denied(err):
            return _refused("source_access_denied", 1)
        logger.warning("members_read_engine_error", error=type(err).__name__)
        return _refused("engine_error", 1)
    keys = (next(iter(row.values()), None) for row in rows)
    members = sorted({str(key) for key in keys if key is not None})
    if complete and len(members) > bound:
        return _refused("row_limit", 1)
    return {"status": "ok", "members": [{"kind": IDENTITY_KIND, "value": m} for m in members], "answerExecutions": 1}
