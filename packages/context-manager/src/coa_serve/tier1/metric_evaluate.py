# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""EvaluateMetrics through the structured call: bind, compile, check, guard, execute once, decode.

No matcher, model or Tier 2/3 component is involved: the request's structured fields alone
decide the statement. The final statement must be a registered measure shape
and pass the guard. Every refusal before execution is terminal with 0 answer
executions; the guarded statement is submitted exactly once, byte-identical, with no retry.
The executor and the guard (the SQL firewall) are the caller's.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

import structlog

from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.measure_decode import AvgValue, MetricAnswer, decode_rows
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import ComposeRefusal, MeasureCatalog, RefusalReason, ResultTruncatedError

logger = structlog.get_logger(__name__)

Rows = Sequence[Mapping[str, object]]
Executor = Callable[[str], Awaitable[Rows]]
Guard = Callable[[str], str | None]  # the deny reason, or None to allow

_clock = time.monotonic
_TIMEOUT_SQLSTATES = frozenset({"57014"})  # Postgres query_canceled: statement_timeout
_TIMEOUT_ERROR_NAMES = frozenset({"EXCEEDED_TIME_LIMIT"})  # Trino's structured error name
# How Athena words a refused Glue or Lake Formation read of the source: the role may not read its database or tables.
_SOURCE_DENIED = re.compile(
    r"is not authorized to perform: (?:glue|lakeformation):|Insufficient Lake Formation permission", re.IGNORECASE
)
_GLUE_DENIED_DATABASE = re.compile(r":database/([A-Za-z0-9_-]+)")
_LF_DENIED = re.compile(r"lakeformation:|Lake Formation", re.IGNORECASE)
_LF_IAM_DENIED = re.compile(r"lakeformation:", re.IGNORECASE)
_LF_DENIED_OBJECT = re.compile(
    r"Lake Formation permission\(s\)(?:: Required \w+)? on ([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)", re.IGNORECASE
)
# The deploy setting an operator extends so the metric API's role may read a database outside its environment.
_GLUE_DATABASES_SETTING = "metric_api_glue_databases (SCL_METRIC_API_GLUE_DATABASES)"
# A Lake Formation refusal is a missing grant on the database or table. A refused lakeformation:GetDataAccess is the
# role's IAM: its stack allows the action on every resource, so a policy or permissions boundary denies it. No deploy
# setting widens either.
_LF_REMEDY = "grant the metric API role Lake Formation SELECT and DESCRIBE on it"
_LF_IAM_REMEDY = (
    "the metric API role must be allowed lakeformation:GetDataAccess, which its stack grants on every resource; "
    "look for a policy or permissions boundary denying it"
)
# Athena's run-time limit arrives as the client's AthenaTimeoutError, never as text read here.


def _time_limit(e: BaseException) -> bool:
    """One error in the chain names the engine's own time limit by a structured code, never its text."""
    return getattr(e, "sqlstate", None) in _TIMEOUT_SQLSTATES or getattr(e, "error_name", None) in _TIMEOUT_ERROR_NAMES


def source_access_denied(err: BaseException) -> bool:
    """Whether ``err`` is the engine refusing to read the source's Glue database or Lake Formation tables.

    When it is, the operator is told what to change: for Glue, the database and the setting that extends the metric
    API's read; for any Lake Formation refusal, the object named (or "unknown") and the grant it needs, or, when the
    role's IAM refused lakeformation:GetDataAccess, that permission. The caller gets only the refusal code.
    """
    message = str(err)
    if not _SOURCE_DENIED.search(message):
        return False
    if _LF_DENIED.search(message):
        named = _LF_DENIED_OBJECT.search(message)
        logger.warning(
            "metric_evaluate_source_access_denied",
            object=named.group(1) if named else "unknown",
            remedy=_LF_IAM_REMEDY if _LF_IAM_DENIED.search(message) else _LF_REMEDY,
        )
        return True
    glue = _GLUE_DENIED_DATABASE.search(message)
    logger.warning(
        "metric_evaluate_source_access_denied",
        database=glue.group(1) if glue else "unknown",
        setting=_GLUE_DATABASES_SETTING,
    )
    return True


