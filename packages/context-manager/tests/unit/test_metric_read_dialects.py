# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Metric reads render in their source's SQL dialect, or refuse it.

PostgreSQL and Trino are rendered; the dialect mapping (v2) gives Trino to every source main runs on
Athena, including the Snowflake and Databricks it federates. A dialect the compiler does not
render (MySQL and Redshift) is refused as unsupported_kind before anything runs. Only PostgreSQL has a local
engine, so Trino is pinned by golden text, a sqlglot parse in the trino dialect, and the
measure-shape check run in that dialect.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from decimal import Decimal

import pytest
import sqlglot
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source, source_from_record
from coa_serve.tier1.governed_catalog import measure_catalog
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_evaluate import EvaluateResult, evaluate_metrics
from coa_serve.tier1.metric_types import (
    BoundSegment,
    ComposeRefusal,
    DatasetField,
    Filter,
    MeasureCatalog,
    MetricRead,
    Op,
    QueryFilter,
    RefusalReason,
    SegmentDefinition,
    TimeRange,
)
from sqlglot import exp

from .test_governed_measure_catalog import _dataset
from .test_metric_read_sql import _JAZZ, CATALOG, JAZZ
from .test_metric_read_time import _BUYERS, TIME_CATALOG, _local

pytestmark = pytest.mark.unit


def _item(sub_type: str, query_engine: str, engine: str | None = None) -> dict:
    """A data-source item as main registers it (mapping v2)."""
    item = {"sourceId": "S1", "sourceSubType": sub_type, "queryEngine": query_engine}
    return item | ({"configuration": json.dumps({"engine": engine})} if engine else {})


_GLUE = _item("GLUE_DATABASE", "ATHENA")
_UNRENDERED = [
    _item("JDBC_DATABASE", "JDBC", "MYSQL"),
    _item("JDBC_DATABASE", "JDBC", "REDSHIFT"),
    _item("GLUE_DATABASE", "REDSHIFT"),
]


def _governed(record: dict) -> MeasureCatalog:
    catalog = Catalog()
    catalog.register_source("N1", source_from_record(record))
    catalog.create_dataset(
        "N1", _dataset("customers", "customer_id", {"name": "region", "datatype": "string", "dimension": True})
    )
    catalog.create_dataset(
        "N1",
        _dataset(
            "orders",
            "order_id",
            {"name": "customer_id", "datatype": "string"},
            {"name": "amount", "datatype": "decimal", "scale": 2},
        ),
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "orders_to_customers",
            "from": "orders",
            "to": "customers",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["customer_id"],
            "toColumns": ["customer_id"],
        },
    )
    catalog.create_entity(
        "N1", {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}}
    )
    catalog.create_metric(
        "N1",
        {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}},
        principal="P",
    )
    return measure_catalog(catalog, "N1")


def _trino(catalog: MeasureCatalog) -> MeasureCatalog:
    datasets = {name: dataclasses.replace(d, dialect="TRINO") for name, d in catalog.datasets.items()}
    return dataclasses.replace(catalog, datasets=datasets)


def _trino_compiled(read: MetricRead, catalog: MeasureCatalog) -> CompiledRead:
    compiled = compile_read(read, catalog)
    assert isinstance(compiled, CompiledRead), compiled
    assert compiled.dialect == "TRINO"
    assert len(sqlglot.parse(compiled.sql, read="trino")) == 1
    # Trino's grammar takes only column references inside GROUPING().
    tree = sqlglot.parse_one(compiled.sql, read="trino")
    for grouping in tree.find_all(exp.Grouping):
        assert all(isinstance(a, exp.Column) for a in grouping.expressions or [grouping.this]), grouping.sql()
    assert measure_shape_error(compiled.sql, catalog, dialect="TRINO") is None
    return compiled


def _time_read(metric: str, **kw) -> MetricRead:
    return MetricRead("customer", metric, segments=(_BUYERS,), **kw)


