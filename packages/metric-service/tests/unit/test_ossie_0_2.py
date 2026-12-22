# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Ossie 0.2 interchange over the governed catalog."""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.metrics import render_measure_sql
from coa_common.governed_model.sources import Source
from coa_metrics import coa_native, ossie

pytestmark = pytest.mark.unit

S = "https://example.test/schema/"


def _dataset(name: str, key: str, fields: list[dict], source: dict | None = None) -> dict:
    source = source or {"dataSourceId": "S1", "table": name}
    return {"name": name, "source": source, "primaryKey": [key], "fields": fields}


def _strings(*names: str) -> list[dict]:
    return [{"name": n, "datatype": "string"} for n in names]


def _legacy(name: str, dialects: dict[str, str], table: str) -> dict:
    return {
        "name": name,
        "measure": {"sqlStatement": {"dialects": dialects, "sourceTable": table, "dataSourceId": "S1"}},
    }


def _relationship(name: str, start: str, end: str, cardinality: str) -> dict:
    columns = {"fromColumns": ["customer_id"], "toColumns": ["customer_id"]}
    return {"name": name, "from": start, "to": end, "cardinality": cardinality, **columns}


def _fresh() -> Catalog:
    c = Catalog(require_segment_semantics=False)
    c.register_source("N1", Source("S1", "sql", "TRINO"))
    c.register_source("N1", Source("G1", "sparql", "1.1"))
    return c


def _catalog() -> Catalog:
    c = _fresh()
    order_date = {"isTime": True, "grains": ["DAY", "MONTH"], "defaultGrain": "MONTH"}
    orders = [
        *_strings("order_id", "customer_id"),
        {"name": "amount", "datatype": "decimal", "scale": 2},
        {"name": "status", "datatype": "string", "dimension": True, "filterable": True},
        {"name": "order_date", "datatype": "date", "dimension": order_date},
        {"name": "created", "datatype": "dateTime"},
    ]
    c.create_dataset("N1", _dataset("orders", "order_id", orders, {"dataSourceId": "S1", "table": "sales.orders"}))
    customers = [
        *_strings("customer_id"),
        {"name": "region", "datatype": "string", "dimension": True},
        {"name": "is_test", "datatype": "boolean"},
    ]
    c.create_dataset("N1", _dataset("customers", "customer_id", customers))
    c.create_dataset("N1", _dataset("profiles", "customer_id", _strings("customer_id")))
    members = [
        {"name": "member", "datatype": "iri"},
        {"name": "region", "datatype": "string", "expr": {"predicate": f"{S}region"}},
    ]
    c.create_dataset("N1", _dataset("members", "member", members, {"dataSourceId": "G1", "graphClass": f"{S}Member"}))
    c.create_relationship("N1", _relationship("orders_to_customers", "orders", "customers", "MANY_TO_ONE"))
    c.create_relationship("N1", _relationship("customers_to_profiles", "customers", "profiles", "ONE_TO_ONE"))
    customer = c.create_entity(
        "N1",
        {
            "name": "customer",
            "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]},
            "dimensions": ["customers.region"],
            "matching": {"subject": ["customers"]},
        },
    )
    member = c.create_entity(
        "N1", {"name": "member", "identity": {"kind": "RDF_IRI", "class": f"{S}Member", "memberVariable": "member"}}
    )
    real = c.create_segment(
        "N1",
        {
            "name": "real_customers",
            "scope": {"dataset": "customers"},
            "body": {"sql": {"predicate": "is_test = FALSE"}},
        },
    )
    c.create_segment(
        "N1",
        {
            "name": "big",
            "scope": {"dataset": "orders"},
            "parameters": [{"name": "floor", "type": "number", "default": "6.0000000000000000001", "minimum": "0"}],
            "presets": {"whales": {"floor": "12345678901234567.89"}, "small": {"floor": "6.50"}},
            "body": {"sql": {"predicate": "amount >= :floor"}},
        },
    )
    fans = {"text": f"?member <{S}likes> <{S}jazz>", "languageVersion": "1.1", "memberVariable": "member"}
    c.create_segment("N1", {"name": "fans", "scope": {"entityId": member.entity_id}, "body": {"sparql": fans}})
    for agg in ("COUNT", "COUNT_DISTINCT", "SUM", "AVG", "MIN", "MAX"):
        c.create_metric(
            "N1",
            {"name": f"m_{agg.lower()}", "dataset": "orders", "measure": {"agg": agg, "field": "orders.amount"}},
            "P",
        )
    c.create_metric(
        "N1",
        {
            "name": "net_revenue",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
            "description": "Revenue net of test accounts",
            "timeDimension": "orders.order_date",
            "defaultTimeGrain": "MONTH",
            "allowedDimensions": ["customers.region"],
            "filters": [{"segment": real.segment_id}],
            "scale": 2,
            "governance": {"businessOwner": "finance"},
        },
        "P",
    )
    c.create_metric(
        "N1", _legacy("legacy_trino", {"TRINO": "SELECT SUM(amount) FROM sales.orders"}, "sales.orders"), "P"
    )
    mixed = {"SNOWFLAKE": "SELECT SUM(amount) FROM orders", "REDSHIFT": "SELECT SUM(amount)::numeric FROM orders"}
    c.create_metric("N1", _legacy("legacy_mixed", mixed, "orders"), "P")
    c.create_metric(
        "N1",
        {"name": "member_total", "dataset": "members", "measure": {"agg": "COUNT_DISTINCT", "field": "members.member"}},
        "P",
    )
    assert customer.entity_id
    return c


