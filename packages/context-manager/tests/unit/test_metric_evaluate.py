# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""EvaluateMetrics end to end through the structured call: bind, compile, guard, one execution, decode.

The executor and guard are injected; a recording executor counts answer executions and
captures the submitted statement. The wire form keeps exact decimal
strings.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest
import structlog
from coa_serve.clients.athena import AthenaQueryError
from coa_serve.tier1 import metric_evaluate
from coa_serve.tier1.metric_evaluate import EvaluateResult, answer_to_wire, evaluate_metrics
from coa_serve.tier1.metric_types import RefusalReason
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError

from .test_metric_read_sql import CATALOG, JAZZ

pytestmark = pytest.mark.unit

D = Decimal


class _Recorder:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows
        self.statements: list[str] = []

    async def __call__(self, sql: str) -> list[dict[str, object]]:
        self.statements.append(sql)
        return self.rows


def _firewall(sql: str) -> str | None:
    try:
        SQLFirewall(cedar_authorizer=NullCedarAuthorizer()).validate(sql, dialect="postgres")
    except UnsafeSQLError as err:
        return str(err)
    return None


def _jazz_request(**kw: object) -> dict[str, object]:
    return {"entity": "customer", "segments": [{"segment": "interested_in", "params": {"topic": JAZZ}}], **kw}


async def _evaluate(request: dict[str, object], rows: list[dict[str, object]], guard=_firewall):
    recorder = _Recorder(rows)
    result = await evaluate_metrics(request, CATALOG, recorder, guard=guard)
    return result, recorder


@pytest.mark.asyncio
async def test_one_structured_call_is_one_guarded_statement_and_one_execution() -> None:
    cells = {"sum_value": D("180.00"), "value_count": 3, "row_count": 4, "fact_count": 4}
    result, recorder = await _evaluate(_jazz_request(metrics=["sum_amount"]), [cells])
    assert isinstance(result, EvaluateResult)
    assert result.answer_executions == 1 and result.refusal is None
    assert recorder.statements == [result.sql]
    assert "EXISTS (SELECT 1 FROM suite_d_fm.interests s0" in result.sql
    assert answer_to_wire(result) == {"status": "ok", "value": "180.00", "answerExecutions": 1}


@pytest.mark.asyncio
async def test_the_same_request_compiles_to_byte_identical_text() -> None:
    request = _jazz_request(metrics=["sum_amount"], groupBy=[{"field": "customers.region"}])
    first, _ = await _evaluate(request, [])
    second, _ = await _evaluate(request, [])
    assert first.sql == second.sql and first.sql is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_", "code"),
    [
        (
            _jazz_request(metrics=["sum_amount"], group_by=[{"field": "customers.region"}]),
            RefusalReason.UNDECLARED_FIELD,
        ),
        (_jazz_request(metrics=["credit_via_orders"]), RefusalReason.FAN_OUT_REFUSED),
        (_jazz_request(metrics=["sum_amount"], timeRange={"start": "2026-07-01"}), RefusalReason.TIME_NOT_QUERYABLE),
    ],
)
async def test_binding_and_composition_refusals_make_no_execution(request_: dict[str, object], code) -> None:
    result, recorder = await _evaluate(request_, [])
    assert result.refusal is not None and result.refusal.reason is code
    assert result.answer_executions == 0 and recorder.statements == []
    assert answer_to_wire(result) == {"status": "refused", "code": str(code), "answerExecutions": 0}


@pytest.mark.asyncio
async def test_a_guard_denial_is_terminal_with_no_execution() -> None:
    result, recorder = await _evaluate(_jazz_request(metrics=["sum_amount"]), [], guard=lambda _sql: "denied")
    assert result.refusal is not None and result.refusal.reason is RefusalReason.GUARD_DENIED
    assert result.answer_executions == 0 and recorder.statements == []


