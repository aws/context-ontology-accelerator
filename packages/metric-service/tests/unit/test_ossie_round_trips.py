# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regressions in Ossie round trips and COA "1.0" compatibility."""

from __future__ import annotations

import json
from typing import Any

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import import_legacy_metrics, list_metrics_page
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sources import Source
from coa_common.sql_safety import select_tier1_sql_expression
from coa_metrics import ossie
from coa_metrics.api.export_osi import _build_osi_document
from coa_metrics.neptune_client import MetricDefinition, MetricDialect
from coa_metrics.osi_parser import serialize_osi_yaml

from .test_ossie_0_2 import _catalog, _fresh

pytestmark = pytest.mark.unit


def _legacy(name: str, dialects: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "metricId": f"01J00000000000000000000{len(name):03d}",
        "name": name,
        "description": "x",
        "expression": {"dialects": [{"dialect": d, "expression": e} for d, e in dialects]},
        "dataSourceId": "S1",
        "sourceTable": "t",
    }


def _with_table() -> Catalog:
    c = _fresh()
    c.create_dataset(
        "N1",
        {
            "name": "t",
            "source": {"dataSourceId": "S1", "table": "t"},
            "primaryKey": ["id"],
            "fields": [{"name": "id", "datatype": "string"}],
        },
    )
    return c


def _served(catalog: Catalog) -> dict[str, tuple[str, list[str]]]:
    return {
        item["name"]: (
            select_tier1_sql_expression(item["expression"]["dialects"]),
            [d["dialect"] for d in item["expression"]["dialects"]],
        )
        for item in list_metrics_page(catalog, "N1")
    }


@pytest.mark.parametrize(
    "dialects",
    [
        [("POSTGRESQL", "SELECT 1 AS pg"), ("DATABRICKS", "SELECT 2 AS dbx")],
        [("SNOWFLAKE", "SELECT 1 AS sf"), ("MYSQL", "SELECT 2 AS my")],
        [("TRINO", "SELECT 1 AS t"), ("SNOWFLAKE", "SELECT 2 AS sf"), ("POSTGRESQL", "SELECT 3 AS pg")],
    ],
    ids=["pg-then-databricks", "snowflake-then-mysql", "trino-snowflake-pg"],
)
def test_a_0_2_round_trip_keeps_the_dialect_order_and_the_served_variant(dialects: list[tuple[str, str]]) -> None:
    """With an exact dialect native, the order still travels, so Tier 1 serves the same SQL."""
    source = _with_table()
    import_legacy_metrics(source, "N1", [_legacy("m", dialects)], principal="migration")
    doc, _ = ossie.export_ossie(source, "N1", name="o")
    target = _fresh()
    ossie.import_ossie(ossie.dump(doc), target, "N1", principal="R")
    assert _served(target) == _served(source)
    again, _ = ossie.export_ossie(target, "N1", name="o")
    assert ossie.dump(again) == ossie.dump(doc)


def _main_file(*definitions: MetricDefinition) -> str:
    """A COA "1.0" file exactly as main's ExportOsi writes it."""
    return serialize_osi_yaml(_build_osi_document(list(definitions)))


def _main_metric(name: str, dialects: list[tuple[str, str]], **extra: Any) -> MetricDefinition:
    return MetricDefinition(
        name=name,
        description=name,
        expression_dialects=[MetricDialect(dialect=d, expression=e) for d, e in dialects],
        data_source_id="ds-1",
        source_table="t",
        **extra,
    )


def _main_target() -> Catalog:
    c = Catalog(require_segment_semantics=False)
    c.register_source("N1", Source("ds-1", "sql", "TRINO"))
    return c