def _refused(text: str, code: str, **options: str) -> None:
    target = _fresh()
    with pytest.raises(refusals.ModelError) as caught:
        ossie.import_ossie(text, target, "N1", principal="R", **options)
    assert caught.value.code == code
    assert target.record_keys("N1") == []


def _coa(items: list[dict]) -> dict:
    return json.loads(next(e["data"] for e in items if e["vendor_name"] == "COA"), parse_float=Decimal)


def test_export_validates_against_pinned_ossie_0_2_schema() -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    assert doc["version"] == "0.2.0" and doc["name"] == "n1" and doc["datasets"]
    assert "osi_spec_version" not in doc
    ossie.validate(doc)
    graph_only = _fresh()
    member = [{"name": "member", "datatype": "iri"}]
    graph_only.create_dataset(
        "N1", _dataset("members", "member", member, {"dataSourceId": "G1", "graphClass": f"{S}Member"})
    )
    with pytest.raises(refusals.ModelError) as raised:  # graph objects are extension-only, never placeholders
        ossie.export_ossie(graph_only, "N1", name="g")
    assert raised.value.code == "graph_only_namespace" and "graph-only" in str(raised.value)


def test_schema_pin_tamper(tmp_path: Path) -> None:
    bad = tmp_path / "schema.json"
    bad.write_bytes(ossie.SCHEMA_PATH.read_bytes() + b" ")
    with pytest.raises(ossie.SchemaPinError) as caught:
        ossie.validate({"version": "0.2.0"}, schema_path=bad)
    assert ossie.SCHEMA_SHA256 in str(caught.value)


def test_export_dataset_field_and_relationship_native_forms() -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    orders = next(d for d in doc["datasets"] if d["name"] == "orders")
    assert orders["source"] == "sales.orders" and orders["primary_key"] == ["order_id"]
    assert "data_source_id" not in orders and "synonyms" not in orders
    fields = {f["name"]: f for f in orders["fields"]}
    assert fields["amount"]["datatype"] == "Decimal"
    assert fields["order_date"]["dimension"] == {"is_time": True}
    assert fields["created"]["dimension"] == {"is_time": False}
    assert fields["status"]["expression"] == {"dialects": [{"dialect": "ANSI_SQL", "expression": "status"}]}
    rels = {r["name"]: r for r in doc["relationships"]}
    assert rels["orders_to_customers"] == {
        "name": "orders_to_customers",
        "from": "orders",
        "to": "customers",
        "from_columns": ["customer_id"],
        "to_columns": ["customer_id"],
    }
    assert _coa(rels["customers_to_profiles"]["custom_extensions"]) == {"cardinality": "ONE_TO_ONE"}


def test_measure_expressions_native_and_extension_data_is_json() -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    metrics = {m["name"]: m for m in doc["metrics"]}
    for agg, text in (
        ("count", "COUNT(orders.amount)"),
        ("count_distinct", "COUNT(DISTINCT orders.amount)"),
        ("sum", "SUM(orders.amount)"),
        ("avg", "AVG(orders.amount)"),
        ("min", "MIN(orders.amount)"),
        ("max", "MAX(orders.amount)"),
    ):
        assert metrics[f"m_{agg}"]["expression"]["dialects"] == [{"dialect": "ANSI_SQL", "expression": text}]
    for item in _all_extensions(doc):
        if item["vendor_name"] == "COA":
            assert isinstance(item["data"], str) and isinstance(json.loads(item["data"]), dict)


