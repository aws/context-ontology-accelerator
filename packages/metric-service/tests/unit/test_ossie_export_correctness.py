# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regressions in export correctness and strict legacy reads."""

from __future__ import annotations

import copy
import json
from decimal import Decimal

import pytest
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.fragment_reader import FragmentRecord, migrate_fragments
from coa_common.governed_model.metrics import parse_measure_text
from coa_common.governed_model.sources import Source
from coa_metrics import ossie
from coa_metrics.osi_parser import internal_dialect_to_osi

from .test_ossie_0_2 import FOREIGN, _catalog, _fresh

pytestmark = pytest.mark.unit


def test_count_distinct_exports_as_ansi_and_parses_back() -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    metric = next(m for m in doc["metrics"] if m["name"] == "m_count_distinct")
    assert metric["expression"]["dialects"] == [{"dialect": "ANSI_SQL", "expression": "COUNT(DISTINCT orders.amount)"}]
    parsed = parse_measure_text("COUNT(DISTINCT orders.amount)")
    assert (parsed.agg, parsed.field) == ("COUNT_DISTINCT", "orders.amount")


def test_filtered_metric_is_native_with_a_filters_loss() -> None:
    """Superseded: the measure is native, the filters are a loss (was extension-only)."""
    doc, report = ossie.export_ossie(_catalog(), "N1", name="n1")
    assert "net_revenue" in {m["name"] for m in doc["metrics"]}
    assert ("metric:net_revenue", "filtered_metric") in {(e["object"], e["reason"]) for e in report["losses"]}
    target = _fresh()
    ossie.import_ossie(ossie.dump(doc), target, "N1", principal="R")
    restored = next(m for m in target.metrics("N1") if m.name == "net_revenue")
    assert len(restored.filters) == 1 and restored.default_time_grain == "MONTH"


def test_graph_datasets_are_reported_as_lossy() -> None:
    _, report = ossie.export_ossie(_catalog(), "N1", name="n1")
    assert ("dataset:members", "graph_source") in {(e["object"], e["reason"]) for e in report["losses"]}


def test_vendor_extension_on_a_segment_field_is_re_emitted() -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    customers = next(d for d in doc["datasets"] if d["name"] == "customers")
    field = next(f for f in customers["fields"] if f["name"] == "real_customers")
    field["custom_extensions"].append({"vendor_name": "DBT", "data": '{"meta": 1}'})
    target = _fresh()
    ossie.import_ossie(json.dumps(doc), target, "N1", principal="R")
    again, _ = ossie.export_ossie(target, "N1", name="n1")
    customers = next(d for d in again["datasets"] if d["name"] == "customers")
    field = next(f for f in customers["fields"] if f["name"] == "real_customers")
    assert {"vendor_name": "DBT", "data": '{"meta": 1}'} in field["custom_extensions"]


@pytest.mark.parametrize("mutate", ["missing_id", "segments_not_list", "statement_string"])
def test_malformed_coa_payloads_are_typed(mutate: str) -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    model = json.loads(doc["custom_extensions"][0]["data"])
    if mutate == "missing_id":
        model["segments"][0].pop("segmentId")
    elif mutate == "segments_not_list":
        model["segments"] = {"x": "y"}
    else:
        model["metrics"][0]["measure"] = {"sqlStatement": "SELECT 1"}
    doc["custom_extensions"][0]["data"] = json.dumps(model)
    target = _fresh()
    with pytest.raises(refusals.ModelError) as caught:
        ossie.import_ossie(json.dumps(doc), target, "N1", principal="R")
    assert caught.value.code in (refusals.SCHEMA_VALIDATION, refusals.UNDECLARED_FIELD)
    assert target.record_keys("N1") == []


def test_model_format_version_is_checked_and_integer_decimals_refused() -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    model = json.loads(doc["custom_extensions"][0]["data"])
    bad_version = json.loads(json.dumps(doc))
    bad_version["custom_extensions"][0]["data"] = json.dumps({**model, "formatVersion": 99})
    with pytest.raises(refusals.ModelError) as caught:
        ossie.import_ossie(json.dumps(bad_version), _fresh(), "N1", principal="R")
    assert caught.value.code == "unsupported_version"
    big = next(s for s in model["segments"] if s["name"] == "big")
    big["parameters"][0]["default"] = 1234567890123456789
    doc["custom_extensions"][0]["data"] = json.dumps(model)
    with pytest.raises(refusals.ModelError) as caught:
        ossie.import_ossie(json.dumps(doc), _fresh(), "N1", principal="R")
    assert caught.value.code == "invalid_type"