def _with_orders(catalog: MeasureCatalog, *, table: str | None = None, **fields: DatasetField) -> MeasureCatalog:
    """``catalog`` with ``fields`` added to (or replacing those of) its orders dataset, and its table if given."""
    orders = catalog.datasets["orders"]
    orders = dataclasses.replace(orders, fields={**orders.fields, **fields}, table=table or orders.table)
    return dataclasses.replace(catalog, datasets={**catalog.datasets, "orders": orders})


def _with_field(catalog: MeasureCatalog, name: str) -> MeasureCatalog:
    return _with_orders(catalog, **{name: DatasetField(name, "string", dimension=True, filterable=True)})


def _refused_as_unsupported_kind(read: MetricRead, catalog: MeasureCatalog) -> None:
    refused = compile_read(read, catalog)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_KIND, refused


def _typed(dialect: str = "TRINO") -> MeasureCatalog:
    segments = {
        **CATALOG.segments,
        "two_items": SegmentDefinition("two_items", "orders", "customer", (Filter("orders.qty", Op.EQ, value="2"),)),
        "gifts": SegmentDefinition("gifts", "orders", "customer", (Filter("orders.is_gift", Op.EQ, value="true"),)),
    }
    catalog = _with_orders(
        dataclasses.replace(CATALOG, segments=segments),
        order_date=DatasetField("order_date", "date", filterable=True),
        is_gift=DatasetField("is_gift", "boolean", filterable=True),
        qty=DatasetField("qty", "integer", filterable=True),
        placed_local=DatasetField("placed_local", "dateTime", filterable=True),
    )
    return _trino(catalog) if dialect == "TRINO" else catalog


def _filtered(*filters: QueryFilter, segment: str = "buyers") -> MetricRead:
    return MetricRead("customer", "sum_amount", (BoundSegment(segment),), filters=filters)


def _where(term: str) -> str:
    return (
        "SELECT SUM(f.amount) AS sum_value, COUNT(f.amount) AS value_count, COUNT(*) AS row_count,"
        f" COUNT(DISTINCT f.order_id) AS fact_count FROM suite_d_fm.orders f WHERE {term}"
    )


def _evaluate(
    request: dict, catalog: MeasureCatalog, rows: list[dict[str, object]]
) -> tuple[EvaluateResult, list[str]]:
    """``evaluate_metrics`` on an executor that returns ``rows``, and the statements it was given."""
    submitted: list[str] = []

    async def execute(sql: str) -> list[dict[str, object]]:
        submitted.append(sql)
        return rows

    return asyncio.run(evaluate_metrics(request, catalog, execute, guard=lambda _sql: None)), submitted


# --- the governed projection carries the registered source's dialect ----------------


@pytest.mark.parametrize(
    "record", _UNRENDERED, ids=lambda r: f"{r['sourceSubType']}-{r['queryEngine']}-{r.get('configuration', '')}"
)
@pytest.mark.parametrize("group_by", [None, "customers.region"])
def test_an_unrendered_dialect_is_refused_as_unsupported_kind(record: dict, group_by: str | None) -> None:
    _refused_as_unsupported_kind(MetricRead("customer", "revenue", group_by=group_by), _governed(record))


def test_a_jdbc_postgresql_source_still_compiles() -> None:
    projected = _governed(_item("JDBC_DATABASE", "JDBC", "POSTGRESQL"))
    compiled = compile_read(MetricRead("customer", "revenue", group_by="customers.region"), projected)
    assert isinstance(compiled, CompiledRead) and "GROUP BY GROUPING SETS ((j0.region), ())" in compiled.sql


# --- Trino rendering ------------------------------------------------------------------


def test_a_grouped_trino_read_is_the_standard_grouping_sets_statement() -> None:
    compiled = _trino_compiled(
        MetricRead("customer", "sum_amount", (_JAZZ,), group_by="customers.region"), _trino(CATALOG)
    )
    postgres = compile_read(MetricRead("customer", "sum_amount", (_JAZZ,), group_by="customers.region"), CATALOG)
    # The same statement, except that Trino types the fractional threshold for Athena.
    assert compiled.sql == postgres.sql.replace("s0.score >= 0.5", "s0.score >= CAST('0.5' AS DECIMAL(1, 1))")  # type: ignore[union-attr]
    assert "s0.score >= 0.5" in postgres.sql  # type: ignore[union-attr]