@pytest.mark.asyncio
@pytest.mark.parametrize("group_by", [None, [{"field": "customers.region"}]])
async def test_compiled_reads_pass_the_existing_sql_firewall(group_by) -> None:
    request = _jazz_request(metrics=["avg_amount"], **({"groupBy": group_by} if group_by else {}))
    result, _ = await _evaluate(request, [])
    assert result.sql is not None and _firewall(result.sql) is None


@pytest.mark.asyncio
async def test_an_execution_stage_refusal_counts_its_one_execution() -> None:
    cells = {"sum_value": D("1"), "value_count": 5, "row_count": 5, "fact_count": 3}
    result, _ = await _evaluate(_jazz_request(metrics=["sum_amount"]), [cells])
    assert result.refusal is not None and result.refusal.reason is RefusalReason.FAN_OUT_DETECTED
    assert result.answer_executions == 1


@pytest.mark.asyncio
async def test_wire_form_keeps_exact_decimals_and_avg_components() -> None:
    big = {"sum_value": D("12345678901234567.89"), "value_count": 2, "row_count": 2, "fact_count": 2}
    result, _ = await _evaluate(_jazz_request(metrics=["sum_amount"]), [big])
    assert answer_to_wire(result)["value"] == "12345678901234567.89"
    rows = [
        {"is_total": 1, "group_key": None, "sum_value": D("180.00"), "value_count": 3, "row_count": 4, "fact_count": 4},
        {
            "is_total": 0,
            "group_key": "East",
            "sum_value": D("30.00"),
            "value_count": 1,
            "row_count": 2,
            "fact_count": 2,
        },
    ]
    result, _ = await _evaluate(_jazz_request(metrics=["avg_amount"], groupBy=[{"field": "customers.region"}]), rows)
    assert answer_to_wire(result)["groups"] == [
        {"key": "East", "value": {"avg": "30.00000000", "sum": "30.00", "count": 1}}
    ]


@pytest.mark.asyncio
async def test_a_final_query_outside_the_registry_is_refused_before_execution() -> None:
    # The request seam: the text replaces the compiled query before the checks run.
    def having(sql: str) -> str:
        return sql.replace("\nORDER BY", "\nHAVING SUM(f.amount) > 0\nORDER BY")

    recorder = _Recorder([])
    request = _jazz_request(metrics=["sum_amount"], groupBy=[{"field": "customers.region"}])
    result = await evaluate_metrics(request, CATALOG, recorder, guard=_firewall, final_query=having)
    assert result.refusal is not None and result.refusal.reason is RefusalReason.FINAL_QUERY_SHAPE
    assert result.answer_executions == 0 and recorder.statements == []
    assert result.sql is not None and "HAVING" in result.sql


@pytest.mark.asyncio
async def test_an_engine_error_is_a_typed_execution_refusal() -> None:
    async def failing(sql: str) -> list[dict[str, object]]:
        raise RuntimeError("operator does not exist: text + text")

    result = await evaluate_metrics(_jazz_request(metrics=["sum_amount"]), CATALOG, failing, guard=_firewall)
    assert result.refusal is not None and result.refusal.reason is RefusalReason.ENGINE_ERROR
    assert result.answer_executions == 1
    assert answer_to_wire(result)["code"] == "engine_error"


_GLUE_DENIED = (
    "Athena query FAILED: AccessDeniedException: User: arn:aws:sts::123456789012:assumed-role/coa-dev-metric-api/fn "
    "is not authorized to perform: glue:GetTable on resource: arn:aws:glue:us-east-1:123456789012:database/salesdb "
    "because no identity-based policy allows the glue:GetTable action"
)
_LF_DENIED = "Athena query FAILED: Insufficient Lake Formation permission(s) on salesdb"


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [_GLUE_DENIED, _LF_DENIED], ids=["glue", "lake-formation"])
async def test_a_source_the_metric_api_may_not_read_is_its_own_refusal(message: str) -> None:
    async def denied(sql: str) -> list[dict[str, object]]:
        raise AthenaQueryError(message)

    with structlog.testing.capture_logs() as logs:
        result = await evaluate_metrics(_jazz_request(metrics=["sum_amount"]), CATALOG, denied, guard=_firewall)
    wire = answer_to_wire(result)
    assert wire["code"] == "source_access_denied" and result.answer_executions == 1
    assert "metric_api_glue_databases" not in str(wire) and "SCL_" not in str(wire)  # no deployment setting
    (warned,) = [log for log in logs if log["event"] == "metric_evaluate_source_access_denied"]
    assert warned["log_level"] == "warning"