def _all_extensions(doc: dict) -> list[dict]:
    out = list(doc.get("custom_extensions", []))
    for d in doc["datasets"]:
        out += d.get("custom_extensions", [])
        for f in d.get("fields", []):
            out += f.get("custom_extensions", [])
    for r in doc.get("relationships", []):
        out += r.get("custom_extensions", [])
    for m in doc.get("metrics", []):
        out += m.get("custom_extensions", [])
    return out


def test_unparameterized_segment_is_a_boolean_field_parameterized_is_not() -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    customers = next(d for d in doc["datasets"] if d["name"] == "customers")
    seg = {f["name"]: f for f in customers["fields"]}["real_customers"]
    assert seg["datatype"] == "Boolean"
    assert seg["expression"]["dialects"] == [{"dialect": "ANSI_SQL", "expression": "is_test = FALSE"}]
    assert "segment" in _coa(seg["custom_extensions"])
    orders = next(d for d in doc["datasets"] if d["name"] == "orders")
    assert "big" not in {f["name"] for f in orders["fields"]}


def test_dialects_never_silently_mapped_and_losses_reported() -> None:
    doc, report = ossie.export_ossie(_catalog(), "N1", name="n1")
    metrics = {m["name"]: m for m in doc["metrics"]}
    assert "legacy_trino" not in metrics
    assert metrics["legacy_mixed"]["expression"]["dialects"] == [
        {"dialect": "SNOWFLAKE", "expression": "SELECT SUM(amount) FROM orders"}
    ]
    lost = {(e["object"], e["reason"]) for e in report["losses"]}
    assert ("metric:legacy_trino", "dialect_not_exact") in lost
    assert ("metric:legacy_mixed", "dialect_not_exact") in lost
    assert ("metric:member_total", "graph_source") in lost  # a graph metric goes to the COA-native format
    assert "member_total" not in metrics
    assert all({"object", "path", "reason", "message"} <= set(e) for e in report["losses"] + report["conversions"])


def test_time_grain_has_its_own_key() -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    native = next(m for m in doc["metrics"] if m["name"] == "net_revenue")
    net = _coa(native["custom_extensions"])["metric"]
    assert net["defaultTimeGrain"] == "MONTH" and "time_dimension" not in json.dumps(doc)


def test_own_export_round_trips_losslessly_and_byte_identically() -> None:
    source = _catalog()
    first, _ = ossie.export_ossie(source, "N1", name="n1")
    target = _fresh()
    report = ossie.import_ossie(ossie.dump(first), target, "N1", principal="R")
    assert report["refused"] == []
    second, _ = ossie.export_ossie(target, "N1", name="n1")
    assert ossie.dump(second) == ossie.dump(first)
    big = next(s for s in target.segments("N1") if s.name == "big")
    assert big.parameters[0].default == Decimal("6.0000000000000000001")
    assert big.presets["whales"]["floor"] == Decimal("12345678901234567.89")
    assert str(big.presets["small"]["floor"]) == "6.50"
    legacy = next(m for m in target.metrics("N1") if m.name == "legacy_trino")
    assert dict(legacy.measure.dialects) == {"TRINO": "SELECT SUM(amount) FROM sales.orders"}
    real = next(s for s in target.segments("N1") if s.name == "real_customers")
    assert real.scope.dataset == "customers"


@pytest.mark.parametrize("version", ["0.2.0", "0.2.5", "0.2.10", "0.2.0.dev0", "0.2.3rc1", "0.2.0-rc.1"])
def test_every_ossie_0_2_release_imports_the_same_objects(version: str) -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    target = _fresh()
    report = ossie.import_ossie(ossie.dump({**doc, "version": version}), target, "N1", principal="R")
    assert report["refused"] == []
    assert ossie.dump(ossie.export_ossie(target, "N1", name="n1")[0]) == ossie.dump(doc)


def test_a_yaml_file_of_a_released_0_2_version_imports() -> None:
    text = "version: 0.2.0\nname: x\ndatasets:\n- name: orders\n  source: sales.orders\n  primary_key: [order_id]\n"
    target = _fresh()
    report = ossie.import_ossie(text, target, "N1", principal="R", data_source_id="S1")
    assert report["refused"] == []
    assert [d.name for d in target.datasets("N1")] == ["orders"]