def test_a_trino_range_compares_timestamp_with_time_zone_literals() -> None:
    read = _time_read("sum_amount", time_range=TimeRange(start="2026-04-01", end="2026-07-01"))
    sql = _trino_compiled(read, _trino(TIME_CATALOG)).sql
    assert "f.order_ts >= CAST('2026-03-31 23:00:00+00:00' AS TIMESTAMP WITH TIME ZONE)" in sql
    assert "f.order_ts < CAST('2026-06-30 23:00:00+00:00' AS TIMESTAMP WITH TIME ZONE)" in sql
    assert "TIMESTAMPTZ" not in sql


def test_a_trino_month_key_is_date_format_in_the_metric_timezone() -> None:
    read = _time_read("sum_amount", group_by="orders.order_ts", group_grain="MONTH")
    compiled = _trino_compiled(read, _trino(TIME_CATALOG))
    key = "DATE_FORMAT(f.order_ts AT TIME ZONE 'Europe/London', '%Y-%m')"
    assert f"FROM (SELECT f.*, {key} AS coa_time_key FROM suite_d_fm.orders f) f" in compiled.sql
    assert "GROUP BY GROUPING SETS ((f.coa_time_key), ())" in compiled.sql
    assert "TO_CHAR" not in compiled.sql and compiled.grain == "MONTH"


def test_a_trino_date_key_and_range_need_no_zone() -> None:
    read = _time_read(
        "sum_amount_date",
        group_by="orders.order_date",
        group_grain="DAY",
        time_range=TimeRange(start="2026-04-01", end="2026-05-01"),
    )
    sql = _trino_compiled(read, _trino(TIME_CATALOG)).sql
    assert "DATE_FORMAT(f.order_date, '%Y-%m-%d') AS coa_time_key" in sql
    assert "f.order_date >= CAST('2026-04-01' AS DATE) AND f.order_date < CAST('2026-05-01' AS DATE)" in sql


def test_a_trino_week_key_is_the_iso_week() -> None:
    catalog = _trino(TIME_CATALOG)
    weekly = dataclasses.replace(catalog.datasets["orders"].fields["order_date"], grains=("DAY", "WEEK"))
    catalog = _with_orders(catalog, order_date=weekly)
    sql = _trino_compiled(_time_read("sum_amount_date", group_by="orders.order_date", group_grain="WEEK"), catalog).sql
    assert "DATE_FORMAT(f.order_date, '%x-W%v') AS coa_time_key" in sql


def test_a_trino_offset_less_utc_value_is_read_with_timezone() -> None:
    catalog = _local("UTC")
    metric = dataclasses.replace(catalog.metrics["sum_amount_local"], timezone="Europe/London")  # type: ignore[attr-defined]
    catalog = dataclasses.replace(catalog, metrics={**catalog.metrics, "sum_amount_local": metric})  # type: ignore[type-var, attr-defined]
    read = _time_read("sum_amount_local", group_by="orders.order_local_ts", group_grain="MONTH")
    sql = _trino_compiled(read, _trino(catalog)).sql
    assert "DATE_FORMAT(WITH_TIMEZONE(f.order_local_ts, 'UTC') AT TIME ZONE 'Europe/London', '%Y-%m')" in sql


def test_a_trino_offset_less_range_compares_wall_times() -> None:
    read = _time_read("sum_amount_local", time_range=TimeRange(start="2026-04-01", end="2026-05-01"))
    sql = _trino_compiled(read, _trino(_local("Europe/London"))).sql  # type: ignore[arg-type]
    assert "f.order_local_ts >= CAST('2026-04-01 01:00:00' AS TIMESTAMP)" in sql
    assert "WITH_TIMEZONE" not in sql


def test_a_trino_quarter_key_is_refused_as_unsupported_kind() -> None:
    # Trino's date_format has no quarter specifier; no key is guessed.
    read = _time_read("sum_amount", group_by="orders.order_ts", group_grain="QUARTER")
    _refused_as_unsupported_kind(read, _trino(TIME_CATALOG))