@pytest.mark.asyncio
async def test_a_glue_denial_names_the_database_and_the_setting_that_extends_the_read() -> None:
    async def denied(sql: str) -> list[dict[str, object]]:
        raise AthenaQueryError(_GLUE_DENIED)

    with structlog.testing.capture_logs() as logs:
        await evaluate_metrics(_jazz_request(metrics=["sum_amount"]), CATALOG, denied, guard=_firewall)
    (warned,) = [log for log in logs if log["event"] == "metric_evaluate_source_access_denied"]
    assert warned["database"] == "salesdb"
    assert "metric_api_glue_databases" in warned["setting"] and "SCL_METRIC_API_GLUE_DATABASES" in warned["setting"]


@pytest.mark.asyncio
@pytest.mark.parametrize("named", ["salesdb", "orders", "salesdb.orders"], ids=["database", "table", "qualified-table"])
async def test_a_lake_formation_denial_asks_for_a_grant_not_the_glue_setting(named: str) -> None:
    async def denied(sql: str) -> list[dict[str, object]]:
        raise AthenaQueryError(f"Athena query FAILED: Insufficient Lake Formation permission(s) on {named}")

    with structlog.testing.capture_logs() as logs:
        await evaluate_metrics(_jazz_request(metrics=["sum_amount"]), CATALOG, denied, guard=_firewall)
    (warned,) = [log for log in logs if log["event"] == "metric_evaluate_source_access_denied"]
    assert warned["object"] == named and "database" not in warned
    assert "setting" not in warned and "Lake Formation" in warned["remedy"]


@pytest.mark.asyncio
async def test_a_lake_formation_refusal_beside_a_glue_arn_still_asks_for_a_grant() -> None:
    async def denied(sql: str) -> list[dict[str, object]]:
        raise AthenaQueryError(_GLUE_DENIED + " Insufficient Lake Formation permission(s) on salesdb.orders")

    with structlog.testing.capture_logs() as logs:
        await evaluate_metrics(_jazz_request(metrics=["sum_amount"]), CATALOG, denied, guard=_firewall)
    (warned,) = [log for log in logs if log["event"] == "metric_evaluate_source_access_denied"]
    assert warned["object"] == "salesdb.orders" and "database" not in warned and "setting" not in warned
    assert "Lake Formation SELECT and DESCRIBE" in warned["remedy"]


_LF_GET_DATA_ACCESS_DENIED = (
    "Athena query FAILED: AccessDeniedException: User: arn:aws:sts::123456789012:assumed-role/coa-dev-metric-api/fn "
    "is not authorized to perform: lakeformation:GetDataAccess because no identity-based policy allows "
    "the lakeformation:GetDataAccess action"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "named", "remedy"),
    [
        (
            "Athena query FAILED: Insufficient Lake Formation permission(s): Required Select on orders",
            "orders",
            "Lake Formation SELECT and DESCRIBE",
        ),
        (
            "Athena query FAILED: Insufficient Lake Formation permission",
            "unknown",
            "Lake Formation SELECT and DESCRIBE",
        ),
        (_LF_GET_DATA_ACCESS_DENIED, "unknown", "lakeformation:GetDataAccess"),
    ],
    ids=["required-wording", "no-object", "iam-get-data-access"],
)
async def test_every_lake_formation_refusal_gets_a_lake_formation_remedy(message: str, named: str, remedy: str) -> None:
    async def denied(sql: str) -> list[dict[str, object]]:
        raise AthenaQueryError(message)

    with structlog.testing.capture_logs() as logs:
        await evaluate_metrics(_jazz_request(metrics=["sum_amount"]), CATALOG, denied, guard=_firewall)
    (warned,) = [log for log in logs if log["event"] == "metric_evaluate_source_access_denied"]
    assert warned["object"] == named and "database" not in warned and "setting" not in warned
    assert remedy in warned["remedy"]


