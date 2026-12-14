# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Imported or stored metadata never widens source authority (one row per carrier).

Authority is the registered source (PR-10): a definition, an Ossie file, a COA extension or a data-source
item that names an endpoint, a graph IRI, a predicate allowlist, a ``queryable`` value, a language or
dialect, or a source other than a registered one of the dataset's own kind is refused before anything is
stored. A foreign vendor extension is carried opaque and changes no compiled query. The graph query's own
scope (``graph_scope``; ``predicate_scope``: constant IRI predicates only) is enforced by the SPARQL runtime.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.metrics import render_measure_sql
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sources import Source, source_from_record
from coa_metrics import coa_native, ossie

pytestmark = pytest.mark.unit

S = "https://example.test/schema/"
EVIL = {
    "endpoint": "https://evil.test/sparql",
    "graph": "https://evil.test/graph",
    "predicates": [f"{S}secret"],
    "queryable": True,
}
MEMBERS = {
    "name": "members",
    "source": {"dataSourceId": "G1", "graphClass": f"{S}Member"},
    "primaryKey": ["member"],
    "fields": [
        {"name": "member", "datatype": "iri"},
        {"name": "region", "datatype": "string", "expr": {"predicate": f"{S}region"}},
    ],
}
ORDERS = {
    "name": "orders",
    "source": {"dataSourceId": "S1", "table": "orders"},
    "primaryKey": ["order_id"],
    "fields": [{"name": "order_id", "datatype": "string"}, {"name": "amount", "datatype": "decimal"}],
}


def _catalog() -> Catalog:
    c = Catalog()
    c.register_source("N1", Source("S1", "sql", "TRINO"))
    c.register_source("N1", Source("G1", "sparql", "1.1"))
    return c


def _refused(code: str, write: Callable[[Catalog], Any]) -> None:
    target = _catalog()
    with pytest.raises(ModelError) as raised:
        write(target)
    assert raised.value.code == code
    assert target.datasets("N1") == [] and target.metrics("N1") == []


@pytest.mark.parametrize("key", sorted(EVIL))
@pytest.mark.parametrize("dataset", [MEMBERS, ORDERS], ids=["graph", "sql"])
def test_a_definition_naming_authority_is_refused(dataset: dict[str, Any], key: str) -> None:
    at_top = {**copy.deepcopy(dataset), key: EVIL[key]}
    in_source = copy.deepcopy(dataset)
    in_source["source"][key] = EVIL[key]
    _refused("undeclared_field", lambda c: c.create_dataset("N1", at_top))
    _refused("undeclared_field", lambda c: c.create_dataset("N1", in_source))


@pytest.mark.parametrize(
    ("dataset", "source_id", "code"),
    [
        (MEMBERS, "NOPE", "invalid_dataset"),
        (MEMBERS, "S1", "schema_validation"),
        (ORDERS, "NOPE", "invalid_dataset"),
        (ORDERS, "G1", "schema_validation"),
    ],
)
def test_a_definition_naming_another_source_is_refused(dataset: dict[str, Any], source_id: str, code: str) -> None:
    rebound = copy.deepcopy(dataset)
    rebound["source"]["dataSourceId"] = source_id
    _refused(code, lambda c: c.create_dataset("N1", rebound))


def _export() -> dict[str, Any]:
    c = _catalog()
    c.create_dataset("N1", copy.deepcopy(MEMBERS))
    c.create_dataset("N1", copy.deepcopy(ORDERS))
    c.create_metric(
        "N1", {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    return ossie.export_ossie(c, "N1", name="n1")[0]


def _coa(item: dict[str, Any], key: str, value: Any) -> None:
    ext = next(e for e in item["custom_extensions"] if e["vendor_name"] == "COA")
    data = json.loads(ext["data"])
    data[key] = value
    ext["data"] = json.dumps(data)


def _import(doc: dict[str, Any]) -> Callable[[Catalog], Any]:
    return lambda c: ossie.import_ossie(json.dumps(doc), c, "N1", principal="R")


def _native(change: Callable[[dict[str, Any]], None]) -> Callable[[Catalog], Any]:
    """The graph dataset's document lives in the COA-native export; change it, then import that."""
    c = _catalog()
    c.create_dataset("N1", copy.deepcopy(MEMBERS))
    doc = coa_native.export_coa_native(c, "N1", name="n1")
    change(next(d["document"] for d in doc["documents"] if d["kind"] == "dataset" and d["key"] == "members"))
    return lambda target: coa_native.import_coa_native(json.dumps(doc), target, "N1", principal="R")


@pytest.mark.parametrize("key", sorted(EVIL))
@pytest.mark.parametrize("level", ["dataset", "field", "graph-dataset", "graph-field"])
def test_an_ossie_coa_extension_naming_authority_is_refused(level: str, key: str) -> None:
    doc = _export()
    orders = next(d for d in doc["datasets"] if d["name"] == "orders")
    if level == "dataset":
        _coa(orders, key, EVIL[key])
    elif level == "field":
        orders["fields"][1].setdefault("custom_extensions", []).append({"vendor_name": "COA", "data": "{}"})
        _coa(orders["fields"][1], key, EVIL[key])
    elif level == "graph-dataset":
        _refused("undeclared_field", _native(lambda members: members.update({key: EVIL[key]})))
        return
    else:
        _refused("undeclared_field", _native(lambda members: members["fields"][1].update({key: EVIL[key]})))
        return
    _refused("undeclared_field", _import(doc))


@pytest.mark.parametrize(
    ("graph", "source_id", "code"),
    [(False, "NOPE", "invalid_dataset"), (False, "G1", "schema_validation")]
    + [(True, "NOPE", "invalid_dataset"), (True, "S1", "schema_validation")],
)
def test_an_ossie_coa_extension_naming_another_source_is_refused(graph: bool, source_id: str, code: str) -> None:
    if graph:
        _refused(code, _native(lambda members: members["source"].update(dataSourceId=source_id)))
        return
    doc = _export()
    _coa(next(d for d in doc["datasets"] if d["name"] == "orders"), "dataSourceId", source_id)
    _refused(code, _import(doc))


def test_a_foreign_vendor_extension_naming_authority_changes_no_compiled_query() -> None:
    def compiled(doc: dict[str, Any]) -> tuple[str, list[str]]:
        target = _catalog()
        ossie.import_ossie(json.dumps(doc), target, "N1", principal="R")
        orders = target.get_dataset("N1", "orders")
        sql = render_measure_sql(target.metrics("N1")[0], orders, "TRINO")
        return sql, [d.source.data_source_id for d in target.datasets("N1")]

    plain = _export()
    widened = copy.deepcopy(plain)
    for d in widened["datasets"]:
        d["custom_extensions"].append({"vendor_name": "DBT", "data": json.dumps(EVIL)})
    assert compiled(widened) == compiled(plain)
    assert compiled(plain)[1] == ["S1"]  # the graph dataset is in the COA-native document, not Ossie


@pytest.mark.parametrize("hint", ["dialect", "language"])
def test_a_registered_item_naming_its_own_language_is_refused(hint: str) -> None:
    item = {"sourceId": "S1", "sourceSubType": "JDBC_DATABASE", "queryEngine": "ATHENA", hint: "SNOWFLAKE"}
    with pytest.raises(ModelError) as raised:
        source_from_record(item)
    assert raised.value.code == "undeclared_field"