def test_datasets_of_different_dialects_in_one_read_are_refused() -> None:
    mixed = dataclasses.replace(
        CATALOG,
        datasets={**CATALOG.datasets, "customers": dataclasses.replace(CATALOG.datasets["customers"], dialect="TRINO")},
    )
    _refused_as_unsupported_kind(MetricRead("customer", "sum_amount", (_JAZZ,), group_by="customers.region"), mixed)


# --- the measure-shape check parses in the read's dialect ----------------------------


def test_the_shape_check_refuses_a_statement_in_another_dialect() -> None:
    read = _time_read("sum_amount", group_by="orders.order_ts", group_grain="MONTH")
    postgres = compile_read(read, TIME_CATALOG)
    trino = compile_read(read, _trino(TIME_CATALOG))
    assert isinstance(postgres, CompiledRead) and isinstance(trino, CompiledRead)
    assert measure_shape_error(postgres.sql, _trino(TIME_CATALOG), dialect="TRINO") is not None  # TO_CHAR format
    assert measure_shape_error(trino.sql, TIME_CATALOG) is not None  # DATE_FORMAT is not Postgres
    assert measure_shape_error(trino.sql, _trino(TIME_CATALOG)) is not None  # Trino tables checked as Postgres


def test_the_shape_check_admits_only_registered_grain_formats() -> None:
    read = _time_read("sum_amount", group_by="orders.order_ts", group_grain="MONTH")
    compiled = compile_read(read, TIME_CATALOG)
    assert isinstance(compiled, CompiledRead)
    hourly = compiled.sql.replace("'YYYY-MM'", "'YYYY-MM-DD HH24'")
    assert hourly != compiled.sql and measure_shape_error(hourly, TIME_CATALOG) is not None


def test_evaluate_metrics_submits_the_trino_statement() -> None:
    segment = {"segment": "interested_in", "params": {"topic": JAZZ}}
    request = {"entity": "customer", "metrics": ["sum_amount"], "segments": [segment]}
    rows = [{"sum_value": Decimal("10.00"), "value_count": 1, "row_count": 1, "fact_count": 1}]
    result, submitted = _evaluate(request, _trino(CATALOG), rows)
    assert result.refusal is None, result.refusal
    assert len(submitted) == 1 and result.compiled is not None and result.compiled.dialect == "TRINO"


_TRINO_MONTH = (
    "SELECT GROUPING(f.coa_time_key) AS is_total, f.coa_time_key AS group_key, SUM(f.amount) AS sum_value,"
    " COUNT(f.amount) AS value_count, COUNT(*) AS row_count, COUNT(DISTINCT f.order_id) AS fact_count\n"
    "FROM (SELECT f.*, DATE_FORMAT(f.order_ts AT TIME ZONE 'Europe/London', '%Y-%m') AS coa_time_key"
    " FROM suite_d_fm.orders f) f\n"
    "WHERE EXISTS (SELECT 1 FROM suite_d_fm.orders s0 WHERE s0.customer_id = f.customer_id)\n"
    "GROUP BY GROUPING SETS ((f.coa_time_key), ())\n"
    "ORDER BY is_total DESC, group_key NULLS LAST\n"
    "LIMIT 1002"
)
_TRINO_MONTH_B1 = (
    "SELECT GROUPING(DATE_FORMAT(f.order_ts AT TIME ZONE 'Europe/London', '%Y-%m')) AS is_total,"
    " DATE_FORMAT(f.order_ts AT TIME ZONE 'Europe/London', '%Y-%m') AS group_key, SUM(f.amount) AS sum_value,"
    " COUNT(f.amount) AS value_count, COUNT(*) AS row_count, COUNT(DISTINCT f.order_id) AS fact_count\n"
    "FROM suite_d_fm.orders f\n"
    "WHERE EXISTS (SELECT 1 FROM suite_d_fm.orders s0 WHERE s0.customer_id = f.customer_id)\n"
    "GROUP BY GROUPING SETS ((DATE_FORMAT(f.order_ts AT TIME ZONE 'Europe/London', '%Y-%m')), ())\n"
    "ORDER BY is_total DESC, group_key NULLS LAST\n"
    "LIMIT 1002"
)