def _engine_timeout(err: BaseException) -> bool:
    """The engine stopped the statement at its own time limit, by the error's structured code.

    Drivers wrap the engine error (SQLAlchemy keeps it as ``orig``), so the cause chain is read too.
    """
    seen: set[int] = set()
    pending: list[BaseException | None] = [err]
    while pending:
        e = pending.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        if _time_limit(e):
            return True
        orig = getattr(e, "orig", None)
        pending += [e.__cause__, e.__context__, orig if isinstance(orig, BaseException) else None]
    return False


@dataclass(frozen=True)
class EvaluateResult:
    """An answer or a refusal, the submitted statement, and the seam's counters.

    ``answer_executions`` counts statements submitted to the engine. ``name_lookups`` counts the
    catalog names the request asks the binder to resolve (its entity, metrics and segments), kept
    apart from executions; ``fallbacks`` is always 0, since the structured path has no fallback.
    A timeout reports whether the engine-side cancellation was observed.
    """

    answer: MetricAnswer | None
    refusal: ComposeRefusal | None
    answer_executions: int
    sql: str | None = None
    compiled: CompiledRead | None = None  # carries the time grain and the resolved range reported back
    remote_cancellation: str | None = None  # on a timeout: "observed", else "unproven"
    fallbacks: int = 0
    name_lookups: int = 0


def _name_lookups(request: object) -> int:
    if not isinstance(request, Mapping):
        return 0
    listed = [request.get(k) for k in ("metrics", "segments")]
    return int("entity" in request) + sum(len(v) for v in listed if isinstance(v, list))


async def evaluate_metrics(
    request: object,
    catalog: MeasureCatalog,
    execute: Executor,
    *,
    guard: Guard,
    final_query: Callable[[str], str] | None = None,
    deadline_s: float | None = None,
) -> EvaluateResult:
    """Answer one structured EvaluateMetrics request.

    ``deadline_s`` is the call's remaining budget on entry. It covers binding, compilation, the guard, the one
    execution and the check before decoding.
    """
    deadline = None if deadline_s is None else _clock() + deadline_s
    result = await _evaluate(request, catalog, execute, guard, final_query, deadline)
    return dataclasses.replace(result, name_lookups=_name_lookups(request))


@dataclass(frozen=True)
class CompileResult:
    """The guarded statement a request would submit, or the refusal it gets before any execution."""

    refusal: ComposeRefusal | None
    sql: str | None = None
    compiled: CompiledRead | None = None


def compile_metrics(
    request: object,
    catalog: MeasureCatalog,
    *,
    guard: Guard,
    final_query: Callable[[str], str] | None = None,
) -> CompileResult:
    """The statement ``evaluate_metrics`` would submit for ``request``, never executed.

    The same bind, compile, shape check and guard run, in the same order, so a statement returned here is the one
    an evaluation hands to its executor, and a refusal here is the one it returns with 0 answer executions.
    """
    read = bind_metric_request(request, catalog)
    if isinstance(read, ComposeRefusal):
        return CompileResult(read)
    compiled = compile_read(read, catalog)
    if isinstance(compiled, ComposeRefusal):
        return CompileResult(compiled)
    sql = final_query(compiled.sql) if final_query is not None else compiled.sql
    shape = measure_shape_error(sql, catalog, dialect=compiled.dialect)
    if shape is not None:
        return CompileResult(ComposeRefusal(RefusalReason.FINAL_QUERY_SHAPE, shape), sql)
    denied = guard(sql)
    if denied is not None:
        return CompileResult(ComposeRefusal(RefusalReason.GUARD_DENIED, denied), sql)
    return CompileResult(None, sql, compiled)


