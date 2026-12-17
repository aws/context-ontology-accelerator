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
    Polarity,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.value_index import build_resolver

pytestmark = pytest.mark.unit

_ORDERS = Join("orders", "o", (JoinOn("o.customer_id", "c.customer_id"),), Relationship.ONE_TO_MANY)


def _metric(name: str, join: Join, column: str, param: str, cls: str) -> FragmentMetric:
    return FragmentMetric(
        name=name,
        joins=(_ORDERS, join),
        filters=(Filter(column, Op.EQ, param=param),),
        parameters={param: MetricParameter(param, ParamType.ENTITY, entity_class=cls)},
    )


_BOUGHT = _metric(
    "bought_category",
    Join("items", "i", (JoinOn("i.order_id", "o.order_id"),), Relationship.ONE_TO_MANY),
    "i.category",
    "category",
    "category",
)
_PAID = _metric(
    "paid_with",
    Join("payments", "pay", (JoinOn("pay.order_id", "o.order_id"),), Relationship.ONE_TO_MANY),
    "pay.payment_type",
    "payment_type",
    "payment_type",
)
_REVIEWED = _metric(
    "gave_review_score",
    Join("reviews", "r", (JoinOn("r.order_id", "o.order_id"),), Relationship.ONE_TO_MANY),
    "r.review_score",
    "score",
    "review_score",
)
_STATUS = FragmentMetric(
    name="has_order_status",
    joins=(_ORDERS,),
    filters=(Filter("o.order_status", Op.EQ, param="status"),),
    parameters={"status": MetricParameter("status", ParamType.ENTITY, entity_class="order_status")},
)
_SPACE = MemberSpace(
    source_table="customers",
    member_key="c.customer_unique_id",
    dimensions={"city": "c.customer_city", "country": "c.country"},
    subject=("customers",),
)
_VALUES = {
    **dict.fromkeys(
        (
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
        ),
        "category",
    ),
    **dict.fromkeys(("boleto", "voucher", "credit_card", "not_defined"), "payment_type"),
    **dict.fromkeys(("delivered", "canceled"), "order_status"),
    **dict.fromkeys(("alto alegre", "sao pedro do butia"), "city"),
    **dict.fromkeys(("us", "canada", "germany"), "country"),
    1: "review_score",
}


def _registry() -> MetricRegistry:
    by_class: dict[str, set[object]] = {}
    for value, cls in _VALUES.items():
        by_class.setdefault(cls, set()).add(value)
    reg = MetricRegistry(_SPACE, build_resolver(by_class))  # the production resolver (folded surfaces)
    for m in (_BOUGHT, _PAID, _REVIEWED, _STATUS):
        reg.add(m)
    return reg


def _conds(sentence: str) -> list[tuple[str, object, str]]:
    r = match(sentence, _registry())
    assert isinstance(r, ResolvedCall), r
    out = []
    for c in r.conditions:
        for f in c.metric.filters:
            out.append((f.column, c.params.get(f.param) if f.param else f.value, c.polarity.name))
    return sorted(out, key=str)


@pytest.mark.parametrize(
    "sentence,value",
    [
        ("how many customers bought arts and craftmanship", "arts_and_craftmanship"),  # "and" inside
        (
            "how many customers bought kitchen dining laundry garden furniture",
            "kitchen_dining_laundry_garden_furniture",
        ),
        ("how many customers bought books general interest", "books_general_interest"),  # tagged JJS when merged
    ],
)
def test_values_are_matched_before_parsing(sentence: str, value: str) -> None:
    assert _conds(sentence) == [("i.category", value, "INCLUDE")]


def test_value_spanning_a_function_word_in_a_city() -> None:
    assert ("c.customer_city", "sao pedro do butia", "INCLUDE") in _conds(
        "how many customers in sao pedro do butia bought toys"
    )


def test_negation_word_inside_a_value_is_not_a_negation() -> None:
    assert _conds("customers who paid with not defined") == [("pay.payment_type", "not_defined", "INCLUDE")]


def test_elliptical_but_not_is_still_an_exclusion() -> None:
    # The parser labels this "not" `conj` (no verb to attach to); Polarity=Neg still marks it.
    assert ("i.category", "housewares", "EXCLUDE") in _conds(
        "how many customers bought fashio female clothing but not housewares"
    )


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


def test_exclusion_word_covers_both_coordinated_values() -> None:
    conds = _conds("customers excluding the us and canada who bought toys")
    assert ("c.country", "us", "EXCLUDE") in conds and ("c.country", "canada", "EXCLUDE") in conds
    assert ("i.category", "toys", "INCLUDE") in conds


def test_a_new_predicate_ends_the_negation_scope() -> None:
    assert _conds("customers who didn't buy toys but bought baby") == [
        ("i.category", "baby", "INCLUDE"),
        ("i.category", "toys", "EXCLUDE"),
    ]


def test_negated_value_of_a_named_fact_is_not_bare_existence() -> None:
    # Was: "has no reviews at all" AND "gave a score of 1".
    assert _conds("customers who never gave a review score of 1") == [("r.review_score", 1, "EXCLUDE")]


def test_relative_clause_hung_on_a_value_is_not_a_fact_negation() -> None:
    # The parser attaches "who never bought" to the city; the city is not a schema fact.
    assert ("i.category", "home_confort", "EXCLUDE") in _conds(
        "count customers in alto alegre who never bought home confort"
    )


def test_polarity_is_exclude_for_the_negated_condition_only() -> None:
    r = match("customers who never paid with boleto and bought toys", _registry())
    # "and BOUGHT" is a new predicate, so the scope ends at boleto.
    assert isinstance(r, ResolvedCall), r
    by_metric = {c.metric.name: c.polarity for c in r.conditions}
    assert by_metric == {"paid_with": Polarity.EXCLUDE, "bought_category": Polarity.INCLUDE}