def test_a_main_shaped_namespace_exports_to_0_2_with_synthesized_datasets() -> None:
    """Legacy metrics and no datasets, as every main namespace, export validly."""
    source = _fresh()
    import_legacy_metrics(
        source,
        "N1",
        [
            _legacy("a", [("TRINO", "SELECT 1 FROM sales.orders")]),
            {**_legacy("bb", [("POSTGRESQL", "SELECT 2")]), "sourceTable": "sales.orders"},
            {**_legacy("ccc", [("SNOWFLAKE", "SELECT 3")]), "sourceTable": "crm.accounts"},
        ],
        principal="migration",
    )
    doc, report = ossie.export_ossie(source, "N1", name="main_like")
    ossie.validate(doc)
    assert [(d["name"], d["source"]) for d in doc["datasets"]] == [
        ("accounts", "crm.accounts"),
        ("orders", "sales.orders"),
        ("t", "t"),
    ]
    assert {(e["object"], e["reason"]) for e in report["losses"] if e["reason"] == "synthesized_dataset"} == {
        ("dataset:accounts", "synthesized_dataset"),
        ("dataset:orders", "synthesized_dataset"),
        ("dataset:t", "synthesized_dataset"),
    }
    target = _fresh()
    ossie.import_ossie(ossie.dump(doc), target, "N1", principal="R")
    assert target.datasets("N1") == []
    assert _served(target) == _served(source)
    assert ossie.dump(ossie.export_ossie(target, "N1", name="main_like")[0]) == ossie.dump(doc)


def test_an_empty_namespace_is_refused_with_a_typed_reason() -> None:
    with pytest.raises(ModelError) as raised:
        ossie.export_ossie(_fresh(), "N1", name="empty")
    assert raised.value.code == "invalid_dataset" and "nothing" in str(raised.value)


def _coa(items: list[dict[str, Any]]) -> dict[str, Any]:
    return next((json.loads(e["data"]) for e in items if e["vendor_name"] == "COA"), {})


def test_a_filtered_sql_metric_keeps_its_measure_native() -> None:
    """The measure is native; only the filters ride in the metric's extension, with a loss."""
    doc, report = ossie.export_ossie(_catalog(), "N1", name="n1")
    metric = next(m for m in doc["metrics"] if m["name"] == "net_revenue")
    assert metric["expression"] == {"dialects": [{"dialect": "ANSI_SQL", "expression": "SUM(orders.amount)"}]}
    assert "filters" in _coa(metric["custom_extensions"])["metric"]
    assert "net_revenue" not in {m["name"] for m in _coa(doc["custom_extensions"]).get("metrics", [])}
    assert ("metric:net_revenue", "filters", "filtered_metric") in {
        (e["object"], e["path"], e["reason"]) for e in report["losses"]
    }
    target = _fresh()
    ossie.import_ossie(ossie.dump(doc), target, "N1", principal="R")
    restored = next(m for m in target.metrics("N1") if m.name == "net_revenue")
    assert len(restored.filters) == 1 and restored.measure.agg == "SUM"  # type: ignore[union-attr]


def test_no_extension_repeats_a_native_field() -> None:
    """No ``dimension: true`` where the native dimension says it, and never ``isTime``."""
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    for dataset in doc["datasets"]:
        for field in dataset["fields"]:
            dimension = _coa(field.get("custom_extensions", [])).get("dimension")
            temporal = field["datatype"] in ("Date", "DateTime", "DateTimeTz", "Time")
            if "dimension" in field and not temporal:
                assert dimension is None or isinstance(dimension, dict), field["name"]
            assert not (isinstance(dimension, dict) and "isTime" in dimension), field["name"]


def test_every_extension_only_attribute_is_a_loss() -> None:
    """Entity, grains, default grain, allowedDimensions, defaultTimeGrain and scale."""
    _, report = ossie.export_ossie(_catalog(), "N1", name="n1")
    lost = {(e["object"], e["path"]) for e in report["losses"] if e["reason"] == "extension_only"}
    assert {
        ("dataset:customers", "entity"),
        ("field:orders.order_date", "dimension.grains"),
        ("field:orders.order_date", "dimension.defaultGrain"),
        ("field:orders.amount", "scale"),
        ("metric:net_revenue", "allowedDimensions"),
        ("metric:net_revenue", "scale"),
    } <= lost
    graph = {(e["object"], e["path"]) for e in report["losses"] if e["reason"] == "graph_source"}
    assert {("dataset:members", "dataset"), ("entity:member", "entity")} <= graph  # extension-only