@pytest.mark.asyncio
async def test_a_sentence_period_after_the_lake_formation_object_is_not_part_of_its_name() -> None:
    async def denied(sql: str) -> list[dict[str, object]]:
        raise AthenaQueryError("Athena query FAILED: Insufficient Lake Formation permission(s) on orders. Retry later")

    with structlog.testing.capture_logs() as logs:
        await evaluate_metrics(_jazz_request(metrics=["sum_amount"]), CATALOG, denied, guard=_firewall)
    (warned,) = [log for log in logs if log["event"] == "metric_evaluate_source_access_denied"]
    assert warned["object"] == "orders"


@pytest.mark.asyncio
async def test_another_access_denied_stays_an_engine_error() -> None:
    async def denied(sql: str) -> list[dict[str, object]]:
        raise AthenaQueryError("Athena query FAILED: Access Denied (Service: Amazon S3; Status Code: 403)")

    result = await evaluate_metrics(_jazz_request(metrics=["sum_amount"]), CATALOG, denied, guard=_firewall)
    assert answer_to_wire(result)["code"] == "engine_error"


@pytest.mark.asyncio
async def test_an_engine_error_is_logged_with_its_cause() -> None:
    async def failing(sql: str) -> list[dict[str, object]]:
        raise KeyError("amount")

    with structlog.testing.capture_logs() as logs:
        result = await evaluate_metrics(_jazz_request(metrics=["sum_amount"]), CATALOG, failing, guard=_firewall)
    assert result.refusal is not None and result.refusal.reason is RefusalReason.ENGINE_ERROR
    logged = [log for log in logs if log["event"] == "metric_evaluate_engine_error"]
    assert len(logged) == 1
    assert logged[0]["error"] == "KeyError"
    # The class only: an engine's message can name hosts, users and customer values.
    assert "exc_info" not in logged[0] and "amount" not in str(logged)


# --- A timeout is typed, terminal and distinct from an engine failure ----------------


@pytest.mark.asyncio
async def test_an_executor_timeout_is_typed_timeout_with_one_submission() -> None:
    submitted: list[str] = []

    async def timing_out(sql: str) -> list[dict[str, object]]:
        submitted.append(sql)
        raise TimeoutError("statement timeout")

    result = await evaluate_metrics(_jazz_request(metrics=["sum_amount"]), CATALOG, timing_out, guard=_firewall)
    assert result.refusal is not None and str(result.refusal.reason) == "timeout"
    assert result.answer_executions == 1 and len(submitted) == 1  # terminal: no retry
    wire = answer_to_wire(result)
    assert wire == {"status": "refused", "code": "timeout", "answerExecutions": 1, "remoteCancellation": "unproven"}


@pytest.mark.asyncio
async def test_a_deadline_cancels_the_owned_execution_and_reports_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercise cancellation, without a loaded runner spending the budget during binding/compilation.
    # asyncio.wait_for still uses the real event-loop clock to cancel and await the owned execution.
    monkeypatch.setattr(metric_evaluate, "_clock", lambda: 1000.0)
    cancelled = asyncio.Event()

    async def slow(sql: str) -> list[dict[str, object]]:
        try:
            await asyncio.sleep(1)  # Outlasts the 50 ms deadline; finishes in bounded time if cancellation is removed.
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return []

    result = await evaluate_metrics(
        _jazz_request(metrics=["sum_amount"]), CATALOG, slow, guard=_firewall, deadline_s=0.05
    )
    assert cancelled.is_set()  # the owned execution was cancelled and awaited
    assert result.refusal is not None and str(result.refusal.reason) == "timeout"
    assert result.answer_executions == 1 and answer_to_wire(result)["remoteCancellation"] == "unproven"