def test_a_time_grouped_trino_read_projects_its_key_in_a_derived_table() -> None:
    # The key is a column of the fact alias, so GROUPING() takes a column reference on Trino.
    read = _time_read("sum_amount", group_by="orders.order_ts", group_grain="MONTH")
    assert _trino_compiled(read, _trino(TIME_CATALOG)).sql == _TRINO_MONTH


def test_the_shape_check_admits_the_derived_key_only_as_rendered() -> None:
    catalog = _trino(TIME_CATALOG)
    assert measure_shape_error(_TRINO_MONTH, catalog, dialect="TRINO") is None
    assert measure_shape_error(_TRINO_MONTH, TIME_CATALOG) is not None  # the derived key is Trino's only


# --- typed literals on Trino ------------------------------------


@pytest.mark.parametrize(
    ("query_filter", "term"),
    [
        (QueryFilter("orders.order_date", Op.GTE, ("2026-04-01",)), "f.order_date >= CAST('2026-04-01' AS DATE)"),
        (QueryFilter("orders.is_gift", Op.EQ, (True,)), "f.is_gift = TRUE"),
        (QueryFilter("orders.qty", Op.EQ, (2,)), "f.qty = 2"),
        (
            QueryFilter("orders.placed_local", Op.LT, ("2026-04-01T08:30:00",)),
            "f.placed_local < CAST('2026-04-01 08:30:00' AS TIMESTAMP)",
        ),
    ],
)
def test_trino_caller_filters_render_typed_literals(query_filter: QueryFilter, term: str) -> None:
    assert term in _trino_compiled(_filtered(query_filter), _typed()).sql


@pytest.mark.parametrize(("segment", "term"), [("two_items", "s0.qty = 2"), ("gifts", "s0.is_gift = TRUE")])
def test_trino_stored_segment_values_render_typed_literals(segment: str, term: str) -> None:
    assert term in _trino_compiled(_filtered(segment=segment), _typed()).sql


@pytest.mark.parametrize(
    ("query_filter", "reason"),
    [
        (QueryFilter("orders.order_date", Op.GTE, ("yesterday",)), RefusalReason.INVALID_TYPE),
        (QueryFilter("orders.is_gift", Op.EQ, ("yes",)), RefusalReason.INVALID_TYPE),
        # a boolean takes only JSON true and false, never the string "true"
        (QueryFilter("orders.is_gift", Op.EQ, ("true",)), RefusalReason.INVALID_TYPE),
        (
            QueryFilter("orders.amount", Op.GT, (Decimal("1" * 39),)),
            RefusalReason.UNSUPPORTED_KIND,
        ),  # Trino max precision 38
    ],
)
def test_trino_filters_that_have_no_typed_literal_are_refused(query_filter: QueryFilter, reason: RefusalReason) -> None:
    catalog = _typed()
    amount = dataclasses.replace(catalog.datasets["orders"].fields["amount"], filterable=True)
    refused = compile_read(_filtered(query_filter), _with_orders(catalog, amount=amount))
    assert isinstance(refused, ComposeRefusal) and refused.reason is reason, refused


def test_postgresql_filters_keep_their_text() -> None:
    compiled = compile_read(_filtered(QueryFilter("orders.order_date", Op.GTE, ("2026-04-01",))), _typed("POSTGRESQL"))
    assert isinstance(compiled, CompiledRead) and "f.order_date >= '2026-04-01'" in compiled.sql


@pytest.mark.parametrize(
    "term", ["f.order_date >= '2026-04-01'", "f.qty = '2'", "f.is_gift = 'true'", "f.order_id = 7"]
)
def test_the_trino_shape_check_refuses_untyped_comparisons(term: str) -> None:
    sql = _where(term)
    catalog = _typed()
    assert measure_shape_error(sql, catalog, dialect="TRINO") is not None
    assert measure_shape_error(sql.replace(term, "f.channel = 'web'"), catalog, dialect="TRINO") is None


# --- the dialect follows the executing engine ------------------------------------------


