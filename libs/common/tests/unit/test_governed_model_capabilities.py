# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Source capabilities and the call gate; one writer and legacy aliases."""

from __future__ import annotations

import json

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.calls import evaluate
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.metrics import canonical_metric_request
from coa_common.governed_model.sources import Capabilities, Source, encode_capabilities

pytestmark = pytest.mark.unit

ORDERS = {
    "name": "orders",
    "source": {"dataSourceId": "S1", "table": "orders"},
    "primaryKey": ["order_id"],
    "fields": [
        {"name": "order_id", "datatype": "string"},
        {"name": "amount", "datatype": "decimal"},
        {"name": "status", "datatype": "string", "dimension": True},
    ],
}
MEMBERS = {
    "name": "members",
    "source": {"dataSourceId": "G1", "graphClass": "https://example.test/Member"},
    "primaryKey": ["member"],
    "fields": [{"name": "member", "datatype": "iri"}],
}
SQL_CAPS = Capabilities(
    reads=("MEMBERS", "COUNT", "MEASURE"), aggregates=("COUNT", "SUM"), group_by=False, time_grains=(), max_rows=1000
)
GRAPH_CAPS = Capabilities(reads=("MEMBERS", "COUNT"), aggregates=(), group_by=False, time_grains=(), max_rows=500)


class SpyExecutor:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, plan: object) -> str:
        self.calls += 1
        return "answered"


def _catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL", SQL_CAPS))
    catalog.register_source("N1", Source("G1", "sparql", "1.1", GRAPH_CAPS))
    catalog.create_dataset("N1", ORDERS)
    catalog.create_dataset("N1", MEMBERS)
    return catalog


def test_capability_encoding_of_a_sql_source() -> None:
    catalog = _catalog()
    assert encode_capabilities(catalog.capabilities("N1", "S1")) == {
        "languages": [{"language": "sql", "dialect": "POSTGRESQL"}],
        "reads": ["MEMBERS", "COUNT", "MEASURE"],
        "aggregates": ["COUNT", "SUM"],
        "groupBy": False,
        "timeGrains": [],
        "maxRows": 1000,
    }


def test_undeclared_capability_refused_zero_executions() -> None:
    catalog = _catalog()
    total = catalog.create_metric(
        "N1", {"name": "total", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    mean = catalog.create_metric(
        "N1", {"name": "mean", "dataset": "orders", "measure": {"agg": "AVG", "field": "orders.amount"}}, "P"
    )
    member = catalog.create_entity(
        "N1",
        {
            "name": "member",
            "identity": {"kind": "RDF_IRI", "class": "https://example.test/Member", "memberVariable": "member"},
        },
    )
    spy = SpyExecutor()
    assert evaluate(catalog, "N1", {"read": "MEASURE", "metrics": [total.metric_id]}, spy) == "answered"
    assert evaluate(catalog, "N1", {"read": "COUNT", "entity": member.entity_id}, spy) == "answered"
    assert spy.calls == 2
    refused = [
        ({"read": "MEASURE", "metrics": [mean.metric_id]}, "aggregate:AVG"),
        ({"read": "MEASURE", "metrics": [total.metric_id], "groupBy": [{"field": "orders.status"}]}, "groupBy"),
        (
            {"read": "MEASURE", "metrics": [total.metric_id], "groupBy": [{"field": "orders.status", "grain": "DAY"}]},
            "groupBy",
        ),
    ]
    for call, missing in refused:
        with pytest.raises(refusals.ModelError) as caught:
            evaluate(catalog, "N1", call, spy)
        assert caught.value.code == refusals.UNSUPPORTED_CAPABILITY
        assert missing in caught.value.message
    assert spy.calls == 2


def test_graph_source_without_measure_profile_refuses_measure_read() -> None:
    catalog = _catalog()
    member = catalog.create_entity(
        "N1",
        {
            "name": "member",
            "identity": {"kind": "RDF_IRI", "class": "https://example.test/Member", "memberVariable": "member"},
        },
    )
    spy = SpyExecutor()
    with pytest.raises(refusals.ModelError) as caught:
        evaluate(catalog, "N1", {"read": "MEASURE", "entity": member.entity_id, "metrics": []}, spy)
    assert caught.value.code == refusals.UNSUPPORTED_CAPABILITY
    assert "read:MEASURE" in caught.value.message
    assert spy.calls == 0


def test_default_capabilities_by_language() -> None:
    catalog = Catalog()
    catalog.register_source("N1", Source("S1", "sql", "TRINO"))
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    assert "MEASURE" in catalog.capabilities("N1", "S1").reads
    assert catalog.capabilities("N1", "G1").reads == ("MEMBERS", "COUNT", "MEASURE")


def test_writers_emit_target_and_legacy_triples_only() -> None:
    catalog = _catalog()
    catalog.create_metric(
        "N1", {"name": "total", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    legacy = catalog.create_metric(
        "N1",
        canonical_metric_request(
            {
                "name": "legacy_total",
                "dataSourceId": "S1",
                "sourceTable": "orders",
                "expression": {"dialects": [{"dialect": "POSTGRESQL", "expression": "SELECT SUM(amount) FROM orders"}]},
            }
        ),
        "P",
    )
    raws = {(kind, key): json.loads(catalog.raw("N1", kind, key)) for kind, key in catalog.record_keys("N1")}
    for (kind, key), envelope in raws.items():
        text = json.dumps(envelope)
        assert "fragmentSpec" not in text and "fragment_spec" not in text and "member_key" not in text
        assert ("legacy" in envelope) == (kind == "metric" and key == legacy.metric_id)
    assert raws[("metric", legacy.metric_id)]["legacy"] == {
        "expressionDialects": [{"dialect": "POSTGRESQL", "expression": "SELECT SUM(amount) FROM orders"}],
        "sourceTable": "orders",
        "dataSourceId": "S1",
    }


def test_legacy_alias_conversion_and_conflict() -> None:
    flat = {
        "name": "legacy_total",
        "dataSourceId": "S1",
        "sourceTable": "orders",
        "defaultTimeGrain": "MONTH",
        "expression": {"dialects": [{"dialect": "POSTGRESQL", "expression": "SELECT 1"}]},
    }
    canonical = canonical_metric_request(flat)
    assert canonical == {
        "name": "legacy_total",
        "defaultTimeGrain": "MONTH",
        "measure": {
            "sqlStatement": {"dialects": {"POSTGRESQL": "SELECT 1"}, "sourceTable": "orders", "dataSourceId": "S1"}
        },
    }
    assert canonical_metric_request({**flat, "measure": canonical["measure"]}) == canonical
    for other in (
        {"sqlStatement": {**canonical["measure"]["sqlStatement"], "sourceTable": "x"}},
        {"agg": "SUM", "field": "orders.amount"},
    ):
        with pytest.raises(refusals.ModelError) as caught:
            canonical_metric_request({**flat, "measure": other})
        assert caught.value.code == refusals.ALIAS_CONFLICT