def test_schema_pin_is_checked_before_the_document_is_parsed(tmp_path: object, monkeypatch: pytest.MonkeyPatch) -> None:
    bad = tmp_path / "s.json"  # type: ignore[operator]
    bad.write_bytes(ossie.SCHEMA_PATH.read_bytes() + b" ")
    monkeypatch.setattr(ossie, "SCHEMA_PATH", bad)
    with pytest.raises(ossie.SchemaPinError):
        ossie.import_ossie("{not even json", _fresh(), "N1", principal="R")
    assert issubclass(ossie.SchemaPinError, refusals.ModelError)


def test_entity_admission_refuses_same_named_dimensions() -> None:
    catalog = _catalog()
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_entity(
            "N1",
            {
                "name": "order",
                "dimensions": ["orders.status", "customers.status_alias"],
                "identity": {"kind": "SQL_KEY", "dataset": "orders", "key": ["order_id"]},
            },
        )
    assert caught.value.code in (refusals.UNKNOWN_REFERENCE, refusals.SCHEMA_VALIDATION)
    probe = Catalog(require_segment_semantics=False)
    probe.register_source("N1", Source("S1", "sql", "TRINO"))
    probe.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [
                {"name": "order_id", "datatype": "string"},
                {"name": "cust", "datatype": "string"},
                {"name": "region", "datatype": "string", "dimension": True},
            ],
        },
    )
    probe.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["cust"],
            "fields": [
                {"name": "cust", "datatype": "string"},
                {"name": "region", "datatype": "string", "dimension": True},
            ],
        },
    )
    probe.create_relationship(
        "N1",
        {
            "name": "o2c",
            "from": "orders",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["cust"],
            "toColumns": ["cust"],
        },
    )
    with pytest.raises(refusals.ModelError) as caught:
        probe.create_entity(
            "N1",
            {
                "name": "order",
                "dimensions": ["orders.region", "customers.region"],
                "identity": {"kind": "SQL_KEY", "dataset": "orders", "key": ["order_id"]},
            },
        )
    assert caught.value.code == refusals.SCHEMA_VALIDATION


def test_stored_related_dimension_is_compared_on_its_own_dataset() -> None:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "TRINO"))
    catalog.create_dataset(
        "N1",
        {
            "name": "members",
            "source": {"dataSourceId": "S1", "table": "members"},
            "primaryKey": ["member_id"],
            "fields": [
                {"name": "member_id", "datatype": "string"},
                {"name": "cust", "datatype": "string"},
                {"name": "status", "datatype": "string"},
                {"name": "region", "datatype": "string", "dimension": True},
            ],
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["cust"],
            "fields": [
                {"name": "cust", "datatype": "string"},
                {"name": "region", "datatype": "string", "expr": {"column": "cust_region"}, "dimension": True},
            ],
        },
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "m2c",
            "from": "members",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["cust"],
            "toColumns": ["cust"],
        },
    )
    catalog.create_entity(
        "N1",
        {
            "name": "members_member",
            "dimensions": ["customers.region"],
            "identity": {"kind": "SQL_KEY", "dataset": "members", "key": ["member_id"]},
        },
    )
    spec = {
        "member_key": "m.member_id",
        "filters": [{"column": "m.status", "op": "eq", "param": None, "value": "a"}],
        "dimensions": {"region": "m.region"},
    }
    record = FragmentRecord("r", "S1", "members", FragmentSpec.from_dict(copy.deepcopy(spec)))
    rows = migrate_fragments(catalog, "N1", [record], "P")
    assert [(r.status, r.code) for r in rows] == [("refused", refusals.CONFLICTING_ENTITY)]


def test_legacy_1_0_dialect_table_is_unchanged_on_purpose() -> None:
    """Main's 1.0 opt-in form keeps its table; only the 0.2 exporter refuses inexact relabels."""
    assert [internal_dialect_to_osi(d) for d in ("POSTGRESQL", "TRINO", "REDSHIFT", "MYSQL")] == ["ANSI_SQL"] * 4
    doc, report = ossie.export_ossie(_catalog(), "N1", name="n1")
    assert all(
        d["dialect"] != "ANSI_SQL" or "SELECT" not in d["expression"]
        for m in doc["metrics"]
        for d in m["expression"]["dialects"]
    )
    assert Decimal("0") == Decimal(0) and FOREIGN["version"] == "0.2.0.dev0" and report["losses"]


def test_a_dataset_written_for_a_fragment_table_must_not_repeat_a_name() -> None:
    """Two datasets named orders where one is a fragment metric's table: refused; the SQL metrics' own may repeat."""
    datasets = [{"name": "orders", "source": "sales.orders"}, {"name": "orders", "source": "archive.orders"}]
    with pytest.raises(refusals.ModelError, match="two datasets named 'orders'") as refused:
        ossie._refuse_repeated_fragment_tables(datasets, {"archive.orders"})
    assert refused.value.code == refusals.INVALID_DATASET
    ossie._refuse_repeated_fragment_tables(datasets, set())