@pytest.mark.parametrize(
    "version",
    ["0.3.0", "0.1.9", "0.1.1", "1.0.0", "1.0", "0.2", "0.2.x", "0.20.0", "00.2.0", "v0.2.0", " 0.2.0", "0.2.0\n"],
)
def test_another_ossie_version_is_refused_naming_what_is_supported(version: str) -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    target = _fresh()
    with pytest.raises(refusals.ModelError) as caught:
        ossie.import_ossie(json.dumps({**doc, "version": version}), target, "N1", principal="R")
    assert (caught.value.code, caught.value.message) == (
        "unsupported_version",
        f"Ossie version {version!r} is not supported: this service imports Ossie 0.2.x",
    )
    assert target.record_keys("N1") == []


def test_version_and_unknown_keys_refused_nothing_stored() -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    for bad in (
        {**doc, "version": 0.2},
        {**doc, "version": ["0.2.0.dev0"]},
        {k: v for k, v in doc.items() if k != "version"},
    ):
        _refused(json.dumps(bad), "unsupported_version")
    tampered = json.loads(json.dumps(doc))
    ext = tampered["datasets"][0]["custom_extensions"][0]
    ext["data"] = json.dumps({**json.loads(ext["data"]), "surprise": 1})
    _refused(json.dumps(tampered), refusals.UNDECLARED_FIELD)
    _refused(json.dumps({**doc, "surprise": 1}), refusals.SCHEMA_VALIDATION)


@pytest.mark.parametrize(
    "text",
    [
        "version: 0.2.0\nversion: 0.2.0\nname: x\ndatasets: []\n",
        "version: 0.2.0\nname: &a x\nalias: *a\ndatasets: []\n",
        "version: !!str 0.2.0\nname: x\ndatasets: []\n",
        '{"version": "0.2.0", "name": "x", "name": "y", "datasets": []}',
    ],
)
def test_strict_loader_refuses_duplicates_anchors_aliases_tags(text: str) -> None:
    _refused(text, "invalid_shape")


