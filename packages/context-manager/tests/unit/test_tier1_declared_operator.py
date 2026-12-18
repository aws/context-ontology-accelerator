# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Each segment comparison compiles with exactly the operator its parameter declares.

Registration already forces the declared operator to equal the body's comparison, so for stored
segments the text is unchanged; the projection reads the declaration, so a declared operator is what
compiles even where a body disagrees. Absence ``no_row_or_edge`` is tier1's one EXISTS per segment: a
member with no row is not selected.
"""

from __future__ import annotations

import dataclasses

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.governed_catalog import _segment, measure_catalog
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import BoundSegment, ComposeRefusal, MetricRead, Op

from .test_governed_measure_catalog import _dataset

pytestmark = pytest.mark.unit

_OPS = {op: f"score {op} :threshold" for op in (">", ">=", "<", "<=", "=")}


def _catalog(declared: str, dialect: str = "POSTGRESQL") -> Catalog:
    catalog = Catalog()
    catalog.register_source("N1", Source(data_source_id="S1", language="sql", dialect=dialect))
    catalog.create_dataset("N1", _dataset("customers", "customer_id", {"name": "region", "datatype": "string"}))
    catalog.create_dataset(
        "N1",
        _dataset(
            "interests",
            "interest_id",
            {"name": "customer_id", "datatype": "string"},
            {"name": "topic", "datatype": "iri"},
            {"name": "score", "datatype": "decimal"},
        ),
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "interests_to_customers",
            "from": "interests",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["customer_id"],
            "toColumns": ["customer_id"],
        },
    )
    catalog.create_entity(
        "N1", {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}}
    )
    threshold = {"name": "threshold", "type": "number", "minimum": "0", "maximum": "1", "operator": declared}
    if declared != ">":
        threshold["operatorOverride"] = True
    catalog.create_segment(
        "N1",
        {
            "name": "scored",
            "scope": {"dataset": "interests"},
            "parameters": [threshold],
            "absence": "no_row_or_edge",
            "body": {"sql": {"predicate": _OPS[declared]}},
        },
    )
    return catalog


def _count_sql(catalog: Catalog, threshold: str = "0.5") -> str:
    projected = measure_catalog(catalog, "N1")
    read = MetricRead("customer", "member_count", (BoundSegment("scored", {"threshold": threshold}),))
    compiled = compile_read(read, projected)
    assert isinstance(compiled, CompiledRead), compiled
    return compiled.sql


@pytest.mark.parametrize(
    ("declared", "rendered"), [(">", "s0.score > 0.5"), (">=", "s0.score >= 0.5"), ("=", "s0.score = 0.5")]
)
def test_a_declared_operator_compiles_exactly(declared: str, rendered: str) -> None:
    assert rendered in _count_sql(_catalog(declared))


@pytest.mark.parametrize(("declared", "op"), [(">", ">"), (">=", ">=")])
def test_trino_keeps_the_declared_operator_with_a_typed_threshold(declared: str, op: str) -> None:
    sql = _count_sql(_catalog(declared, dialect="TRINO"))
    assert f"s0.score {op} CAST('0.5' AS DECIMAL(1, 1))" in sql


@pytest.mark.parametrize(
    ("declared", "body_op", "expected"), [(">", Op.GTE, Op.GT), (">=", Op.GT, Op.GTE), ("=", Op.GT, Op.EQ)]
)
def test_the_projection_compiles_the_declared_operator_over_the_body(declared: str, body_op: Op, expected: Op) -> None:
    catalog = _catalog(declared)
    stored = next(iter(catalog.segments("N1")))
    conditions = tuple(dataclasses.replace(c, op=body_op.name) for c in stored.body.conditions)
    disagreeing = dataclasses.replace(stored, body=dataclasses.replace(stored.body, conditions=conditions))
    projected = measure_catalog(catalog, "N1")
    by_id = {e.entity_id: e.name for e in catalog.entities("N1")}
    segment = _segment(disagreeing, projected.entities, by_id, projected.relationships)
    assert segment is not None and [f.op for f in segment.filters] == [expected]


def test_a_parameter_without_a_declared_operator_keeps_the_body_operator() -> None:
    governed = _catalog(">")
    stored = next(iter(governed.segments("N1")))
    undeclared = dataclasses.replace(
        stored, parameters=tuple(dataclasses.replace(p, operator=None) for p in stored.parameters)
    )
    projected = measure_catalog(governed, "N1")
    by_id = {e.entity_id: e.name for e in governed.entities("N1")}
    segment = _segment(undeclared, projected.entities, by_id, projected.relationships)
    assert segment is not None and [f.op for f in segment.filters] == [Op.GT]


def _stated_sql(operators: dict[str, str], value: object, *, dialect: str = "POSTGRESQL") -> str:
    projected = measure_catalog(_catalog(">", dialect), "N1")
    bound = BoundSegment("scored", {"threshold": value}, operators=operators)
    compiled = compile_read(MetricRead("customer", "member_count", (bound,)), projected)
    assert isinstance(compiled, CompiledRead), compiled
    return compiled.sql


@pytest.mark.parametrize(
    ("operator", "rendered"),
    [("eq", "s0.score = 0.5"), ("gte", "s0.score >= 0.5"), ("lt", "s0.score < 0.5"), ("lte", "s0.score <= 0.5")],
)
def test_a_stated_operator_replaces_the_declared_one(operator: str, rendered: str) -> None:
    assert rendered in _stated_sql({"threshold": operator}, "0.5")


def test_a_stated_between_is_a_low_and_a_high_bound_of_one_condition() -> None:
    assert "s0.score >= 0.2 AND s0.score <= 0.8" in _stated_sql({"threshold": "between"}, ("0.2", "0.8"))


def test_a_stated_operator_keeps_its_typed_literal_on_trino() -> None:
    assert "s0.score < CAST('0.5' AS DECIMAL(1, 1))" in _stated_sql({"threshold": "lt"}, "0.5", dialect="TRINO")


def test_a_stated_between_keeps_both_typed_literals_on_trino() -> None:
    sql = _stated_sql({"threshold": "between"}, ("0.2", "0.8"), dialect="TRINO")
    assert "s0.score >= CAST('0.2' AS DECIMAL(1, 1)) AND s0.score <= CAST('0.8' AS DECIMAL(1, 1))" in sql


def test_a_stated_operator_on_an_excluded_segment_is_compared_as_stated() -> None:
    kept = BoundSegment("scored", {"threshold": "0.1"})
    excluded = BoundSegment("scored", {"threshold": "0.5"}, exclude=True, operators={"threshold": "lt"})
    read = MetricRead("customer", "member_count", (kept, excluded))
    compiled = compile_read(read, measure_catalog(_catalog(">"), "N1"))
    assert isinstance(compiled, CompiledRead), compiled
    assert "score > 0.1" in compiled.sql and "NOT EXISTS" in compiled.sql and "score < 0.5" in compiled.sql


def _request(value: object) -> dict[str, object]:
    return {
        "entity": "customer",
        "metrics": ["member_count"],
        "segments": [{"segment": "scored", "params": {"threshold": value}}],
    }


@pytest.mark.parametrize("value", [{"operator": "lt", "value": 0.5}, {"operator": "between", "value": [0.2, 0.8]}])
def test_the_request_validator_reads_a_value_that_states_its_operator(value: object) -> None:
    bound = bind_metric_request(_request(value), measure_catalog(_catalog(">"), "N1"))
    assert not isinstance(bound, ComposeRefusal) and bound.segments[0].operators == {"threshold": value["operator"]}


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ({"operator": "near", "value": 0.5}, "not_in_enum"),
        ({"operator": "between", "value": 0.5}, "invalid_shape"),
        ({"operator": "lt", "value": [0.5]}, "invalid_shape"),
        ({"operator": "lt", "value": 9}, "out_of_bounds"),
    ],
)
def test_a_stated_operator_is_validated_like_any_value(value: object, code: str) -> None:
    refusal = bind_metric_request(_request(value), measure_catalog(_catalog(">"), "N1"))
    assert isinstance(refusal, ComposeRefusal) and refusal.reason.value == code


def test_a_stated_between_from_the_wire_binds_a_low_and_a_high() -> None:
    bound = bind_metric_request(
        _request({"operator": "between", "value": [0.2, 0.8]}), measure_catalog(_catalog(">"), "N1")
    )
    assert not isinstance(bound, ComposeRefusal) and bound.segments[0].params["threshold"] == (0.2, 0.8)


def test_a_layer_that_does_not_serve_stated_operators_refuses_them() -> None:
    projected = dataclasses.replace(measure_catalog(_catalog(">"), "N1"), serves_param_operators=False)
    refusal = bind_metric_request(_request({"operator": "lt", "value": 0.5}), projected)
    assert isinstance(refusal, ComposeRefusal) and refusal.reason.value == "invalid_shape"