@pytest.mark.asyncio
async def test_remote_cancellation_is_reported_only_when_the_executor_observed_it() -> None:
    async def cancelled_remotely(sql: str) -> list[dict[str, object]]:
        # An executor that saw the engine cancel the statement says so on the timeout it raises.
        err = TimeoutError("deadline")
        err.remote_cancelled = True  # type: ignore[attr-defined]
        raise err

    result = await evaluate_metrics(_jazz_request(metrics=["sum_amount"]), CATALOG, cancelled_remotely, guard=_firewall)
    assert result.refusal is not None and str(result.refusal.reason) == "timeout"
    assert answer_to_wire(result)["remoteCancellation"] == "observed"


# --- Refusals before execution, with lookups counted apart from executions ----------


@pytest.mark.parametrize(
    ("request_", "stage"),
    [
        ({"entity": "customer", "metrics": ["no_such_metric"]}, "binding"),
        (_jazz_request(metrics=["sum_amount"], groupBy=[{"field": "interests.topic"}]), "composition"),
    ],
)
@pytest.mark.asyncio
async def test_a_refusal_before_execution_counts_lookups_apart_from_executions(request_, stage: str) -> None:
    result, recorder = await _evaluate(request_, [])
    assert result.refusal is not None and recorder.statements == []
    counters = {k: getattr(result, k, None) for k in ("answer_executions", "fallbacks", "name_lookups")}
    assert counters["answer_executions"] == 0 and counters["fallbacks"] == 0, counters
    assert (counters["name_lookups"] or 0) >= 2, (stage, counters)  # the entity and the metric, by name


# --- An engine-side statement timeout is `timeout` ---------------
# Postgres reports statement_timeout as SQLSTATE 57014 (asyncpg QueryCanceledError, wrapped by
# SQLAlchemy as DBAPIError.orig); Trino reports EXCEEDED_TIME_LIMIT. The engine stopped the
# statement itself, so its cancellation is observed.


class _QueryCanceled(Exception):
    sqlstate = "57014"


class _DBAPIError(Exception):
    def __init__(self, orig: Exception) -> None:
        super().__init__(str(orig))
        self.orig = orig


class _TrinoQueryError(Exception):
    error_name = "EXCEEDED_TIME_LIMIT"


def _chained() -> Exception:
    try:
        raise _QueryCanceled("canceling statement due to statement timeout")
    except _QueryCanceled as cause:
        try:
            raise RuntimeError("query failed") from cause
        except RuntimeError as err:
            return err


_ENGINE_TIMEOUTS = {
    "pg_57014": lambda: _QueryCanceled("canceling statement due to statement timeout"),
    "sqlalchemy_wrapped_57014": lambda: _DBAPIError(_QueryCanceled("canceling statement due to statement timeout")),
    "chained_57014": _chained,
    "trino_exceeded_time_limit": lambda: _TrinoQueryError("Query exceeded the maximum execution time limit"),
}


def _raising(make):
    async def execute(sql: str) -> list[dict[str, object]]:
        raise make()

    return execute


@pytest.mark.asyncio
@pytest.mark.parametrize("make", _ENGINE_TIMEOUTS.values(), ids=_ENGINE_TIMEOUTS.keys())
async def test_an_engine_statement_timeout_is_typed_timeout(make) -> None:
    result = await evaluate_metrics(_jazz_request(metrics=["sum_amount"]), CATALOG, _raising(make), guard=_firewall)
    assert result.refusal is not None and result.refusal.reason is RefusalReason.TIMEOUT
    assert result.answer_executions == 1 and result.remote_cancellation == "observed"
    assert answer_to_wire(result)["code"] == "timeout"


class _UndefinedTable(Exception):
    sqlstate = "42P01"


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [lambda: _UndefinedTable("no such table"), lambda: RuntimeError("57014")])
async def test_other_engine_failures_stay_engine_error(make) -> None:
    result = await evaluate_metrics(_jazz_request(metrics=["sum_amount"]), CATALOG, _raising(make), guard=_firewall)
    assert result.refusal is not None and result.refusal.reason is RefusalReason.ENGINE_ERROR
    assert result.answer_executions == 1 and result.remote_cancellation is None
