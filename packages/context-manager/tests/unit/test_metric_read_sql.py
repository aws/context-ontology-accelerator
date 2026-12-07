# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fact-grain SQL for metric reads: six aggregates, EXISTS segments, declared joins only.

The catalog covers customer and order records: orders is the
fact dataset, many->one to customers; interests (C1 has two jazz rows) and order_items are
many->one to customers and orders; reach_events has no relationship.
"""

from __future__ import annotations

import dataclasses
from decimal import Decimal

import pytest
import sqlglot
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import (
    BoundSegment,
    ComposeRefusal,
    Dataset,
    DatasetField,
    DatasetRelationship,
    Filter,
    MandatoryFilter,
    MeasureAgg,
    MeasureCatalog,
    MeasureEntity,
    MetricDefinitionRead,
    MetricParameter,
    MetricRead,
    Op,
    ParamType,
    QueryFilter,
    RefusalReason,
    SegmentDefinition,
)
from sqlglot import exp

pytestmark = pytest.mark.unit

JAZZ = "https://example.test/suite-d/id/topic/jazz"
P1 = "https://example.test/suite-d/id/product/P1"


def _fields(*specs: DatasetField) -> dict[str, DatasetField]:
    return {f.name: f for f in specs}


_DATASETS = {
    "customers": Dataset(
        "customers",
        "suite_d_fm.customers",
        ("customer_id",),
        _fields(
            DatasetField("customer_id", "string"),
            DatasetField("region", "string", dimension=True, filterable=True),
            DatasetField("credit", "decimal", scale=2),
            DatasetField("account_type", "string"),
        ),
    ),
    "interests": Dataset(
        "interests",
        "suite_d_fm.interests",
        ("interest_id",),
        _fields(
            DatasetField("customer_id", "string"),
            DatasetField("topic", "iri", dimension=True, multi_valued=True),
            DatasetField("score", "decimal"),
            DatasetField("evidence", "string"),
        ),
    ),
    "orders": Dataset(
        "orders",
        "suite_d_fm.orders",
        ("order_id",),
        _fields(
            DatasetField("order_id", "string"),
            DatasetField("customer_id", "string"),
            DatasetField("product", "iri", filterable=True),
            DatasetField("amount", "decimal", scale=2),
            DatasetField("channel", "string", dimension=True),
            DatasetField("order_kind", "string"),
            DatasetField("order_ts", "dateTime", dimension=True, is_time=True),
            DatasetField("store_id", "string"),
            DatasetField("weight", "double"),
        ),
    ),
    "order_items": Dataset(
        "order_items",
        "suite_d_fm.order_items",
        ("item_id",),
        _fields(DatasetField("order_id", "string"), DatasetField("category", "string", dimension=True)),
    ),
    "stores": Dataset(
        "stores", "suite_d_fm.stores", ("store_id",), _fields(DatasetField("manager_customer_id", "string"))
    ),
    "reach_events": Dataset(
        "reach_events",
        "suite_d_fm.reach_events",
        ("event_id",),
        _fields(DatasetField("customer_id", "string"), DatasetField("campaign", "string", dimension=True)),
    ),
    "patients": Dataset("patients", "suite_d_fm.patients", ("patient_id",)),
    "patient_labs": Dataset(
        "patient_labs",
        "suite_d_fm.patient_labs",
        ("lab_id",),
        _fields(DatasetField("patient_id", "string"), DatasetField("ra", "string")),
    ),
}


def _rel(name: str, many: str, one: str, col: str, to_col: str | None = None) -> DatasetRelationship:
    return DatasetRelationship(name, many, one, (col,), (to_col or col,))


_RELATIONSHIPS = (
    _rel("orders_to_customers", "orders", "customers", "customer_id"),
    _rel("interests_to_customers", "interests", "customers", "customer_id"),
    _rel("order_items_to_orders", "order_items", "orders", "order_id"),
    _rel("patient_labs_to_patients", "patient_labs", "patients", "patient_id"),
)

_INTERESTED_IN = SegmentDefinition(
    "interested_in",
    dataset="interests",
    entity="customer",
    filters=(
        Filter("interests.topic", Op.EQ, param="topic"),
        Filter("interests.score", Op.GTE, param="threshold"),
        Filter("interests.evidence", Op.EQ, param="evidence"),
    ),
    parameters={
        "topic": MetricParameter("topic", ParamType.ENTITY),
        "threshold": MetricParameter("threshold", ParamType.NUMBER, default="0.5", minimum=0, maximum=1),
        "evidence": MetricParameter(
            "evidence", ParamType.ENUM, default="observed", allowed_values=("observed", "modeled")
        ),
    },
)
_SEGMENTS = {
    "interested_in": _INTERESTED_IN,
    "buyers": SegmentDefinition("buyers", dataset="orders", entity="customer"),
    "account_type_is": SegmentDefinition(
        "account_type_is",
        dataset="customers",
        entity="customer",
        filters=(Filter("customers.account_type", Op.EQ, param="kind"),),
        parameters={"kind": MetricParameter("kind", ParamType.ENUM, allowed_values=("customer", "test"))},
    ),
    "order_kind_is": SegmentDefinition(
        "order_kind_is",
        dataset="orders",
        filters=(Filter("orders.order_kind", Op.EQ, param="kind"),),
        parameters={"kind": MetricParameter("kind", ParamType.ENUM, allowed_values=("sale", "staff_comp"))},
    ),
    "order_product": SegmentDefinition(
        "order_product",
        dataset="orders",
        filters=(Filter("orders.product", Op.EQ, param="product"),),
        parameters={"product": MetricParameter("product", ParamType.ENTITY)},
    ),
    "normal_rheumatoid_factor": SegmentDefinition(
        "normal_rheumatoid_factor",
        dataset="patient_labs",
        entity="patient",
        filters=(Filter("patient_labs.ra", Op.EQ, value="-"),),
    ),
}


def _metric(name: str, agg: MeasureAgg, column: str | None = "orders.amount", **kw) -> MetricDefinitionRead:
    return MetricDefinitionRead(name, kw.pop("dataset", "orders"), agg, column, **kw)


_METRICS = {
    m.name: m
    for m in (
        _metric("sum_amount", MeasureAgg.SUM),
        _metric("avg_amount", MeasureAgg.AVG),
        _metric("min_amount", MeasureAgg.MIN),
        _metric("max_amount", MeasureAgg.MAX),
        _metric("order_count", MeasureAgg.COUNT, None),
        _metric("product_count", MeasureAgg.COUNT_DISTINCT, "orders.product"),
        _metric("sum_weight", MeasureAgg.SUM, "orders.weight"),
        _metric("avg_weight", MeasureAgg.AVG, "orders.weight"),
        _metric("min_weight", MeasureAgg.MIN, "orders.weight"),
        _metric("credit_via_orders", MeasureAgg.SUM, "customers.credit"),
        _metric("customer_credit", MeasureAgg.SUM, "customers.credit", dataset="customers"),
        _metric("avg_spend_per_member", MeasureAgg.AVG, grain="MEMBER"),
        _metric("reach_count", MeasureAgg.COUNT, None, dataset="reach_events"),
        _metric("sum_amount_regiononly", MeasureAgg.SUM, allowed_dimensions=("customers.region",)),
        _metric("sum_amount_p1", MeasureAgg.SUM, filters=(MandatoryFilter("order_product", {"product": P1}),)),
        _metric(
            "revenue",
            MeasureAgg.SUM,
            filters=(
                MandatoryFilter("account_type_is", {"kind": "customer"}),
                MandatoryFilter("order_kind_is", {"kind": "sale"}),
            ),
        ),
    )
}

CATALOG = MeasureCatalog(
    entities={
        "customer": MeasureEntity("customer", "customers", "customer_id"),
        "patient": MeasureEntity("patient", "patients", "patient_id"),
    },
    datasets=_DATASETS,
    relationships=_RELATIONSHIPS,
    segments=_SEGMENTS,
    metrics=_METRICS,
)

_JAZZ = BoundSegment("interested_in", {"topic": JAZZ, "threshold": 0.5, "evidence": "observed"})
_BUYERS = BoundSegment("buyers")


def _read(metric: str, *segments: BoundSegment, **kw) -> MetricRead:
    return MetricRead("customer", metric, segments=segments, **kw)


def _compiled(read: MetricRead, catalog: MeasureCatalog = CATALOG) -> CompiledRead:
    compiled = compile_read(read, catalog)
    assert isinstance(compiled, CompiledRead), compiled
    assert len(sqlglot.parse(compiled.sql, read="postgres")) == 1
    return compiled


def _refused(read: MetricRead, catalog: MeasureCatalog = CATALOG) -> RefusalReason:
    compiled = compile_read(read, catalog)
    assert isinstance(compiled, ComposeRefusal), compiled
    return compiled.reason


# --- FROM the base dataset, each segment one EXISTS on the entity key ------------


def test_jazz_sum_is_from_the_base_dataset_with_one_exists_on_the_entity_key() -> None:
    sql = _compiled(_read("sum_amount", _JAZZ)).sql
    assert sql == (
        "SELECT SUM(f.amount) AS sum_value, COUNT(f.amount) AS value_count, COUNT(*) AS row_count,"
        " COUNT(DISTINCT f.order_id) AS fact_count\n"
        "FROM suite_d_fm.orders f\n"
        "WHERE EXISTS (SELECT 1 FROM suite_d_fm.interests s0 WHERE s0.customer_id = f.customer_id"
        " AND s0.topic = 'https://example.test/suite-d/id/topic/jazz' AND s0.score >= 0.5"
        " AND s0.evidence = 'observed')"
    )
    tree = sqlglot.parse_one(sql, read="postgres")
    outer = {t.name for t in tree.find_all(exp.Table) if t.find_ancestor(exp.Exists) is None}
    assert outer == {"orders"}
    assert len(list(tree.find_all(exp.Exists))) == 1


def test_segment_on_the_entity_dataset_correlates_on_its_key() -> None:
    kind = BoundSegment("account_type_is", {"kind": "customer"})
    sql = _compiled(_read("sum_amount", kind)).sql
    assert (
        "EXISTS (SELECT 1 FROM suite_d_fm.customers s0 WHERE s0.customer_id = f.customer_id"
        " AND s0.account_type = 'customer')" in sql
    )


def test_metric_on_the_entity_dataset_correlates_segments_on_the_entity_key() -> None:
    # The positive form: credit summed over customers with the placed-orders segment.
    sql = _compiled(_read("customer_credit", _BUYERS)).sql
    assert "FROM suite_d_fm.customers f" in sql
    assert "EXISTS (SELECT 1 FROM suite_d_fm.orders s0 WHERE s0.customer_id = f.customer_id)" in sql


def test_compiled_text_is_independent_of_segment_order() -> None:
    forward = _compiled(_read("sum_amount", _BUYERS, _JAZZ, group_by="customers.region")).sql
    reverse = _compiled(_read("sum_amount", _JAZZ, _BUYERS, group_by="customers.region")).sql
    assert forward == reverse


# --- the six aggregates ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("metric", "projection"),
    [
        ("order_count", "COUNT(DISTINCT f.order_id) AS fact_count"),
        ("product_count", "COUNT(DISTINCT f.product) AS distinct_count, COUNT(DISTINCT f.order_id) AS fact_count"),
        (
            "avg_amount",
            "SUM(f.amount) AS sum_value, COUNT(f.amount) AS value_count, COUNT(*) AS row_count,"
            " COUNT(DISTINCT f.order_id) AS fact_count",
        ),
        ("min_amount", "MIN(f.amount) AS min_value, COUNT(*) AS row_count, COUNT(DISTINCT f.order_id) AS fact_count"),
        ("max_amount", "MAX(f.amount) AS max_value, COUNT(*) AS row_count, COUNT(DISTINCT f.order_id) AS fact_count"),
    ],
)
def test_aggregate_cells(metric: str, projection: str) -> None:
    sql = _compiled(_read(metric, _JAZZ)).sql
    assert sql.startswith(f"SELECT {projection}\nFROM suite_d_fm.orders f\n")
    assert "DISTINCT f.amount" not in sql  # never SUM/AVG(DISTINCT value)


@pytest.mark.parametrize("metric", ["sum_weight", "avg_weight"])
def test_sum_and_avg_over_an_inexact_type_are_refused(metric: str) -> None:
    assert _refused(_read(metric, _JAZZ)) is RefusalReason.INEXACT_MEASURE_TYPE


def test_min_over_an_inexact_type_is_admitted() -> None:
    assert _compiled(_read("min_weight", _JAZZ)).sql.startswith("SELECT MIN(f.weight) AS min_value")


def test_member_grain_is_unsupported_in_release_one() -> None:
    assert _refused(_read("avg_spend_per_member", _JAZZ)) is RefusalReason.UNSUPPORTED_FEATURE


# --- mandatory filters ------------------------------------------------


def test_row_scope_mandatory_filter_is_a_where_term_on_the_base_rows() -> None:
    sql = _compiled(_read("sum_amount_p1", _BUYERS)).sql
    assert "WHERE f.product = 'https://example.test/suite-d/id/product/P1' AND EXISTS (" in sql


def test_entity_mandatory_filter_is_an_exists_anded_with_caller_segments() -> None:
    sql = _compiled(_read("revenue", _JAZZ)).sql
    assert "f.order_kind = 'sale'" in sql
    assert "s0.account_type = 'customer'" in sql or "m0.account_type = 'customer'" in sql
    assert sql.count("EXISTS (") == 2


# --- fan-out and reachability ---------------------


def test_measure_field_off_the_base_dataset_is_refused() -> None:
    assert _refused(_read("credit_via_orders", _BUYERS)) is RefusalReason.FAN_OUT_REFUSED


@pytest.mark.parametrize(
    ("metric", "field", "reason"),
    [
        ("sum_amount", "order_items.category", RefusalReason.FAN_OUT_REFUSED),
        ("sum_amount", "interests.topic", RefusalReason.FAN_OUT_REFUSED),
        ("sum_amount", "reach_events.campaign", RefusalReason.UNREACHABLE_DIMENSION),
        ("sum_amount", "customers.credit", RefusalReason.UNDECLARED_DIMENSION),
        ("sum_amount", "customers.nosuch", RefusalReason.UNDECLARED_DIMENSION),
        # a multi-valued dimension refuses every aggregate
        *[
            (m, "interests.topic", RefusalReason.FAN_OUT_REFUSED)
            for m in ("min_amount", "order_count", "product_count")
        ],
        # sum_amount here declares no time dimension or timezone, so a time grouping cannot be truncated.
        pytest.param(
            "sum_amount", "orders.order_ts", RefusalReason.TIME_NOT_QUERYABLE, id="time-field-needs-a-timezone"
        ),
    ],
)
def test_group_by_refusals(metric: str, field: str, reason: RefusalReason) -> None:
    assert _refused(_read(metric, _BUYERS, group_by=field)) is reason


def test_allowed_dimensions_narrow_the_dimension_set() -> None:
    narrowed = _read("sum_amount_regiononly", _BUYERS, group_by="orders.channel")
    assert _refused(narrowed) is RefusalReason.UNDECLARED_DIMENSION
    assert _compiled(dataclasses.replace(narrowed, group_by="customers.region"))


def test_two_paths_to_a_dataset_are_ambiguous() -> None:
    extra = (
        _rel("orders_to_stores", "orders", "stores", "store_id"),
        _rel("stores_to_customers", "stores", "customers", "manager_customer_id", "customer_id"),
    )
    amb = dataclasses.replace(CATALOG, relationships=CATALOG.relationships + extra)
    assert _refused(_read("sum_amount", _BUYERS, group_by="customers.region"), amb) is RefusalReason.AMBIGUOUS_JOIN_PATH


def test_undeclared_cardinality_fails_closed() -> None:
    rels = tuple(
        dataclasses.replace(r, cardinality=None) if r.name == "orders_to_customers" else r
        for r in CATALOG.relationships
    )
    nocard = dataclasses.replace(CATALOG, relationships=rels)
    assert _refused(_read("sum_amount", _BUYERS, group_by="customers.region"), nocard) is RefusalReason.FAN_OUT_REFUSED
    assert _refused(_read("sum_amount", _JAZZ), nocard) is RefusalReason.FAN_OUT_REFUSED


def test_undeclared_fact_identity_is_refused() -> None:
    nopk = dataclasses.replace(
        CATALOG, datasets={**CATALOG.datasets, "orders": dataclasses.replace(_DATASETS["orders"], primary_key=())}
    )
    assert _refused(_read("sum_amount", _JAZZ), nopk) is RefusalReason.MISSING_DECLARATION


def test_segment_on_another_entity_is_incompatible() -> None:
    other = BoundSegment("normal_rheumatoid_factor")
    assert _refused(_read("sum_amount", other)) is RefusalReason.INCOMPATIBLE_MEMBER
    assert _refused(_read("sum_amount", _JAZZ, other)) is RefusalReason.INCOMPATIBLE_MEMBER


def test_metric_on_a_dataset_without_a_relationship_is_unreachable() -> None:
    # The declared relationship governs: same entity, but no declared relationship from reach_events.
    assert _refused(_read("reach_count", _JAZZ)) is RefusalReason.UNREACHABLE_DIMENSION
    reach = _rel("reach_events_to_customers", "reach_events", "customers", "customer_id")
    declared = dataclasses.replace(CATALOG, relationships=CATALOG.relationships + (reach,))
    assert _compiled(_read("reach_count", _JAZZ), declared).sql.startswith("SELECT COUNT(DISTINCT f.event_id)")


# --- grouped reads --------------------------------


def test_grouped_sum_is_one_grouping_sets_statement_with_the_total_row_first() -> None:
    compiled = _compiled(_read("sum_amount", _JAZZ, group_by="customers.region"))
    assert compiled.sql == (
        "SELECT GROUPING(j0.region) AS is_total, j0.region AS group_key, SUM(f.amount) AS sum_value,"
        " COUNT(f.amount) AS value_count, COUNT(*) AS row_count, COUNT(DISTINCT f.order_id) AS fact_count\n"
        "FROM suite_d_fm.orders f\n"
        "LEFT JOIN suite_d_fm.customers j0 ON j0.customer_id = f.customer_id\n"
        "WHERE EXISTS (SELECT 1 FROM suite_d_fm.interests s0 WHERE s0.customer_id = f.customer_id"
        " AND s0.topic = 'https://example.test/suite-d/id/topic/jazz' AND s0.score >= 0.5"
        " AND s0.evidence = 'observed')\n"
        "GROUP BY GROUPING SETS ((j0.region), ())\n"
        "ORDER BY is_total DESC, group_key NULLS LAST\n"
        "LIMIT 1002"
    )
    assert compiled.grouped


def test_dimension_on_the_base_dataset_needs_no_join() -> None:
    sql = _compiled(_read("sum_amount_p1", _BUYERS, group_by="orders.channel")).sql
    assert "JOIN" not in sql
    assert "GROUP BY GROUPING SETS ((f.channel), ())" in sql


def test_group_limit_follows_the_source_max_groups() -> None:
    one = dataclasses.replace(CATALOG, max_groups=1)
    assert _compiled(_read("sum_amount", _BUYERS, group_by="customers.region"), one).sql.endswith("LIMIT 3")


# --- query-time filters ----------------------------------------


def test_filter_on_a_joined_filterable_field() -> None:
    west = QueryFilter("customers.region", Op.EQ, ("West",))
    sql = _compiled(_read("sum_amount", _BUYERS, filters=(west,))).sql
    assert "LEFT JOIN suite_d_fm.customers j0 ON j0.customer_id = f.customer_id" in sql
    assert "WHERE j0.region = 'West' AND EXISTS (" in sql


def test_filter_and_dimension_on_one_dataset_share_its_join() -> None:
    west = QueryFilter("customers.region", Op.EQ, ("West",))
    sql = _compiled(_read("sum_amount", _BUYERS, group_by="customers.region", filters=(west,))).sql
    assert sql.count("JOIN suite_d_fm.customers") == 1


@pytest.mark.parametrize("field", ["orders.amount", "orders.nosuch", "nosuch.field"])
def test_filter_on_a_field_not_declared_filterable_is_refused(field: str) -> None:
    read = _read("sum_amount", _BUYERS, filters=(QueryFilter(field, Op.EQ, ("30.00",)),))
    assert _refused(read) is RefusalReason.UNDECLARED_FILTER


def test_two_relationships_from_the_base_to_the_entity_are_ambiguous() -> None:
    # A second orders -> customers relationship (store manager) must not silently pick a key.
    managed = _rel("orders_to_managers", "orders", "customers", "store_id", "customer_id")
    two = dataclasses.replace(CATALOG, relationships=(managed, *CATALOG.relationships))
    kind = BoundSegment("account_type_is", {"kind": "test"})
    assert _refused(_read("sum_amount", kind), two) is RefusalReason.AMBIGUOUS_JOIN_PATH


def test_a_long_second_path_is_still_ambiguous() -> None:
    chain = tuple(_rel(f"hop{i}", f"h{i}", f"h{i + 1}", "k") for i in range(4)) + (
        _rel("orders_to_h0", "orders", "h0", "store_id", "k"),
        _rel("h4_to_customers", "h4", "customers", "k", "customer_id"),
    )
    hops = {f"h{i}": dataclasses.replace(_DATASETS["stores"], name=f"h{i}", table=f"suite_d_fm.h{i}") for i in range(5)}
    long = dataclasses.replace(
        CATALOG, datasets={**CATALOG.datasets, **hops}, relationships=CATALOG.relationships + chain
    )
    assert (
        _refused(_read("sum_amount", _BUYERS, group_by="customers.region"), long) is RefusalReason.AMBIGUOUS_JOIN_PATH
    )


_BY_REGION = _read("sum_amount", _BUYERS, group_by="customers.region")


_AMOUNT = dataclasses.replace(_DATASETS["orders"].fields["amount"], filterable=True)
_AMOUNT_FILTERABLE = dataclasses.replace(
    CATALOG,
    datasets={
        **CATALOG.datasets,
        "orders": dataclasses.replace(_DATASETS["orders"], fields={**_DATASETS["orders"].fields, "amount": _AMOUNT}),
    },
)


def test_a_numeric_looking_value_on_a_string_field_stays_a_string() -> None:
    gt = QueryFilter("customers.region", Op.GT, ("10",))
    assert "j0.region > '10'" in _compiled(_read("sum_amount", _BUYERS, filters=(gt,))).sql


@pytest.mark.parametrize(
    ("field", "value"),
    [("customers.region", 10), ("customers.region", Decimal("1.5")), ("orders.amount", "abc"), ("orders.amount", "30")],
)
def test_a_value_of_the_wrong_type_for_its_field_is_refused(field: str, value: object) -> None:
    read = _read("sum_amount", _BUYERS, filters=(QueryFilter(field, Op.GTE, (value,)),))
    assert _refused(read, _AMOUNT_FILTERABLE) is RefusalReason.INVALID_TYPE


def test_a_decimal_value_on_a_decimal_field_renders_exactly() -> None:
    read = _read(
        "sum_amount", _BUYERS, filters=(QueryFilter("orders.amount", Op.GTE, (Decimal("30.000000000000000001"),)),)
    )
    assert "f.amount >= 30.000000000000000001" in _compiled(read, _AMOUNT_FILTERABLE).sql


# The governed projection leaves out datasets it cannot render (a graph class, a column alias). The definition's own
# datasets (base, segment, entity) missing are bad_definition; a dimension or filter the caller names on a missing
# dataset is simply not declared, which is the code that read already gets (m-4, re-pinning the case 1f6958f dropped).
@pytest.mark.parametrize(
    ("dropped", "read", "code"),
    [
        ("orders", _read("sum_amount", _JAZZ), RefusalReason.BAD_DEFINITION),
        ("interests", _read("sum_amount", _JAZZ), RefusalReason.BAD_DEFINITION),
        ("customers", _read("member_count", _JAZZ), RefusalReason.BAD_DEFINITION),
        pytest.param("customers", _BY_REGION, RefusalReason.UNDECLARED_DIMENSION, id="caller-dimension"),
        pytest.param(
            "customers",
            _read("sum_amount", _BUYERS, filters=(QueryFilter("customers.region", Op.EQ, ("West",)),)),
            RefusalReason.UNDECLARED_FILTER,
            id="caller-filter",
        ),
    ],
)
def test_a_dataset_missing_from_the_catalog_is_a_typed_refusal(
    dropped: str, read: MetricRead, code: RefusalReason
) -> None:
    partial = dataclasses.replace(CATALOG, datasets={k: v for k, v in CATALOG.datasets.items() if k != dropped})
    assert _refused(read, partial) is code
