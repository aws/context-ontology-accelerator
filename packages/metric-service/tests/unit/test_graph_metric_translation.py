# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed graph metrics become the prototype's measures.

A metric over a graph fact dataset, reached from the entity's member dataset by a many-to-one graph relationship,
is the prototype measure over ``?member <fact> ?f . ?f <value> ?v``: the aggregate from the one table in
libs/common (C4), the fact predicate from the relationship, the value (or the COUNT_DISTINCT key) from the field's
predicate, the scales as declared. The prototype's own admission takes the result (T6, against the hand-written
measures form of its  tests). Refused, typed, never guessed: AVG with no declared scale (C2,
missing_declaration), a relationship direction the compiler cannot render (C4), and a definition the measure form
cannot carry (a filter or a time dimension). COUNT and COUNT_DISTINCT on a dataset's own IRI count its members
or facts without inventing a value predicate.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.metrics import MetricFilter
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sources import Source
from coa_metric_graph.measure_catalog import load_measure_catalog
from coa_metric_graph.measure_models import Hop
from coa_metrics.api import graph_source

pytestmark = pytest.mark.unit

S = "https://example.test/shop/schema/"
NS = "N1"


def _catalog(direction: str = "OBJECT_TO_SUBJECT", amount_scale: int | None = 2) -> Catalog:
    catalog = Catalog()
    catalog.register_source(NS, Source("G1", "sparql", "1.1"))
    catalog.create_dataset(
        NS,
        {
            "name": "customers",
            "source": {"dataSourceId": "G1", "graphClass": S + "Customer"},
            "primaryKey": ["customer"],
            "fields": [
                {"name": "customer", "datatype": "iri"},
                {"name": "region", "datatype": "string", "expr": {"predicate": S + "region"}, "dimension": True},
            ],
        },
    )
    amount: dict[str, Any] = {"name": "amount", "datatype": "decimal", "expr": {"predicate": S + "amount"}}
    if amount_scale is not None:
        amount["scale"] = amount_scale
    catalog.create_dataset(
        NS,
        {
            "name": "orders",
            "source": {"dataSourceId": "G1", "graphClass": S + "Order"},
            "primaryKey": ["order"],
            "fields": [{"name": "order", "datatype": "iri"}, amount, {"name": "sku", "datatype": "string",
                       "expr": {"predicate": S + "sku"}}],
        },
    )  # fmt: skip
    catalog.create_relationship(
        NS,
        {
            "name": "placed_by",
            "from": "orders",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "graph": {"predicate": S + "placed", "direction": direction},
        },
    )
    catalog.create_entity(
        NS,
        {
            "name": "customer",
            "identity": {"kind": "RDF_IRI", "class": S + "Customer", "memberVariable": "member"},
            "dimensions": ["customers.region"],
        },
    )
    return catalog


def _metric(catalog: Catalog, name: str, agg: str, field: str = "orders.amount", **extra: Any) -> None:
    catalog.create_metric(
        NS, {"name": name, "dataset": "orders", "measure": {"agg": agg, "field": field}, **extra}, "P"
    )


def test_t6_revenue_is_the_prototype_s_hand_written_measure() -> None:
    """The same measure the prototype's own request-validator tests write by hand (test_shared_request_validator.py
    MEASURES)."""
    catalog = _catalog()
    _metric(catalog, "revenue", "SUM", allowedDimensions=["customers.region"])
    measures = graph_source.prototype_measures(catalog, NS, "customer")
    assert measures["measures"] == {
        "revenue": {
            "aggregate": "SUM",
            "fact": S + "placed",
            "value": S + "amount",
            "valueScale": 2,
            "allowedDimensions": ["customers.region"],
        }
    }
    assert measures["memberClass"] == S + "Customer"
    assert measures["dimensions"] == {"customers.region": {"predicate": S + "region"}}


@pytest.mark.parametrize(
    ("agg", "field", "expected"),
    [
        ("COUNT", "orders.amount", {"aggregate": "COUNT_FACTS", "fact": S + "placed"}),
        ("COUNT_DISTINCT", "orders.order", {"aggregate": "COUNT_FACTS", "fact": S + "placed"}),
        ("COUNT_DISTINCT", "orders.sku", {"aggregate": "COUNT_DISTINCT", "fact": S + "placed", "key": S + "sku"}),
        ("MIN", "orders.amount", {"aggregate": "MIN", "fact": S + "placed", "value": S + "amount", "valueScale": 2}),
        ("MAX", "orders.amount", {"aggregate": "MAX", "fact": S + "placed", "value": S + "amount", "valueScale": 2}),
        ("AVG", "orders.amount", {"aggregate": "AVG", "fact": S + "placed", "value": S + "amount", "valueScale": 2}),
    ],
)
def test_each_aggregate_maps_through_the_one_table(agg: str, field: str, expected: dict[str, Any]) -> None:
    catalog = _catalog()
    _metric(catalog, "m", agg, field)
    assert graph_source.prototype_measures(catalog, NS, "customer")["measures"] == {"m": expected}


