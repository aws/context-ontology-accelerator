# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A stated threshold binds a number-only metric's one NUMBER parameter, and nothing else."""

from __future__ import annotations

import pytest
from coa_serve.tier1 import fragment_serve
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricDefinition,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
)
from coa_serve.tier1.values import MappingValueResolver

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_SPACE = MemberSpace(
    source_table="customers",
    member_key="c.customer_id",
    dimensions={"city": "c.city"},
    subject=("customer", "customers"),
)


def _defs() -> list[MetricDefinition]:
    frag = FragmentMetric(
        name="big_spenders",
        joins=(
            Join(
                "customer_order_totals",
                "t",
                (JoinOn("t.customer_id", "c.customer_id"),),
                Relationship.ONE_TO_ONE,
            ),
        ),
        filters=(Filter("t.total_amount", Op.GT, param="min_total"),),
        parameters={"min_total": MetricParameter("min_total", ParamType.NUMBER, default=100)},
        presets={"vip": {"min_total": 500}},
    )
    return [
        MetricDefinition(
            metric_id="m1",
            name="big_spenders",
            namespace="ns",
            data_source_id="ds",
            source_table="customers",
            synonyms=["spent", "big spenders"],
            fragment=frag,
            member_space=_SPACE,
        )
    ]


_RESOLVER = MappingValueResolver({"denver": "city", "seattle": "city"})


async def _sql(question: str) -> str | None:
    r = await fragment_serve.resolve_or_decline(question, _defs(), _RESOLVER)
    return getattr(r, "sql", None)


@pytest.mark.parametrize(
    ("question", "bound"),
    [
        ("how many customers spent more than 50", "> 50"),
        ("how many big spenders over 250", "> 250"),
        ("how many big spenders over .99", "> CAST('0.99'"),
        ("how many big spenders in denver over 500", "> 500"),
        ("how many big spenders who spent over 50", "> 50"),
        ("how many big spenders that spent over 50 in denver", "> 50"),
        ("how many big spenders over 50 who spent", "> 50"),
    ],
)
async def test_a_stated_threshold_replaces_the_default(question: str, bound: str) -> None:
    sql = await _sql(question)
    assert sql is not None, f"declined: {question!r}"
    assert f"total_amount {bound}" in sql
    assert sql.count("total_amount >") == 1  # replaces the default, never adds a second filter


async def test_a_decimal_threshold_keeps_its_value() -> None:
    sql = await _sql("how many big spenders over 0.5?")
    assert sql is not None and "'0.5'" in sql and sql.count("total_amount >") == 1


async def test_the_preset_still_binds() -> None:
    sql = await _sql("how many vip big spenders")
    assert sql is not None and "total_amount > 500" in sql


@pytest.mark.parametrize(
    "question",
    [
        "how many big spenders under 50",
        "how many big spenders over -5",
        "how many big spenders over -.5",
        "how many big spenders over +.5",
        "how many big spenders over 40%",
        "how many big spenders with more than 6 orders",
        "how many vip big spenders who spent over 50",
        "how many big spenders over 50 dollars",
        "how many big spenders over 50 percent",
    ],
)
async def test_a_threshold_that_does_not_fit_declines(question: str) -> None:
    assert await _sql(question) is None


async def test_a_negated_copy_is_never_merged_with_a_positive_one() -> None:
    sql = await _sql("how many big spenders but not big spenders over 300")
    assert sql is not None
    assert "EXISTS (SELECT 1 FROM customer_order_totals t_0" in sql and "t_0.total_amount > 100" in sql
    assert "NOT EXISTS (SELECT 1 FROM customer_order_totals t_1" in sql and "t_1.total_amount > 300" in sql