@pytest.mark.parametrize(
    "item",
    [
        pytest.param(_GLUE, id="glue"),
        pytest.param(_item("JDBC_DATABASE", "ATHENA", "SNOWFLAKE"), id="snowflake-via-athena"),
        pytest.param(_item("DATABRICKS_SQL_WAREHOUSE", "ATHENA"), id="databricks-via-athena"),
        # a PostgreSQL database federated through Athena runs Trino
        pytest.param(_item("JDBC_DATABASE", "ATHENA", "POSTGRESQL"), id="postgresql-via-athena"),
    ],
)
def test_a_source_executed_through_athena_compiles_trino(item: dict) -> None:
    projected = _governed(item)
    assert {d.dialect for d in projected.datasets.values()} == {"TRINO"}
    sql = _trino_compiled(MetricRead("customer", "revenue", group_by="customers.region"), projected).sql
    assert "GROUP BY GROUPING SETS ((j0.region), ())" in sql
    assert "TO_CHAR" not in sql


def test_the_projection_takes_the_dialect_from_the_registered_source_only() -> None:
    # A JDBC PostgreSQL database registered with the Trino dialect (its executing engine) is Trino:
    # tier1 never reads sourceSubType or the JDBC engine itself.
    catalog = Catalog()
    catalog.register_source("N1", Source(data_source_id="S1", language="sql", dialect="TRINO"))
    catalog.create_dataset("N1", _dataset("customers", "customer_id"))
    assert measure_catalog(catalog, "N1").datasets["customers"].dialect == "TRINO"


# --- The derived-key form is a Trino-only variant of registry shape 2; near misses refuse --------

_DERIVED = (
    "FROM (SELECT f.*, DATE_FORMAT(f.order_ts AT TIME ZONE 'Europe/London', '%Y-%m') AS coa_time_key"
    " FROM suite_d_fm.orders f) f"
)
_NEAR_MISSES = {
    "grouping_over_an_expression": _TRINO_MONTH_B1,
    "derived_table_drops_the_fact_columns": _TRINO_MONTH.replace("SELECT f.*, ", "SELECT f.order_id, "),
    "derived_table_filters": _TRINO_MONTH.replace(
        " FROM suite_d_fm.orders f) f", " FROM suite_d_fm.orders f WHERE f.amount > 0) f"
    ),
    "key_on_a_non_time_dimension": _TRINO_MONTH.replace("f.order_ts AT TIME ZONE", "f.channel AT TIME ZONE"),
    "inner_alias_differs": _TRINO_MONTH.replace("FROM suite_d_fm.orders f) f", "FROM suite_d_fm.orders g) f"),
    "star_of_another_alias": _TRINO_MONTH.replace("SELECT f.*, ", "SELECT g.*, "),
    "bare_star": _TRINO_MONTH.replace("SELECT f.*, ", "SELECT *, "),
    "extra_column": _TRINO_MONTH.replace("SELECT f.*, ", "SELECT f.*, f.amount AS extra, "),
    "key_renamed": _TRINO_MONTH.replace("AS coa_time_key FROM", "AS other_key FROM"),
    "inner_group_by": _TRINO_MONTH.replace(" FROM suite_d_fm.orders f) f", " FROM suite_d_fm.orders f GROUP BY 1) f"),
    "inner_limit": _TRINO_MONTH.replace(" FROM suite_d_fm.orders f) f", " FROM suite_d_fm.orders f LIMIT 5) f"),
    "inner_join": _TRINO_MONTH.replace(
        " FROM suite_d_fm.orders f) f",
        " FROM suite_d_fm.orders f LEFT JOIN suite_d_fm.customers c ON c.customer_id = f.customer_id) f",
    ),
    "not_a_catalog_table": _TRINO_MONTH.replace("FROM suite_d_fm.orders f) f", "FROM suite_d_fm.secrets f) f"),
    "nested_derived": _TRINO_MONTH.replace(
        "FROM suite_d_fm.orders f) f", "FROM (SELECT f.* FROM suite_d_fm.orders f) f) f"
    ),
    "key_not_a_registered_format": _TRINO_MONTH.replace("'%Y-%m') AS coa_time_key", "'%Y-%m-%d %H') AS coa_time_key"),
    "key_on_a_non_dimension": _TRINO_MONTH.replace("f.order_ts AT TIME ZONE", "f.amount AT TIME ZONE"),
    "two_derived_tables": _TRINO_MONTH.replace(
        "\nWHERE",
        "\nLEFT JOIN (SELECT j0.*, DATE_FORMAT(j0.region, '%Y') AS coa_time_key FROM suite_d_fm.customers j0) j0"
        " ON j0.customer_id = f.customer_id\nWHERE",
    ),
    "key_used_in_where": _TRINO_MONTH.replace("WHERE EXISTS", "WHERE f.coa_time_key = '2026-04' AND EXISTS"),
    "grouping_over_another_column": _TRINO_MONTH.replace("GROUPING(f.coa_time_key)", "GROUPING(f.order_id)"),
}