async def _evaluate(
    request: object,
    catalog: MeasureCatalog,
    execute: Executor,
    guard: Guard,
    final_query: Callable[[str], str] | None,
    deadline: float | None,
) -> EvaluateResult:
    statement = compile_metrics(request, catalog, guard=guard, final_query=final_query)
    if statement.refusal is not None:
        return EvaluateResult(None, statement.refusal, 0, statement.sql)
    sql, compiled = statement.sql, statement.compiled
    assert sql is not None and compiled is not None
    remaining = None if deadline is None else deadline - _clock()
    if remaining is not None and remaining <= 0:
        spent = ComposeRefusal(RefusalReason.DEADLINE_EXHAUSTED, "the call's deadline passed before submission")
        return EvaluateResult(None, spent, 0, sql)
    rows = await _submit(execute, sql, remaining)
    if isinstance(rows, EvaluateResult):
        return rows
    if deadline is not None and _clock() >= deadline:
        late = ComposeRefusal(RefusalReason.TIMEOUT, "the rows came back after the call's deadline")
        return EvaluateResult(None, late, 1, sql, remote_cancellation="unproven")  # nothing was cancelled
    decoded = decode_rows(compiled, rows)
    if isinstance(decoded, ComposeRefusal):
        return EvaluateResult(None, decoded, 1, sql, compiled)
    return EvaluateResult(decoded, None, 1, sql, compiled)


async def _submit(execute: Executor, sql: str, remaining: float | None) -> Rows | EvaluateResult:
    """Submit the guarded statement once, bounded by the remaining budget; a failure is a counted refusal."""
    try:
        # wait_for cancels the owned execution at the deadline and awaits it before raising.
        return await (execute(sql) if remaining is None else asyncio.wait_for(execute(sql), remaining))
    except ResultTruncatedError:  # a cut-off result is never answered as if it were whole
        truncated = ComposeRefusal(RefusalReason.ROW_LIMIT, "the result was cut off at the executor's row cap")
        return EvaluateResult(None, truncated, 1, sql)
    except TimeoutError as err:  # asyncio's timeout is TimeoutError: terminal, never retried
        observed = getattr(err, "remote_cancelled", False) is True
        timeout = ComposeRefusal(RefusalReason.TIMEOUT, "the statement did not finish before its deadline")
        return EvaluateResult(None, timeout, 1, sql, remote_cancellation="observed" if observed else "unproven")
    except Exception as err:  # noqa: BLE001  any engine failure is a typed, counted execution refusal
        if _engine_timeout(err):  # the engine cancelled it itself, so the cancellation is observed
            timeout = ComposeRefusal(RefusalReason.TIMEOUT, "the engine stopped the statement at its time limit")
            return EvaluateResult(None, timeout, 1, sql, remote_cancellation="observed")
        if source_access_denied(err):
            return EvaluateResult(None, ComposeRefusal(RefusalReason.SOURCE_ACCESS_DENIED, ""), 1, sql)
        logger.warning("metric_evaluate_engine_error", error=type(err).__name__)
        return EvaluateResult(None, ComposeRefusal(RefusalReason.ENGINE_ERROR, type(err).__name__), 1, sql)


def _wire_value(value: object) -> object:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, AvgValue):
        return {"avg": _wire_value(value.avg), "sum": _wire_value(value.sum), "count": value.count}
    return value


def answer_to_wire(result: EvaluateResult) -> dict[str, object]:
    """The response body: exact decimal strings, never floats."""
    if result.refusal is not None:
        refused: dict[str, object] = {"status": "refused", "code": str(result.refusal.reason)}
        if result.refusal.reason is RefusalReason.MISSING_DECLARATION and result.refusal.detail:
            refused["message"] = result.refusal.detail  # which dataset lacks the declaration
        refused["answerExecutions"] = result.answer_executions
        if result.remote_cancellation is not None:
            refused["remoteCancellation"] = result.remote_cancellation
        return refused
    answer = result.answer
    assert answer is not None
    body: dict[str, object] = {"status": "ok"}
    if answer.groups is None:
        body["value"] = _wire_value(answer.value)
    else:
        body["groups"] = [{"key": g.key, "value": _wire_value(g.value)} for g in answer.groups]
        if answer.overlap:
            body["overlap"] = True
    compiled = result.compiled
    if compiled is not None and compiled.grain is not None:
        body["grain"] = compiled.grain
    if compiled is not None and compiled.resolved_range is not None:
        body["resolvedRange"] = {"start": compiled.resolved_range[0], "end": compiled.resolved_range[1]}
    body["answerExecutions"] = result.answer_executions
    return body
