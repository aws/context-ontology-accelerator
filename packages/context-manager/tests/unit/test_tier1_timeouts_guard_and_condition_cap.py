# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Follow-ups on the tier1 seam."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest
from coa_serve.clients.athena import AthenaQueryError, AthenaTimeoutError
from coa_serve.tier1 import fragment_serve
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.metric_evaluate import answer_to_wire, evaluate_metrics
from coa_serve.tier1.metric_types import (
    ComposeOk,
    ComposeRefusal,
    Condition,
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricDefinition,
    MetricParameter,
    Op,
    ParamType,
    Polarity,
    Read,
    RefusalReason,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.values import MappingValueResolver

from .test_composer import _affinity_to, _call, _soccerfans
from .test_metric_read_sql import CATALOG, JAZZ
from .test_tier1_exact_decimal_literals import _filterable_amount as _filterable_trino

pytestmark = pytest.mark.unit

# One fragment metric over a member space, and the values its question names.
_FRAGMENT_DEFS = [
    MetricDefinition(
        metric_id="m1",
        name="listens_to",
        namespace="sales",
        data_source_id="ds-1",
        source_table="members",
        fragment=FragmentMetric(
            name="listens_to",
            joins=(Join("plays", "p", (JoinOn("p.mid", "m.id"),), Relationship.ONE_TO_MANY),),
            filters=(Filter("p.genre", Op.EQ, param="genre"),),
            parameters={"genre": MetricParameter("genre", ParamType.ENTITY, entity_class="genre")},
        ),
        member_space=MemberSpace(
            source_table="members",
            member_key="m.id",
            dimensions={"country": "m.country", "plan": "m.plan"},
            subject=("members",),
        ),
    )
]
_VALUES = MappingValueResolver({"jazz": "genre", "us": "country"})

_REQUEST = {
    "entity": "customer",
    "segments": [{"segment": "interested_in", "params": {"topic": JAZZ}}],
    "metrics": ["sum_amount"],
}


def _raising(err: BaseException):
    async def execute(sql: str) -> list[dict[str, object]]:
        raise err

    return execute


class _TypedAthenaError(AthenaQueryError):
    def __init__(self, message: str, error_type: str) -> None:
        super().__init__(message)
        self.error_type = error_type


def _athena_time_limit() -> AthenaTimeoutError:
    """What the client raises when Athena's AthenaError.ErrorType says it stopped the query."""
    return AthenaTimeoutError(
        "Athena query q1 FAILED: Query exceeded the maximum execution time limit of 30.00s", remote_cancelled=True
    )


# --- the client's structured time limit is timeout, observed ---------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("err", "cancellation"),
    [
        (_athena_time_limit(), "observed"),
        (AthenaTimeoutError("Athena query q1 timed out after 30s"), "unproven"),  # the client's own poll deadline
    ],
    ids=["athena_time_limit", "client_deadline"],
)
async def test_an_athena_timeout_is_timeout_with_its_cancellation(err: BaseException, cancellation: str) -> None:
    result = await evaluate_metrics(_REQUEST, CATALOG, _raising(err), guard=lambda _s: None)
    assert result.refusal is not None and result.refusal.reason is RefusalReason.TIMEOUT, result.refusal
    assert result.answer_executions == 1
    wire = answer_to_wire(result)
    assert wire["code"] == "timeout" and wire["remoteCancellation"] == cancellation


