# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On SQL, result cells decode by the SQL_KEY identity kind, never through IRI strings.

Group keys keep the engine-native type and value, in the decoded answer and on the wire; a key
that looks like an IRI stays the engine's string. Count cells are accepted only as non-negative
integers; any other cell is a malformed result after its one execution.
"""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest
from coa_serve.tier1.measure_decode import GroupValue, MetricAnswer, decode_rows
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_evaluate import EvaluateResult, answer_to_wire
from coa_serve.tier1.metric_types import MEMBER_COUNT, BoundSegment, ComposeRefusal, MetricRead, RefusalReason

from .test_metric_read_sql import CATALOG, JAZZ

pytestmark = pytest.mark.unit

_JAZZ = BoundSegment("interested_in", {"topic": JAZZ, "threshold": 0.5, "evidence": "observed"})
_IRI_LIKE = "https://example.test/suite-d/id/region/east"


def _compiled(metric: str, **kw) -> CompiledRead:
    compiled = compile_read(MetricRead("customer", metric, segments=(_JAZZ,), **kw), CATALOG)
    assert isinstance(compiled, CompiledRead), compiled
    return compiled


def _member_groups(*keys: object) -> list[dict[str, object]]:
    total = {"is_total": 1, "group_key": None, "member_count": len(keys)}
    return [total, *({"is_total": 0, "group_key": k, "member_count": 1} for k in keys)]


@pytest.mark.parametrize(
    "key", [7, -3, Decimal("7.50"), _IRI_LIKE, "7", datetime.date(2026, 9, 1)], ids=lambda k: type(k).__name__
)
def test_sql_key_member_type_not_coerced(key: object) -> None:
    answer = decode_rows(_compiled(MEMBER_COUNT, group_by="customers.region"), _member_groups(key))
    assert answer == MetricAnswer(groups=(GroupValue(key, 1),))
    assert isinstance(answer, MetricAnswer) and answer.groups is not None
    assert type(answer.groups[0].key) is type(key)


@pytest.mark.parametrize("key", [7, _IRI_LIKE, "7"], ids=["int", "iri_like_str", "numeric_str"])
def test_wire_group_keys_keep_the_engine_type(key: object) -> None:
    compiled = _compiled(MEMBER_COUNT, group_by="customers.region")
    answer = decode_rows(compiled, _member_groups(key))
    assert isinstance(answer, MetricAnswer)
    wire = answer_to_wire(EvaluateResult(answer, None, 1, compiled.sql, compiled))
    [group] = wire["groups"]
    assert group["key"] == key and type(group["key"]) is type(key)


_NOT_COUNTS = [True, 2.0, "2", Decimal("2"), -1, None]


@pytest.mark.parametrize("cell", _NOT_COUNTS, ids=repr)
def test_an_ungrouped_member_count_cell_must_be_an_integer(cell: object) -> None:
    answer = decode_rows(_compiled(MEMBER_COUNT), [{"member_count": cell}])
    assert isinstance(answer, ComposeRefusal) and answer.reason is RefusalReason.MALFORMED_RESULT


@pytest.mark.parametrize("cell", _NOT_COUNTS, ids=repr)
def test_a_grouped_member_count_cell_must_be_an_integer(cell: object) -> None:
    rows = [
        {"is_total": 1, "group_key": None, "member_count": 1},
        {"is_total": 0, "group_key": "East", "member_count": cell},
    ]
    answer = decode_rows(_compiled(MEMBER_COUNT, group_by="customers.region"), rows)
    assert isinstance(answer, ComposeRefusal) and answer.reason is RefusalReason.MALFORMED_RESULT


@pytest.mark.parametrize("cell", _NOT_COUNTS, ids=repr)
def test_a_measure_count_cell_must_be_an_integer(cell: object) -> None:
    answer = decode_rows(_compiled("order_count"), [{"fact_count": cell, "row_count": 1}])
    assert isinstance(answer, ComposeRefusal) and answer.reason is RefusalReason.MALFORMED_RESULT


def test_an_integer_count_cell_is_the_answer() -> None:
    assert decode_rows(_compiled(MEMBER_COUNT), [{"member_count": 4}]) == MetricAnswer(value=4)
    assert decode_rows(_compiled("order_count"), [{"fact_count": 4, "row_count": 4}]) == MetricAnswer(value=4)