def test_t6_the_translated_measures_are_admitted_by_the_prototype(tmp_path: Path) -> None:
    catalog = _catalog()
    for agg, field in (("SUM", "orders.amount"), ("COUNT", "orders.amount"), ("COUNT_DISTINCT", "orders.sku")):
        _metric(catalog, f"m_{agg.lower()}", agg, field, allowedDimensions=["customers.region"])
    path = tmp_path / "measures.json"
    path.write_text(json.dumps(graph_source.prototype_measures(catalog, NS, "customer")))
    admitted = load_measure_catalog(path)
    by_name = {m.name: m for m in admitted.measures}
    assert {by_name[n].aggregate for n in ("m_sum", "m_count", "m_count_distinct")} == {
        "SUM",
        "COUNT_FACTS",
        "COUNT_DISTINCT",
    }
    assert by_name["m_sum"].fact_path == (Hop(predicate=S + "placed"),)
    assert by_name["m_sum"].value == S + "amount"


def test_c2_avg_without_a_declared_scale_is_refused_missing_declaration() -> None:
    catalog = _catalog(amount_scale=None)
    _metric(catalog, "mean", "AVG")
    with pytest.raises(ModelError) as raised:
        graph_source.prototype_measures(catalog, NS, "customer")
    assert raised.value.code == "missing_declaration"


def test_c2_avg_with_the_metric_s_scale_carries_it() -> None:
    catalog = _catalog(amount_scale=None)
    _metric(catalog, "mean", "AVG", scale=4)
    (measure,) = graph_source.prototype_measures(catalog, NS, "customer")["measures"].values()
    assert measure == {"aggregate": "AVG", "fact": S + "placed", "value": S + "amount", "scale": 4}


def test_c4_a_direction_the_compiler_cannot_render_is_refused() -> None:
    catalog = _catalog(direction="SUBJECT_TO_OBJECT")
    _metric(catalog, "revenue", "SUM")
    with pytest.raises(ModelError) as raised:
        graph_source.prototype_measures(catalog, NS, "customer")
    assert raised.value.code == "unsupported_capability" and "SUBJECT_TO_OBJECT" in raised.value.message


@pytest.mark.parametrize("aggregate", ["COUNT", "COUNT_DISTINCT"])
def test_count_on_the_member_identity_is_admitted_with_its_dimension_limits(tmp_path: Path, aggregate: str) -> None:
    catalog = _catalog()
    catalog.create_metric(
        NS, {"name": "customers_n", "dataset": "customers",
             "measure": {"agg": aggregate, "field": "customers.customer"},
             "allowedDimensions": ["customers.region"]},
        "P",
    )  # fmt: skip
    path = tmp_path / "measures.json"
    path.write_text(json.dumps(graph_source.prototype_measures(catalog, NS, "customer")))
    measures = load_measure_catalog(path)
    count = next(m for m in measures.measures if m.name == "customers_n")
    assert count.aggregate == "MEMBER_COUNT"
    assert count.allowed_dimensions == ("customers.region",)


def test_a_metric_on_another_entity_s_datasets_is_not_translated() -> None:
    catalog = _catalog()
    catalog.create_dataset(
        NS,
        {
            "name": "products",
            "source": {"dataSourceId": "G1", "graphClass": S + "Product"},
            "primaryKey": ["product"],
            "fields": [{"name": "product", "datatype": "iri"},
                       {"name": "price", "datatype": "decimal", "expr": {"predicate": S + "price"}, "scale": 2}],
        },
    )  # fmt: skip
    catalog.create_metric(NS, {"name": "list_price", "dataset": "products", "measure": {"agg": "SUM",
                          "field": "products.price"}}, "P")  # fmt: skip
    assert graph_source.prototype_measures(catalog, NS, "customer")["measures"] == {}


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"filters": (MetricFilter("seg1"),)}, "filters"),
        ({"time_dimension": "orders.placed_at"}, "timeDimension"),
    ],
)
def test_a_definition_the_measure_form_cannot_carry_is_refused(change: dict[str, Any], named: str) -> None:
    """Dropping a filter or a time dimension would answer another metric: refuse it, typed."""
    catalog = _catalog()
    _metric(catalog, "revenue", "SUM")
    (stored,) = catalog.metrics(NS)
    with (
        patch.object(catalog, "metrics", return_value=[replace(stored, **change)]),
        pytest.raises(ModelError) as raised,
    ):
        graph_source.prototype_measures(catalog, NS, "customer")
    assert raised.value.code == "unsupported_capability" and named in raised.value.message
