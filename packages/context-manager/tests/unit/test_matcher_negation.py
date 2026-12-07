# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Negation scope, coordination, and values matched before parsing.

Every sentence here was a silent wrong answer or a needless decline in the evaluations
(templates over the real Olist values, and two negation sets written blind by agents that
never saw the matcher). Negation and conjunctions are read from spaCy's model features
(dependency label, Polarity morphology, POS) — no English word lists in the matcher.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.spacy.matcher import MetricRegistry, match
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.value_index import build_resolver

pytestmark = pytest.mark.unit

_ORDERS = Join("orders", "o", (JoinOn("o.customer_id", "c.customer_id"),), Relationship.ONE_TO_MANY)


def _metric(name: str, column: str, param: str, cls: str, *joins: Join) -> FragmentMetric:
    return FragmentMetric(
        name=name,
        joins=(_ORDERS, *joins),
        filters=(Filter(column, Op.EQ, param=param),),
        parameters={param: MetricParameter(param, ParamType.ENTITY, entity_class=cls)},
    )


def _per_order(table: str, alias: str) -> Join:
    return Join(table, alias, (JoinOn(f"{alias}.order_id", "o.order_id"),), Relationship.ONE_TO_MANY)


_METRICS = (
    _metric("bought_category", "i.category", "category", "category", _per_order("items", "i")),
    _metric("paid_with", "pay.payment_type", "payment_type", "payment_type", _per_order("payments", "pay")),
    _metric("gave_review_score", "r.review_score", "score", "review_score", _per_order("reviews", "r")),
    _metric("has_order_status", "o.order_status", "status", "order_status"),
)
_SPACE = MemberSpace(
    source_table="customers",
    member_key="c.customer_unique_id",
    dimensions={"city": "c.customer_city", "country": "c.country"},
    subject=("customers",),
)
_VALUES_BY_CLASS: dict[str, set[object]] = {
    "category": {
        "toys",
        "baby",
        "auto",
        "housewares",
        "music",
        "fashio_female_clothing",
        "arts_and_craftmanship",
        "kitchen_dining_laundry_garden_furniture",
        "books_general_interest",
        "home_confort",
    },
    "payment_type": {"boleto", "voucher", "credit_card", "not_defined"},
    "order_status": {"delivered", "canceled"},
    "city": {"alto alegre", "sao pedro do butia"},
    "country": {"us", "canada", "germany"},
    "review_score": {1},
}


def _registry() -> MetricRegistry:
    reg = MetricRegistry(_SPACE, build_resolver(_VALUES_BY_CLASS))  # the production resolver (folded surfaces)
    for m in _METRICS:
        reg.add(m)
    return reg


def _conds(sentence: str) -> list[tuple[str, object, str]]:
    r = match(sentence, _registry())
    assert isinstance(r, ResolvedCall), r
    out = [
        (f.column, c.params.get(f.param) if f.param else f.value, c.polarity.name)
        for c in r.conditions
        for f in c.metric.filters
    ]
    return sorted(out, key=str)


@pytest.mark.parametrize(
    "sentence,expected",
    [
        # values are matched before parsing
        (
            "how many customers bought arts and craftmanship",
            [("i.category", "arts_and_craftmanship", "INCLUDE")],
        ),  # "and" inside
        (
            "how many customers bought kitchen dining laundry garden furniture",
            [("i.category", "kitchen_dining_laundry_garden_furniture", "INCLUDE")],
        ),
        (
            "how many customers bought books general interest",  # tagged JJS when merged
            [("i.category", "books_general_interest", "INCLUDE")],
        ),
        (
            "how many customers in sao pedro do butia bought toys",  # a value spanning a function word
            [("c.customer_city", "sao pedro do butia", "INCLUDE"), ("i.category", "toys", "INCLUDE")],
        ),
        # a negation word inside a value is not a negation
        ("customers who paid with not defined", [("pay.payment_type", "not_defined", "INCLUDE")]),
        # elliptical "but not": the parser labels it `conj` (no verb to attach to); Polarity=Neg still marks it
        (
            "how many customers bought fashio female clothing but not housewares",
            [("i.category", "fashio_female_clothing", "INCLUDE"), ("i.category", "housewares", "EXCLUDE")],
        ),
        # the exclusion word covers both coordinated values
        (
            "customers excluding the us and canada who bought toys",
            [("c.country", "canada", "EXCLUDE"), ("c.country", "us", "EXCLUDE"), ("i.category", "toys", "INCLUDE")],
        ),
        # a new predicate ends the negation scope
        (
            "customers who didn't buy toys but bought baby",
            [("i.category", "baby", "INCLUDE"), ("i.category", "toys", "EXCLUDE")],
        ),
        (
            "customers who never paid with boleto and bought toys",
            [("i.category", "toys", "INCLUDE"), ("pay.payment_type", "boleto", "EXCLUDE")],
        ),
        # Was: "has no reviews at all" AND "gave a score of 1".
        ("customers who never gave a review score of 1", [("r.review_score", 1, "EXCLUDE")]),
        # The parser attaches "who never bought" to the city; the city is not a schema fact.
        (
            "count customers in alto alegre who never bought home confort",
            [("c.customer_city", "alto alegre", "INCLUDE"), ("i.category", "home_confort", "EXCLUDE")],
        ),
    ],
)
def test_conditions(sentence: str, expected: list) -> None:
    assert _conds(sentence) == expected


@pytest.mark.parametrize(
    "sentence",
    [
        "which customers didn't buy toys and baby",  # neither, or not both?
        "customers who didn't buy both toys and baby",
        "all customers except those who bought auto and paid with boleto",  # excludes the PAIR → needs OR
        "customers who have orders that are not delivered",  # an order whose status isn't X
    ],
)
def test_negation_scope_that_needs_or_or_is_ambiguous_declines(sentence: str) -> None:
    assert isinstance(match(sentence, _registry()), MatchDecline)