@pytest.mark.parametrize("name", sorted(_NEAR_MISSES))
def test_near_misses_of_the_derived_key_form_are_refused(name: str) -> None:
    sql = _NEAR_MISSES[name]
    assert sql != _TRINO_MONTH, name
    assert measure_shape_error(sql, _trino(TIME_CATALOG), dialect="TRINO") is not None, name


def test_the_derived_key_form_is_refused_on_postgresql_even_on_postgresql_tables() -> None:
    assert _DERIVED in _TRINO_MONTH
    assert measure_shape_error(_TRINO_MONTH, TIME_CATALOG, dialect="POSTGRESQL") is not None


# --- reserved words ---------------------------------------------
# Trino's qualifiedName takes no reserved word (local Trino 484 refuses t.order, accepts t.user);
# PostgreSQL accepts any keyword after a dot, so its text is unchanged.


# `f.select` and `f.not` do not parse, and `f.true`/`f.false` parse as booleans, so the AST-only check raised
# ParseError (an untyped 5xx) or missed them. Each refuses unsupported_kind, 0 executions.
_UNPARSEABLE = ["select", "not", "true", "false"]


@pytest.mark.parametrize(
    "word",
    [*["order", "end", "group", "values"], *[pytest.param(w, id=f"unparseable-{w}") for w in _UNPARSEABLE]],
)
def test_a_reserved_word_identifier_is_refused_on_trino(word: str) -> None:
    read = MetricRead("customer", "sum_amount", (_JAZZ,), group_by=f"orders.{word}")
    _refused_as_unsupported_kind(read, _with_field(_trino(CATALOG), word))


@pytest.mark.parametrize("word", ["order", "user", "execute"])
def test_postgresql_and_non_reserved_trino_words_compile(word: str) -> None:
    read = MetricRead("customer", "sum_amount", (_JAZZ,), group_by=f"orders.{word}")
    assert isinstance(compile_read(read, _with_field(CATALOG, word)), CompiledRead)
    if word != "order":
        _trino_compiled(read, _with_field(_trino(CATALOG), word))


def test_the_trino_shape_check_refuses_a_reserved_word_column() -> None:
    assert (
        measure_shape_error(_where("f.order = 'x'"), _with_field(_trino(CATALOG), "order"), dialect="TRINO") is not None
    )


@pytest.mark.parametrize("word", _UNPARSEABLE)
def test_a_reserved_word_field_through_evaluate_has_zero_executions(word: str) -> None:
    request = {
        "entity": "customer",
        "segments": [{"segment": "interested_in", "params": {"topic": JAZZ}}],
        "metrics": ["sum_amount"],
        "groupBy": [{"field": f"orders.{word}"}],
    }
    result, submitted = _evaluate(request, _with_field(_trino(CATALOG), word), [])
    assert result.refusal is not None and result.refusal.reason is RefusalReason.UNSUPPORTED_KIND, result.refusal
    assert result.answer_executions == 0 and submitted == []


def test_a_reserved_word_schema_is_refused_on_trino() -> None:
    catalog = _with_orders(_trino(CATALOG), table="select.orders")
    _refused_as_unsupported_kind(MetricRead("customer", "sum_amount", (_JAZZ,)), catalog)