INVENTORY = {
    "model": {"formatVersion", "segments", "metrics", "relationships"},
    "dataset": {"dataSourceId", "sourceKind", "entity", "entity.entityId", "entity.name", "entity.identity"}
    | {"entity.dimensions", "entity.matching"},
    "field": {"dimension", "dimension.grains", "dimension.defaultGrain", "dimension.multiValued", "dimension.missing"}
    | {"dimension.storedTimezone", "filterable", "scale", "datatype", "predicate", "segment", "segment.segmentId"}
    | {"segment.governance"},
    "relationship": {"cardinality"},
    "metric": {"metric"},
}
METRIC_KEYS = {
    "metricId",
    "dataset",
    "returnType",
    "unit",
    "defaultTimeGrain",
    "timeDimension",
    "timezone",
    "timeSemantics",
    "allowedDimensions",
    "allowedFilters",
    "filters",
    "governance",
    "scale",
    "grain",
    "sqlStatement",
}


def _paths(payload: dict[str, Any], depth: int = 2) -> set[str]:
    """Each key, and each nested key one level down, as ``key`` or ``key.sub``."""
    out = set(payload)
    for key, value in payload.items():
        if isinstance(value, dict) and depth > 1 and key not in ("identity", "matching"):
            out |= {f"{key}.{sub}" for sub in value}
    return out


def _violations(doc: dict[str, Any]) -> list[tuple[str, str]]:
    levels = [("model", doc.get("custom_extensions", []))]
    for d in doc["datasets"]:
        levels.append(("dataset", d.get("custom_extensions", [])))
        levels += [("field", f.get("custom_extensions", [])) for f in d.get("fields", [])]
    levels += [("relationship", r.get("custom_extensions", [])) for r in doc.get("relationships", [])]
    levels += [("metric", m.get("custom_extensions", [])) for m in doc.get("metrics", [])]
    bad = []
    for level, items in levels:
        payload = _coa(items)
        bad += [(level, p) for p in sorted(_paths(payload) - INVENTORY[level]) if p.split(".")[0] != "metric"]
        bad += [(level, f"metric.{k}") for k in sorted(set(payload.get("metric", {})) - METRIC_KEYS)]
    return bad


def test_extension_content_matches_a_fixed_nested_inventory() -> None:
    """A fixed inventory, nested one level, not the code's own allow-list."""
    assert _violations(ossie.export_ossie(_catalog(), "N1", name="n1")[0]) == []


def test_the_inventory_walk_can_fail() -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    field = doc["datasets"][0]["fields"][0]
    field.setdefault("custom_extensions", []).insert(
        0, {"vendor_name": "COA", "data": json.dumps({"dimension": {"isTime": True}})}
    )
    metric = doc["metrics"][0]
    ext = next(e for e in metric["custom_extensions"] if e["vendor_name"] == "COA")
    ext["data"] = json.dumps({"metric": {**json.loads(ext["data"])["metric"], "endpoint": "x"}})
    assert ("field", "dimension.isTime") in _violations(doc)
    assert ("metric", "metric.endpoint") in _violations(doc)


def test_filterable_governance_and_one_to_one_are_losses() -> None:
    """Every item only the extension carries is in the loss report."""
    _, report = ossie.export_ossie(_catalog(), "N1", name="n1")
    lost = {(e["object"], e["path"]) for e in report["losses"] if e["reason"] == "extension_only"}
    assert {
        ("field:orders.status", "filterable"),
        ("metric:net_revenue", "governance"),
        ("relationship:customers_to_profiles", "cardinality"),
    } <= lost