_TOKEN_IN_TEXT = {
    "echoed_in_a_cast_error": AthenaQueryError(
        "Athena query FAILED: INVALID_CAST_ARGUMENT: Cannot cast 'EXCEEDED_TIME_LIMIT' to DECIMAL(3, 2)"
    ),
    "echoed_in_a_column_name": AthenaQueryError("Athena query FAILED: COLUMN_NOT_FOUND: Column 'EXCEEDED_TIME_LIMIT'"),
    "untyped_reason": AthenaQueryError(
        "Athena query FAILED: EXCEEDED_TIME_LIMIT: Query exceeded the maximum execution time limit of 30.00s"
    ),
    "plain_runtime_error": RuntimeError("EXCEEDED_TIME_LIMIT"),
    "error_type_attribute": _TypedAthenaError("Athena query FAILED: query timed out", "EXCEEDED_TIME_LIMIT"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("err", _TOKEN_IN_TEXT.values(), ids=_TOKEN_IN_TEXT.keys())
async def test_the_time_limit_token_in_text_stays_engine_error(err: BaseException) -> None:
    result = await evaluate_metrics(_REQUEST, CATALOG, _raising(err), guard=lambda _s: None)
    assert result.refusal is not None and result.refusal.reason is RefusalReason.ENGINE_ERROR, result.refusal
    assert result.answer_executions == 1 and "remoteCancellation" not in answer_to_wire(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "err",
    [
        AthenaQueryError("Athena query FAILED: SYNTAX_ERROR: line 1:8"),
        AthenaQueryError("Access denied: outside the namespace"),
    ],
    ids=["syntax_error", "access_denied"],
)
async def test_other_athena_failures_stay_engine_error(err: BaseException) -> None:
    result = await evaluate_metrics(_REQUEST, CATALOG, _raising(err), guard=lambda _s: None)
    assert result.refusal is not None and result.refusal.reason is RefusalReason.ENGINE_ERROR
    assert "remoteCancellation" not in answer_to_wire(result)


# --- the guard registers exactly what the compiler emits -----------------------------

_HEAD = (
    "SELECT SUM(f.amount) AS sum_value, COUNT(f.amount) AS value_count, COUNT(*) AS row_count,"
    " COUNT(DISTINCT f.order_id) AS fact_count\nFROM suite_d_fm.orders f\nWHERE "
)
_ORDERS = "EXISTS (SELECT 1 FROM suite_d_fm.orders s{i} WHERE s{i}.customer_id = f.customer_id)"
_ACCOUNTS = (
    "EXISTS (SELECT 1 FROM suite_d_fm.customers s{i} WHERE s{i}.customer_id = f.customer_id"
    " AND s{i}.account_type = 'customer')"
)


def _trino_filter_sql(literal: str) -> str:
    return _HEAD + f"{_ORDERS.format(i=0)} AND f.amount > {literal}"


@pytest.mark.parametrize(
    "literal", ["CAST('" + "1" * 40 + "' AS DECIMAL(40, 0))", "CAST('0.5' AS DECIMAL(39, 1))"], ids=["p40", "p39"]
)
def test_the_trino_guard_refuses_a_decimal_wider_than_38(literal: str) -> None:
    catalog = _filterable_trino()
    assert measure_shape_error(_trino_filter_sql("CAST('0.5' AS DECIMAL(1, 1))"), catalog, dialect="TRINO") is None
    assert measure_shape_error(_trino_filter_sql(literal), catalog, dialect="TRINO") is not None


def test_the_guard_refuses_an_exclusion_beside_an_or_group() -> None:
    sql = _HEAD + f"({_ORDERS.format(i=0)} OR {_ORDERS.format(i=1)}) AND NOT {_ACCOUNTS.format(i=2)}"
    assert measure_shape_error(sql, CATALOG) is not None


def test_the_guard_keeps_an_and_ed_exclusion_beside_a_positive_segment() -> None:
    sql = _HEAD + f"{_ORDERS.format(i=0)} AND NOT {_ACCOUNTS.format(i=1)}"
    assert measure_shape_error(sql, CATALOG) is None


# --- the condition cap and COA_ALLOW_EXCLUSION hold on every path, NL included -------

_NL_JAZZ = Condition(_affinity_to(), {"topic": "jazz"})
_NL_MOMS = Condition(_soccerfans(), {})


def _excluded(c: Condition) -> Condition:
    return dataclasses.replace(c, polarity=Polarity.EXCLUDE)


def test_compose_refuses_more_conditions_than_the_cap() -> None:
    refused = compose(_call(*[_NL_JAZZ] * 9, read=Read.COUNT))
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_COMPOSITION, refused


def test_compose_refuses_an_exclusion_when_the_flag_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COA_ALLOW_EXCLUSION", "off")
    refused = compose(_call(_NL_JAZZ, _excluded(_NL_MOMS), read=Read.COUNT))
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_FEATURE, refused


def test_compose_keeps_the_nl_paths_zero_and_lone_negation_shapes() -> None:
    assert isinstance(compose(_call(read=Read.COUNT)), ComposeOk)  # "how many members": every member
    assert isinstance(compose(_call(_excluded(_NL_MOMS), read=Read.COUNT)), ComposeOk)  # "not soccer fans"
    assert isinstance(compose(_call(*[_NL_JAZZ] * 8, read=Read.COUNT)), ComposeOk)


@pytest.mark.parametrize("shape", ["nine_conditions", "exclusion_flag_off"])
def test_the_nl_fragment_path_declines_beyond_the_cap_or_flag(monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    if shape == "nine_conditions":
        shaped = _call(*[_NL_JAZZ] * 9, read=Read.COUNT)
    else:
        monkeypatch.setenv("COA_ALLOW_EXCLUSION", "off")
        shaped = _call(_NL_JAZZ, _excluded(_NL_MOMS), read=Read.COUNT)

    class _Shaped:
        async def match(self, *_args: object) -> ResolvedCall:
            return shaped

    question = "how many members in the us listen to jazz"
    declined = asyncio.run(
        fragment_serve.resolve_or_decline(question, list(_FRAGMENT_DEFS), _VALUES, matcher=_Shaped())
    )
    assert isinstance(declined, fragment_serve.FragmentDecline), declined


def test_the_nl_fragment_path_still_composes_a_question() -> None:
    question = "how many members in the us listen to jazz"
    resolved = asyncio.run(fragment_serve.resolve_or_decline(question, list(_FRAGMENT_DEFS), _VALUES))
    assert isinstance(resolved, fragment_serve.FragmentResolution) and "EXISTS" in resolved.sql, resolved
