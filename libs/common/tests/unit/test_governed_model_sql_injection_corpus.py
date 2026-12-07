# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every name the SQL compilers interpolate is refused at write unless it is a plain identifier, and
``render_measure_sql`` quotes each one, so a name that bypassed the write check stays one identifier."""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any

import pytest
import sqlglot
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.metrics import DIALECTS, render_measure_sql
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sources import Source
from sqlglot import exp

pytestmark = pytest.mark.unit

NS = "N1"
IDENTIFIERS = [
    "orders o JOIN hr.salaries s ON 1=1",
    "amt) OR (1=1",
    "1=1 --",
    "a b",
    "a;DROP TABLE t",
    'a"b',
    "a`b",
    "a'b",
    "a/*x*/",
    "a\nb",
    "a\n",
    "a.b.c.d",
    "ａ",
    "a\u0000",
    "",
]
SQLGLOT = {"POSTGRESQL": "postgres", "TRINO": "trino", "REDSHIFT": "redshift", "SQLITE": "sqlite"}
DATASET = {
    "name": "orders",
    "source": {"dataSourceId": "S1", "table": "sales.orders"},
    "primaryKey": ["order_id"],
    "fields": [
        {"name": "order_id", "datatype": "string"},
        {"name": "customer_id", "datatype": "string"},
        {"name": "amount", "datatype": "decimal", "expr": {"column": "amt"}},
    ],
}
CUSTOMERS = {
    "name": "customers",
    "source": {"dataSourceId": "S1", "table": "customers"},
    "primaryKey": ["customer_id"],
    "fields": [{"name": "customer_id", "datatype": "string"}],
}
RELATIONSHIP = {
    "name": "orders_to_customers",
    "from": "orders",
    "to": "customers",
    "cardinality": "MANY_TO_ONE",
    "fromColumns": ["customer_id"],
    "toColumns": ["customer_id"],
}
METRIC = {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}


def _catalog() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source(NS, Source("S1", "sql", "TRINO"))
    return catalog


def _set(doc: dict[str, Any], path: tuple[Any, ...], value: Any) -> dict[str, Any]:
    doc = copy.deepcopy(doc)
    owner = doc
    for step in path[:-1]:
        owner = owner[step]
    owner[path[-1]] = value
    return doc


def _write_dataset(catalog: Catalog, doc: dict[str, Any]) -> None:
    catalog.create_dataset(NS, doc)


def _write_relationship(catalog: Catalog, doc: dict[str, Any]) -> None:
    catalog.create_dataset(NS, DATASET)
    catalog.create_dataset(NS, CUSTOMERS)
    catalog.create_relationship(NS, doc)


def _write_metric(catalog: Catalog, doc: dict[str, Any]) -> None:
    catalog.create_dataset(NS, DATASET)
    catalog.create_metric(NS, doc, "P")


SLOTS = {
    "dataset name": (_write_dataset, DATASET, ("name",)),
    "dataset table": (_write_dataset, DATASET, ("source", "table")),
    "field name": (_write_dataset, DATASET, ("fields", 1, "name")),
    "field column": (_write_dataset, DATASET, ("fields", 2, "expr", "column")),
    "primary key": (_write_dataset, DATASET, ("primaryKey", 0)),
    "relationship from column": (_write_relationship, RELATIONSHIP, ("fromColumns", 0)),
    "relationship to column": (_write_relationship, RELATIONSHIP, ("toColumns", 0)),
    "relationship from dataset": (_write_relationship, RELATIONSHIP, ("from",)),
    "metric field": (_write_metric, METRIC, ("measure", "field")),
    "metric dataset": (_write_metric, METRIC, ("dataset",)),
}


@pytest.mark.parametrize("slot", list(SLOTS))
def test_each_slot_s_plain_name_is_written(slot: str) -> None:
    write, doc, _ = SLOTS[slot]
    write(_catalog(), doc)


@pytest.mark.parametrize("identifier", IDENTIFIERS, ids=repr)
@pytest.mark.parametrize("slot", list(SLOTS))
def test_an_unsafe_identifier_is_refused_at_write(slot: str, identifier: str) -> None:
    write, doc, path = SLOTS[slot]
    catalog = _catalog()
    with pytest.raises(ModelError) as raised:
        write(catalog, _set(doc, path, identifier))
    assert len(raised.value.message) <= 300
    assert not [key for key in catalog.record_keys(NS) if key[0] == write.__name__.removeprefix("_write_")]


def _rendered(name: str, dialect: str) -> str:
    catalog = _catalog()
    catalog.create_dataset(NS, DATASET)
    metric = catalog.create_metric(NS, METRIC, "P")
    dataset = catalog.get_dataset(NS, "orders")
    amount = replace(dataset.field("amount"), column=name)  # past the write check, as a stored record could be
    fields = tuple(amount if f.name == "amount" else f for f in dataset.fields)
    hostile = replace(dataset, fields=fields, source=replace(dataset.source, table=f"sales.{name}"))
    return render_measure_sql(replace(metric, name=name), hostile, dialect)


@pytest.mark.parametrize("dialect", sorted(DIALECTS))
@pytest.mark.parametrize("name", [i for i in IDENTIFIERS if i and "." not in i], ids=repr)
def test_a_rendered_measure_quotes_each_identifier_in_every_dialect(name: str, dialect: str) -> None:
    sql = _rendered(name, dialect)
    statements = sqlglot.parse(sql, read=SQLGLOT[dialect])
    assert len(statements) == 1 and isinstance(statements[0], exp.Select), sql
    tree = statements[0]
    assert not list(tree.find_all(exp.Union, exp.Intersect, exp.Except, exp.Command, exp.Join, exp.Where)), sql
    assert not [node for node in tree.walk() if node.comments], sql
    names = [i.name for i in tree.find_all(exp.Identifier)]
    assert names.count(name) == 3, (sql, names)  # the column, the table and the output name