FOREIGN = {
    "version": "0.2.0",
    "name": "foreign",
    "datasets": [
        {
            "name": "orders",
            "source": "public.orders",
            "primary_key": ["order_id"],
            "fields": [
                {
                    "name": "order_id",
                    "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "order_id"}]},
                    "datatype": "String",
                },
                {
                    "name": "amount",
                    "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "amount"}]},
                    "datatype": "Decimal",
                    "custom_extensions": [{"vendor_name": "DBT", "data": '{"meta": {"x": 1}}'}],
                },
                {
                    "name": "shipped",
                    "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "shipped"}]},
                    "datatype": "Date",
                    "dimension": {"is_time": True},
                },
                {
                    "name": "is_big",
                    "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "amount > 100"}]},
                    "datatype": "Boolean",
                },
            ],
        },
        {
            "name": "events",
            "source": "public.events",
            "fields": [{"name": "kind", "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "kind"}]}}],
        },
    ],
    "metrics": [
        {"name": "revenue", "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "SUM(orders.amount)"}]}}
    ],
}


def test_foreign_file_imports_with_fail_closed_defaults() -> None:
    target = _fresh()
    report = ossie.import_ossie(json.dumps(FOREIGN), target, "N1", principal="R", data_source_id="S1")
    entities = target.entities("N1")
    assert [(e.identity.dataset, e.identity.key) for e in entities] == [("orders", ("order_id",))]
    assert target.segments("N1") == []
    for dataset in target.datasets("N1"):
        assert all(f.dimension is None for f in dataset.fields)
    revenue = target.metrics("N1")[0]
    assert (revenue.measure.agg, revenue.measure.field) == ("SUM", "orders.amount")
    assert {"object": "field:orders.amount", "vendor_name": "DBT"} in [
        {k: c[k] for k in ("object", "vendor_name")} for c in report["carried"]
    ]
    again, _ = ossie.export_ossie(target, "N1", name="foreign")
    # The key-less "events" dataset is now stored too, so the dataset is found by name.
    orders = next(d for d in again["datasets"] if d["name"] == "orders")
    amount = {f["name"]: f for f in orders["fields"]}["amount"]
    assert {"vendor_name": "DBT", "data": '{"meta": {"x": 1}}'} in amount["custom_extensions"]


def test_default_export_version_is_0_2() -> None:
    assert ossie.export_ossie(_catalog(), "N1", name="n1")[0]["version"] == "0.2.0"


_INVENTORY = {
    "model": {"formatVersion", "segments", "metrics", "relationships"},
    "dataset": {"dataSourceId", "sourceKind", "entity"},
    "field": {"dimension", "filterable", "scale", "datatype", "predicate", "segment"},
    "relationship": {"cardinality"},
    "metric": {"metric"},
}


def test_extension_content_allowlist() -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    levels = [("model", doc.get("custom_extensions", []))]
    for d in doc["datasets"]:
        levels.append(("dataset", d.get("custom_extensions", [])))
        levels += [("field", f.get("custom_extensions", [])) for f in d.get("fields", [])]
    levels += [("relationship", r.get("custom_extensions", [])) for r in doc.get("relationships", [])]
    levels += [("metric", m.get("custom_extensions", [])) for m in doc.get("metrics", [])]
    for level, items in levels:
        for item in items:
            assert set(json.loads(item["data"])) <= _INVENTORY[level], level
    native = {m["name"] for m in doc["metrics"]}
    for item in doc["custom_extensions"]:
        model = json.loads(item["data"])
        assert not native & {m["name"] for m in model.get("metrics", [])}


def test_extension_body_language_keyed_and_unknown_language_refused() -> None:
    """Bodies are keyed by language; SQL ones ride in Ossie, SPARQL ones only in the COA-native document."""
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    model = json.loads(doc["custom_extensions"][0]["data"])
    assert {next(iter(s["body"])) for s in model["segments"]} == {"sql"}
    native = coa_native.export_coa_native(_catalog(), "N1", name="n1")
    fans = next(
        d["document"] for d in native["documents"] if d["kind"] == "segment" and d["document"]["name"] == "fans"
    )
    assert fans["body"]["sparql"]["languageVersion"] == "1.1" and fans["body"]["sparql"]["memberVariable"] == "member"
    big = next(s for s in model["segments"] if s["name"] == "big")
    big["body"] = {"openCypher": {"q": "MATCH (n)"}}
    doc["custom_extensions"][0]["data"] = json.dumps(model)
    _refused(json.dumps(doc), refusals.UNSUPPORTED_KIND)


_SIX = ("POSTGRESQL", "TRINO", "REDSHIFT", "MYSQL", "SNOWFLAKE", "DATABRICKS")


def _legacy_six() -> Catalog:
    c = _fresh()
    c.create_dataset("N1", _dataset("t", "id", _strings("id")))
    for dialect in _SIX:
        c.create_metric("N1", _legacy(f"m_{dialect.lower()}", {dialect: f"SELECT 1 /* {dialect} */"}, "t"), "P")
    return c


def test_dialect_round_trip_six_dialects() -> None:
    doc, _ = ossie.export_ossie(_legacy_six(), "N1", name="six")
    target = _fresh()
    ossie.import_ossie(ossie.dump(doc), target, "N1", principal="R")
    restored = {m.name: dict(m.measure.dialects) for m in target.metrics("N1")}
    assert restored == {f"m_{d.lower()}": {d: f"SELECT 1 /* {d} */"} for d in _SIX}


def test_native_only_export_has_no_losses() -> None:
    c = _fresh()
    c.create_dataset(
        "N1", _dataset("orders", "order_id", [*_strings("order_id"), {"name": "amount", "datatype": "decimal"}])
    )
    c.create_metric(
        "N1", {"name": "total", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    assert ossie.export_ossie(c, "N1", name="n")[1]["losses"] == []


def _tamper(doc: dict, locate: Callable[[dict], dict], extra: dict) -> str:
    copy_ = json.loads(json.dumps(doc))
    holder = locate(copy_)
    coa = next(e for e in holder["custom_extensions"] if e["vendor_name"] == "COA")
    coa["data"] = json.dumps({**json.loads(coa["data"]), **extra})
    return json.dumps(copy_)


@pytest.mark.parametrize(
    "locate",
    [
        lambda d: d,
        lambda d: next(x for x in d["datasets"] if x["name"] == "orders"),
        lambda d: next(
            f for f in next(x for x in d["datasets"] if x["name"] == "orders")["fields"] if f["name"] == "amount"
        ),
        lambda d: next(r for r in d["relationships"] if r["name"] == "customers_to_profiles"),
        lambda d: next(m for m in d["metrics"] if m["name"] == "m_sum"),
    ],
)
def test_unknown_key_every_extension_level(locate: Callable[[dict], dict]) -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    _refused(_tamper(doc, locate, {"surprise": "x"}), refusals.UNDECLARED_FIELD)


def test_json_string_duplicate_key_inside_an_extension() -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    ext = doc["datasets"][0]["custom_extensions"][0]
    ext["data"] = ext["data"][:-1] + ', "sourceKind": "table"}'
    _refused(json.dumps(doc), "invalid_shape")


def _model_with_default(value: object) -> str:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="n1")
    model = json.loads(doc["custom_extensions"][0]["data"])
    big = next(s for s in model["segments"] if s["name"] == "big")
    if value is _OMIT:
        big["parameters"][0].pop("default")
    else:
        big["parameters"][0]["default"] = value
    doc["custom_extensions"][0]["data"] = json.dumps(model)
    return json.dumps(doc)


_OMIT = object()


def test_unquoted_number_in_a_decimal_slot_is_invalid_type() -> None:
    _refused(_model_with_default(0.8), "invalid_type")


def test_omitted_null_and_zero_stay_distinct() -> None:
    target = _fresh()
    ossie.import_ossie(_model_with_default(_OMIT), target, "N1", principal="R")
    assert next(s for s in target.segments("N1") if s.name == "big").parameters[0].default is None
    with pytest.raises(refusals.ModelError):
        ossie.import_ossie(_model_with_default(None), _fresh(), "N1", principal="R")
    zero = _fresh()
    ossie.import_ossie(_model_with_default("0"), zero, "N1", principal="R")
    assert next(s for s in zero.segments("N1") if s.name == "big").parameters[0].default == Decimal("0")


@pytest.mark.parametrize(
    "expression",
    [
        "SUM((SELECT amount FROM orders))",
        "SUM(ABS(orders.amount))",
        "SUM(orders.amount) OVER (PARTITION BY orders.status)",
        "SELECT SUM(amount) FROM orders",
        "SUM(orders.amount); DROP TABLE orders",
        "SUM(amount) OVER ()",
    ],
)
def test_foreign_measure_shapes_outside_the_grammar_refused(expression: str) -> None:
    bad = json.loads(json.dumps(FOREIGN))
    bad["metrics"][0]["expression"]["dialects"][0]["expression"] = expression
    _refused(json.dumps(bad), refusals.UNSUPPORTED_SYNTAX, data_source_id="S1")


def test_foreign_vendor_extension_has_no_effect_on_compiled_queries() -> None:
    def compiled(doc: dict) -> str:
        target = _fresh()
        ossie.import_ossie(json.dumps(doc), target, "N1", principal="R", data_source_id="S1")
        metric = target.metrics("N1")[0]
        return render_measure_sql(metric, target.get_dataset("N1", "orders"), "TRINO")

    plain = json.loads(json.dumps(FOREIGN))
    for f in plain["datasets"][0]["fields"]:
        f.pop("custom_extensions", None)
    assert compiled(FOREIGN) == compiled(plain)


def test_metric_time_declarations_round_trip() -> None:
    source = _catalog()
    source.create_metric(
        "N1",
        {
            "name": "zoned_revenue",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
            "timeDimension": "orders.order_date",
            "timezone": "Europe/London",
            "timeSemantics": "AS_OF",
        },
        "P",
    )
    document, _ = ossie.export_ossie(source, "N1", name="n1")
    target = _fresh()
    assert ossie.import_ossie(ossie.dump(document), target, "N1", principal="R")["refused"] == []
    zoned = next(m for m in target.metrics("N1") if m.name == "zoned_revenue")
    assert (zoned.timezone, zoned.time_semantics) == ("Europe/London", "AS_OF")


def _graph_metrics(ids: list[str]) -> Catalog:
    minted = iter(ids)
    c = Catalog(new_id=lambda: next(minted), require_segment_semantics=False)
    c.register_source("N1", Source("G1", "sparql", "1.1"))
    graph = {"dataSourceId": "G1", "graphClass": "https://example.test/Member"}
    c.create_dataset("N1", _dataset("members", "member", [{"name": "member", "datatype": "iri"}], graph))
    c.register_source("N1", Source("S1", "sql", "TRINO"))  # a relational dataset, so the namespace exports
    c.create_dataset("N1", _dataset("t", "id", _strings("id")))
    for name in ("alpha", "beta"):
        c.create_metric(
            "N1", {"name": name, "dataset": "members", "measure": {"agg": "COUNT", "field": "members.member"}}, "P"
        )
    return c


def test_loss_report_order_is_deterministic() -> None:
    _, first = ossie.export_ossie(
        _graph_metrics(["01J000000000000000000000A1", "01J000000000000000000000B2"]), "N1", name="n1"
    )
    _, second = ossie.export_ossie(
        _graph_metrics(["01J000000000000000000000B2", "01J000000000000000000000A1"]), "N1", name="n1"
    )
    assert [x["object"] for x in first["losses"] if x["object"].startswith("metric:")] == [
        "metric:alpha",
        "metric:beta",
    ]
    assert first["losses"] == second["losses"]


@pytest.mark.parametrize(
    ("record", "mapped"),
    [
        ('{"dataSourceId":"old","n":1.10}', '{"dataSourceId":"new","n":1.10}'),  # compact separators
        ('{"dataSource\\u0049d": "old", "n": 1.10}', '{"dataSource\\u0049d": "new", "n": 1.10}'),  # an escaped key
        (
            '{"joins": [{"dataSourceId": "old"}], "dataSourceId": "old"}',  # a nested member first
            '{"joins": [{"dataSourceId": "old"}], "dataSourceId": "new"}',
        ),
        (
            '{"dataSourceId": "x", "dataSourceId": "old"}',
            '{"dataSourceId": "x", "dataSourceId": "new"}',
        ),  # the last wins
    ],
)
def test_a_fragment_record_has_its_own_source_mapped_whatever_its_spelling(record: str, mapped: str) -> None:
    assert ossie._mapped_record(record, {"old": "new"}) == mapped


def test_foreign_metric_outside_the_grammar_refused_nothing_stored() -> None:
    bad = json.loads(json.dumps(FOREIGN))
    bad["metrics"][0]["expression"]["dialects"][0]["expression"] = "SUM(amount) OVER ()"
    target = _fresh()
    with pytest.raises(refusals.ModelError) as caught:
        ossie.import_ossie(json.dumps(bad), target, "N1", principal="R", data_source_id="S1")
    assert caught.value.code == refusals.UNSUPPORTED_SYNTAX
    assert target.record_keys("N1") == []


@pytest.mark.parametrize(
    ("column", "expression"),
    [
        ("amt", "amt >= 100"),
        *(
            (word, f'"{word}" >= 100')
            for word in (
                "and",
                "order",
                "group",
                "by",
                "user",
                "value",
                "key",
                "window",
                "array",
                "qualify",
                "limit",
                "partition",
                "offset",
                "primary",
                "check",
                "true",
                "false",
                "null",
            )
        ),
    ],
)
def test_segment_source_column_round_trip(column: str, expression: str) -> None:
    catalog = _fresh()
    fields = [*_strings("id"), {"name": "amount", "datatype": "integer", "expr": {"column": column}}]
    catalog.create_dataset("N1", _dataset("orders", "id", fields))
    segment = catalog.create_segment(
        "N1", {"name": "large", "scope": {"dataset": "orders"}, "body": {"sql": {"predicate": "amount >= 100"}}}
    )
    doc, _ = ossie.export_ossie(catalog, "N1", name="orders")
    field = next(f for f in doc["datasets"][0]["fields"] if f["name"] == "large")
    assert field["expression"]["dialects"][0]["expression"] == expression
    target = _fresh()
    ossie.import_ossie(ossie.dump(doc), target, "N1", principal="R")
    assert target.segments("N1")[0].body == segment.body


@pytest.mark.parametrize(
    ("names", "reason"),
    [
        ([], "predicateFields must name a field for each comparison"),
        ("is_test", "predicateFields must name a field for each comparison"),
        (["unknown"], "predicateFields names unknown field 'unknown' for source column 'is_test'"),
        (["region"], "field 'region' reads source column 'region', but the predicate uses 'is_test'"),
    ],
)
def test_segment_predicate_fields_must_match_each_source_column(names: object, reason: str) -> None:
    doc, _ = ossie.export_ossie(_catalog(), "N1", name="customers")
    dataset = next(d for d in doc["datasets"] if d["name"] == "customers")
    field = next(f for f in dataset["fields"] if f["name"] == "real_customers")
    extension = next(e for e in field["custom_extensions"] if e["vendor_name"] == "COA")
    payload = json.loads(extension["data"])
    payload["segment"]["predicateFields"] = names
    extension["data"] = json.dumps(payload)
    with pytest.raises(refusals.ModelError) as error:
        ossie.import_ossie(ossie.dump(doc), _fresh(), "N1", principal="R")
    assert error.value.code == refusals.SCHEMA_VALIDATION
    assert error.value.message == f"field:customers.real_customers: {reason}"


@pytest.mark.parametrize(
    ("agg", "native"), [("SUM", 'SUM("window"."order")'), ("COUNT_DISTINCT", 'COUNT(DISTINCT "window"."order")')]
)
def test_aggregate_reserved_identifiers_round_trip(agg: str, native: str) -> None:
    source = _fresh()
    source.create_dataset("N1", _dataset("window", "id", [*_strings("id"), {"name": "order", "datatype": "integer"}]))
    metric = source.create_metric(
        "N1", {"name": "total", "dataset": "window", "measure": {"agg": agg, "field": "window.order"}}, "P"
    )
    doc, _ = ossie.export_ossie(source, "N1", name="orders")
    assert doc["metrics"][0]["expression"]["dialects"][0]["expression"] == native
    target = _fresh()
    ossie.import_ossie(ossie.dump(doc), target, "N1", principal="R")
    assert target.metrics("N1")[0].measure == metric.measure
    field = next(f for f in target.datasets("N1")[0].fields if f.name == "order")
    # the quoted field imports back to its name/column, not "order" quoted or empty
    assert (field.column or field.name) == "order"


def test_a_quoted_reserved_column_keeps_its_recorded_case() -> None:
    """A quoted identifier keeps the catalog's exact recorded column case: DATE exports "DATE", date exports "date"."""
    source = _fresh()
    fields = [
        {"name": "upper", "datatype": "integer", "expr": {"column": "DATE"}},
        {"name": "lower", "datatype": "integer", "expr": {"column": "date"}},
    ]
    source.create_dataset("N1", _dataset("orders", "id", [*_strings("id"), *fields]))
    source.create_segment(
        "N1",
        {"name": "d", "scope": {"dataset": "orders"}, "body": {"sql": {"predicate": "upper >= 1 AND lower >= 2"}}},
    )
    doc, _ = ossie.export_ossie(source, "N1", name="orders")
    field = next(f for f in doc["datasets"][0]["fields"] if f["name"] == "d")
    assert field["expression"]["dialects"][0]["expression"] == '"DATE" >= 1 AND "date" >= 2'


def test_swapped_segment_columns_restore_both_comparisons() -> None:
    source = _fresh()
    fields = [
        {"name": name, "datatype": "integer", "expr": {"column": column}}
        for name, column in [("a", "window"), ("window", "a")]
    ]
    source.create_dataset("N1", _dataset("orders", "id", [*_strings("id"), *fields]))
    segment = source.create_segment(
        "N1",
        {"name": "large", "scope": {"dataset": "orders"}, "body": {"sql": {"predicate": "window >= 4 AND a <= 9"}}},
    )
    doc, _ = ossie.export_ossie(source, "N1", name="orders")
    field = next(f for f in doc["datasets"][0]["fields"] if f["name"] == "large")
    assert field["expression"]["dialects"][0]["expression"] == 'a >= 4 AND "window" <= 9'
    target = _fresh()
    ossie.import_ossie(ossie.dump(doc), target, "N1", principal="R")
    assert target.segments("N1")[0].body == segment.body


def test_reserved_set_is_the_sqlglot_union_plus_the_residual_file() -> None:
    """The reserved set is sqlglot's per-dialect union plus the residual data file: a word only one target engine
    reserves ('struct', DuckDB) and a residual-file word ('date') are both quoted, a plain column is left bare, and
    it all round-trips back through import."""
    source = _fresh()
    fields = [
        {"name": "only_duckdb", "datatype": "integer", "expr": {"column": "struct"}},
        {"name": "residual", "datatype": "integer", "expr": {"column": "date"}},
        {"name": "plain", "datatype": "integer", "expr": {"column": "amount"}},
    ]
    source.create_dataset("N1", _dataset("orders", "id", [*_strings("id"), *fields]))
    segment = source.create_segment(
        "N1",
        {
            "name": "hot",
            "scope": {"dataset": "orders"},
            "body": {"sql": {"predicate": "only_duckdb >= 1 AND residual >= 2 AND plain >= 3"}},
        },
    )
    doc, _ = ossie.export_ossie(source, "N1", name="orders")
    field = next(f for f in doc["datasets"][0]["fields"] if f["name"] == "hot")
    assert field["expression"]["dialects"][0]["expression"] == '"struct" >= 1 AND "date" >= 2 AND amount >= 3'
    target = _fresh()
    ossie.import_ossie(ossie.dump(doc), target, "N1", principal="R")
    assert target.segments("N1")[0].body == segment.body
