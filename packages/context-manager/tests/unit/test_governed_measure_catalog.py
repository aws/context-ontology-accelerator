# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Metric reads use the stored governed objects.

The governed catalog holds the objects; ``measure_catalog`` projects one namespace onto the
compiler's inputs, so a structured EvaluateMetrics call compiles against what is stored.
"""

from __future__ import annotations

import pytest
import structlog
from coa_common.governed_model import datasets
from coa_common.governed_model.catalog import Catalog, ProbeResult
from coa_common.governed_model.refusals import REGISTRATION_PROBE_FAILED, ModelError
from coa_common.governed_model.sources import Source
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.governed_catalog import governed_relationship_probe, measure_catalog
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import ComposeRefusal, MeasureCatalog, MetricRead, RefusalReason

pytestmark = pytest.mark.unit

JAZZ = "https://example.test/topic/jazz"


def _dataset(name: str, key: str, *fields: dict) -> dict:
    return {
        "name": name,
        "source": {"dataSourceId": "S1", "table": f"shop.{name}"},
        "primaryKey": [key],
        "fields": [{"name": key, "datatype": "string"}, *fields],
    }


_TO_CUSTOMERS = {
    "name": "orders_to_customers",
    "from": "orders",
    "to": "customers",
    "cardinality": "MANY_TO_ONE",
    "fromColumns": ["customer_id"],
    "toColumns": ["customer_id"],
}
_CUSTOMER = {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}}


def _catalog(probe=None) -> Catalog:
    """An empty catalog (probing relationships with ``probe``) with the PostgreSQL source S1 on namespace N1."""
    catalog = Catalog(relationship_probe=probe, require_segment_semantics=False)
    catalog.register_source("N1", Source(data_source_id="S1", language="sql", dialect="POSTGRESQL"))
    return catalog


def _governed() -> tuple[Catalog, dict[str, str]]:
    catalog = _catalog()
    catalog.create_dataset(
        "N1",
        _dataset(
            "customers",
            "customer_id",
            {"name": "region", "datatype": "string", "dimension": True},
            {"name": "is_test", "datatype": "boolean"},
        ),
    )
    catalog.create_dataset(
        "N1",
        _dataset(
            "orders",
            "order_id",
            {"name": "customer_id", "datatype": "string"},
            {"name": "amount", "datatype": "decimal"},
            {"name": "status", "datatype": "string"},
            {"name": "weight", "datatype": "double"},
        ),
    )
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
    for name, many in (("orders_to_customers", "orders"), ("interests_to_customers", "interests")):
        catalog.create_relationship("N1", {**_TO_CUSTOMERS, "name": name, "from": many})
    catalog.create_entity("N1", _CUSTOMER)
    ids = {}
    for doc in (
        {
            "name": "interested_in",
            "scope": {"dataset": "interests"},
            "parameters": [
                {"name": "topic", "type": "entity", "entityClass": "https://example.test/Topic"},
                {"name": "threshold", "type": "number", "minimum": "0", "maximum": "1", "default": "0.5"},
            ],
            "presets": {"fanatics": {"threshold": "0.8"}},
            "body": {"sql": {"predicate": "topic = :topic AND score >= :threshold"}},
        },
        {
            "name": "real_customers",
            "scope": {"dataset": "customers"},
            "body": {"sql": {"predicate": "is_test = FALSE"}},
        },
        {"name": "paid", "scope": {"dataset": "orders"}, "body": {"sql": {"predicate": "status = 'paid'"}}},
    ):
        ids[doc["name"]] = catalog.create_segment("N1", doc).segment_id
    filters = [{"segment": ids["real_customers"]}, {"segment": ids["paid"]}]
    for doc in (
        {
            "name": "revenue",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
            "filters": filters,
        },
        {"name": "avg_order", "dataset": "orders", "measure": {"agg": "AVG", "field": "orders.amount"}},
        {"name": "sum_weight", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.weight"}},
        {
            "name": "regional_revenue",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
            "allowedDimensions": ["customers.region"],
            "allowedFilters": ["orders.status"],
        },
    ):
        catalog.create_metric("N1", doc, principal="P")
    return catalog, ids


def _compiled(request: dict) -> CompiledRead:
    catalog = measure_catalog(_governed()[0], "N1")
    read = bind_metric_request(request, catalog)
    assert isinstance(read, MetricRead), read
    compiled = compile_read(read, catalog)
    assert isinstance(compiled, CompiledRead), compiled
    return compiled


def _jazz(**kw) -> dict:
    return {"entity": "customer", "segments": [{"segment": "interested_in", "params": {"topic": JAZZ}}], **kw}


def test_stored_segment_and_metric_compile_to_the_fact_grain_statement() -> None:
    assert _compiled(_jazz(metrics=["avg_order"])).sql == (
        "SELECT SUM(f.amount) AS sum_value, COUNT(f.amount) AS value_count, COUNT(*) AS row_count,"
        " COUNT(DISTINCT f.order_id) AS fact_count\n"
        "FROM shop.orders f\n"
        "WHERE EXISTS (SELECT 1 FROM shop.interests s0 WHERE s0.customer_id = f.customer_id"
        " AND s0.topic = 'https://example.test/topic/jazz' AND s0.score >= 0.5)"
    )


def test_mandatory_filters_on_the_base_dataset_are_where_terms_and_others_exists() -> None:
    # 'paid' is scoped to orders, the metric's base: a row filter, never a semi-join.
    sql = _compiled(_jazz(metrics=["revenue"])).sql
    assert "WHERE f.status = 'paid' AND EXISTS (" in sql
    assert "EXISTS (SELECT 1 FROM shop.customers s" in sql and ".is_test = FALSE" in sql
    assert sql.count("EXISTS (") == 2


def test_allowed_dimensions_come_from_the_metric_and_allowed_filters_only_narrow() -> None:
    sql = _compiled(_jazz(metrics=["regional_revenue"], groupBy=[{"field": "customers.region"}])).sql
    assert "GROUP BY GROUPING SETS ((j0.region), ())" in sql
    catalog = measure_catalog(_governed()[0], "N1")
    listed = bind_metric_request(  # orders.status is listed but not declared filterable
        _jazz(metrics=["regional_revenue"], filters=[{"field": "orders.status", "op": "eq", "value": "paid"}]), catalog
    )
    assert isinstance(listed, ComposeRefusal) and listed.reason is RefusalReason.UNDECLARED_FILTER
    refused = bind_metric_request(  # the shared validator refuses it before anything compiles
        _jazz(metrics=["avg_order"], filters=[{"field": "orders.status", "op": "eq", "value": "x"}]), catalog
    )
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNDECLARED_FILTER


def test_presets_and_inexact_types_carry_over() -> None:
    catalog = measure_catalog(_governed()[0], "N1")
    request = {
        "entity": "customer",
        "segments": [{"segment": "interested_in", "preset": "fanatics", "params": {"topic": JAZZ}}],
    }
    read = bind_metric_request({**request, "metrics": ["sum_weight"]}, catalog)
    refused = compile_read(read, catalog)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.INEXACT_MEASURE_TYPE
    assert "s0.score >= 0.8" in _compiled({**request, "metrics": ["avg_order"]}).sql


def test_segments_are_also_addressable_by_their_stable_id() -> None:
    catalog, ids = _governed()
    projected = measure_catalog(catalog, "N1")
    by_id = {"entity": "customer", "segments": [{"segment": ids["interested_in"], "params": {"topic": JAZZ}}]}
    read = bind_metric_request({**by_id, "metrics": ["avg_order"]}, projected)
    assert isinstance(read, MetricRead), read


def _governed_with_sql_interface(probe=None) -> Catalog:
    catalog = _catalog(probe)
    catalog.create_dataset(
        "N1",
        _dataset(
            "customers", "customer_id", {"name": "region", "datatype": "string", "dimension": True, "filterable": True}
        ),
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
    catalog.create_relationship("N1", _TO_CUSTOMERS)
    catalog.create_entity("N1", _CUSTOMER)
    for doc in (
        {"name": "avg_order", "dataset": "orders", "measure": {"agg": "AVG", "field": "orders.amount"}},
        {"name": "avg_order_s2", "dataset": "orders", "measure": {"agg": "AVG", "field": "orders.amount"}, "scale": 2},
        {
            "name": "per_member",
            "dataset": "orders",
            "measure": {"agg": "AVG", "field": "orders.amount"},
            "grain": "MEMBER",
        },
        {"name": "revenue", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}},
    ):
        catalog.create_metric("N1", doc, principal="P")
    return catalog


def _read(catalog: MeasureCatalog, metric: str, **kw) -> CompiledRead | ComposeRefusal:
    request = {"entity": "customer", "metrics": [metric], **kw}
    read = bind_metric_request(request, catalog)
    assert isinstance(read, MetricRead), read
    return compile_read(read, catalog)


def test_field_and_metric_scales_set_the_avg_scale() -> None:
    projected = measure_catalog(_governed_with_sql_interface(), "N1")
    default, declared = _read(projected, "avg_order"), _read(projected, "avg_order_s2")
    assert isinstance(default, CompiledRead) and default.scale == 8  # input scale 2 + 6
    assert isinstance(declared, CompiledRead) and declared.scale == 2  # declared


def test_a_member_grain_metric_is_refused() -> None:
    refused = _read(measure_catalog(_governed_with_sql_interface(), "N1"), "per_member")
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_FEATURE


def test_a_field_declared_filterable_admits_query_time_filters() -> None:
    compiled = _read(
        measure_catalog(_governed_with_sql_interface(), "N1"),
        "revenue",
        filters=[{"field": "customers.region", "op": "eq", "value": "West"}],
    )
    assert isinstance(compiled, CompiledRead) and "j0.region = 'West'" in compiled.sql


def test_a_relationship_demoted_by_its_registration_probe_is_undeclared() -> None:
    def execute(sql: str) -> list[dict[str, object]]:
        return [{"customer_id": "C1"}] if "shop.customers" in sql else []

    catalog = _governed_with_sql_interface(probe=governed_relationship_probe(execute))
    stored = catalog.relationships("N1")[0]
    assert stored.demoted and stored.warnings == ("orders_to_customers",)
    request = {"entity": "customer", "metrics": ["revenue"], "groupBy": [{"field": "customers.region"}]}
    refused = bind_metric_request(request, measure_catalog(catalog, "N1"))  # at binding, before filters
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.FAN_OUT_REFUSED


def test_a_passing_probe_keeps_the_declaration() -> None:
    catalog = _governed_with_sql_interface(probe=governed_relationship_probe(lambda _sql: []))
    stored = catalog.relationships("N1")[0]
    assert not stored.demoted and stored.warnings == ()
    assert isinstance(
        _read(measure_catalog(catalog, "N1"), "revenue", groupBy=[{"field": "customers.region"}]), CompiledRead
    )


def test_a_relationship_whose_target_cannot_be_probed_warns_unprobed() -> None:
    # P2: customers has a column alias, so the projection leaves it out and no probe can run.
    executed: list[str] = []

    def execute(sql: str) -> list[dict[str, object]]:
        executed.append(sql)
        return []

    catalog = _catalog(governed_relationship_probe(execute))
    aliased = {"name": "region", "datatype": "string", "expr": {"column": "cust_region"}}
    catalog.create_dataset("N1", _dataset("customers", "customer_id", aliased))
    catalog.create_dataset("N1", _dataset("orders", "order_id", {"name": "customer_id", "datatype": "string"}))
    catalog.create_relationship("N1", _TO_CUSTOMERS)
    stored = catalog.relationships("N1")[0]
    assert executed == []
    assert not stored.demoted
    assert stored.warnings == ("orders_to_customers: unprobed, customers is not projectable",)


def _governed_time(**declared: str) -> Catalog:
    catalog = _catalog()
    catalog.create_dataset("N1", _dataset("customers", "customer_id"))
    catalog.create_dataset(
        "N1",
        _dataset(
            "orders",
            "order_id",
            {"name": "customer_id", "datatype": "string"},
            {"name": "amount", "datatype": "decimal", "scale": 2},
            {
                "name": "order_date",
                "datatype": "date",
                "dimension": {"isTime": True, "grains": ["DAY", "MONTH"], "defaultGrain": "DAY"},
            },
        ),
    )
    catalog.create_relationship("N1", _TO_CUSTOMERS)
    catalog.create_entity("N1", _CUSTOMER)
    catalog.create_metric(
        "N1",
        {
            "name": "revenue",
            "dataset": "orders",
            "measure": {"agg": "SUM", "field": "orders.amount"},
            "timeDimension": "orders.order_date",
            "defaultTimeGrain": "DAY",
            **declared,
        },
        principal="P",
    )
    return catalog


def test_time_fields_and_the_metric_time_dimension_are_projected() -> None:
    projected = measure_catalog(_governed_time(), "N1")
    field = projected.datasets["orders"].fields["order_date"]
    assert (field.is_time, field.grains, field.default_grain) == (True, ("DAY", "MONTH"), "DAY")
    metric = projected.metrics["revenue"]
    assert (metric.time_dimension, metric.default_time_grain) == ("orders.order_date", "DAY")


# A metric with no timezone declaration refuses a time read, never assumes UTC.
def test_a_stored_metric_without_a_timezone_is_never_served_by_time() -> None:
    projected = measure_catalog(_governed_time(), "N1")
    refused = _read(projected, "revenue", timeRange={"start": "2026-04-01", "end": "2026-05-01"})
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.BAD_DEFINITION


# The store admits any zone name the runtime knows, but Postgres would read CET as a fixed offset, so a time read
# refuses it. Whether a host's tz database has CET varies (GitHub's runners do not), so the test supplies a zone list
# that has it instead of depending on the host.
def test_a_stored_metric_with_a_zone_postgres_reads_as_an_offset_is_never_served_by_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(datasets, "_zones", lambda: frozenset({"UTC", "CET", "Europe/Paris"}))
    projected = measure_catalog(_governed_time(timezone="CET", timeSemantics="EVENT"), "N1")
    refused = _read(projected, "revenue", timeRange={"start": "2026-04-01", "end": "2026-05-01"})
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.BAD_DEFINITION


def test_a_metric_with_a_zone_that_is_not_iana_is_refused_at_registration() -> None:
    with pytest.raises(ModelError, match="is not an IANA zone"):
        _governed_time(timezone="Not/AZone", timeSemantics="EVENT")


# --- registration probe failures ------------------


def _raising(_sql: str) -> list[dict[str, object]]:
    raise ConnectionError("could not connect to server at host 10.0.0.1 port 5432 user g10")


def test_a_raising_probe_executor_refuses_and_stores_no_relationship() -> None:
    with pytest.raises(ModelError) as refused:
        _governed_with_sql_interface(probe=governed_relationship_probe(_raising))
    assert refused.value.code == REGISTRATION_PROBE_FAILED


def test_after_a_raising_probe_no_relationship_is_stored() -> None:
    catalog = _catalog(governed_relationship_probe(_raising))
    for name, key in (("customers", "customer_id"), ("orders", "order_id")):
        catalog.create_dataset(
            "N1", _dataset(name, key, {"name": "customer_id" if key == "order_id" else "region", "datatype": "string"})
        )
    with pytest.raises(ModelError):
        catalog.create_relationship("N1", _TO_CUSTOMERS)
    assert catalog.relationships("N1") == []


def test_a_probe_failure_does_not_echo_the_engine_error() -> None:
    with pytest.raises(ModelError) as refused:
        _governed_with_sql_interface(probe=governed_relationship_probe(_raising))
    text = f"{refused.value} {refused.value.message} {refused.value.__cause__}"
    assert "10.0.0.1" not in text and "5432" not in text and "g10" not in text
    # The catalog sink names the raised class only.
    assert refused.value.message.endswith("failed (ProbeEngineError)")


def test_a_probe_failure_is_logged_by_its_class_only() -> None:
    with structlog.testing.capture_logs() as logs, pytest.raises(ModelError):
        _governed_with_sql_interface(probe=governed_relationship_probe(_raising))
    logged = [log for log in logs if log["event"] == "governed_catalog_probe_failed"]
    assert [log["error"] for log in logged] == ["ConnectionError"]
    assert "10.0.0.1" not in str(logged) and "exc_info" not in logged[0]


def _chain(error: BaseException | None) -> list[BaseException]:
    seen: list[BaseException] = []
    while error is not None and error not in seen:
        seen.append(error)
        error = error.__cause__ or error.__context__
    return seen


def test_no_exception_in_a_failed_probe_chain_carries_the_engine_text() -> None:
    with pytest.raises(ModelError) as refused:
        _governed_with_sql_interface(probe=governed_relationship_probe(_raising))
    chain = _chain(refused.value)
    assert all("10.0.0.1" not in str(e) for e in chain), [repr(e) for e in chain]
    assert not any(isinstance(e, ConnectionError) for e in chain)


def test_a_malformed_probe_result_is_refused() -> None:
    with pytest.raises(ModelError) as refused:
        _governed_with_sql_interface(probe=lambda *_: ProbeResult(demoted="yes"))  # type: ignore[arg-type]
    assert refused.value.code == REGISTRATION_PROBE_FAILED and "malformed" in refused.value.message


# --- stored time declarations: Metric.timezone and timeSemantics ---


def test_a_stored_metric_with_a_timezone_is_served_by_time() -> None:
    projected = measure_catalog(_governed_time(timezone="Europe/London", timeSemantics="EVENT"), "N1")
    compiled = _read(projected, "revenue", timeRange={"start": "2026-04-01", "end": "2026-05-01"})
    assert isinstance(compiled, CompiledRead), compiled
    assert "f.order_date >= CAST('2026-04-01' AS DATE) AND f.order_date < CAST('2026-05-01' AS DATE)" in compiled.sql
    assert compiled.resolved_range == ("2026-04-01T00:00:00+01:00", "2026-05-01T00:00:00+01:00")


def test_a_stored_metric_with_a_timezone_groups_by_its_grain() -> None:
    projected = measure_catalog(_governed_time(timezone="Europe/London", timeSemantics="EVENT"), "N1")
    compiled = _read(projected, "revenue", groupBy=[{"field": "orders.order_date", "grain": "MONTH"}])
    assert isinstance(compiled, CompiledRead), compiled
    assert "TO_CHAR(f.order_date, 'YYYY-MM') AS group_key" in compiled.sql and compiled.grain == "MONTH"


def test_a_stored_as_of_metric_reads_one_snapshot() -> None:
    projected = measure_catalog(_governed_time(timezone="UTC", timeSemantics="AS_OF"), "N1")
    compiled = _read(projected, "revenue", timeRange={"start": "2026-04-01", "end": "2026-05-01"})
    assert isinstance(compiled, CompiledRead) and compiled.as_of, compiled


# --- the handler's segment limit reaches the compiler's catalog -----------------------


def test_the_projection_carries_the_deployments_segment_limit() -> None:
    assert measure_catalog(_governed()[0], "N1").max_segments == 8
    raised = measure_catalog(_governed()[0], "N1", max_segments=12)
    assert raised.max_segments == 12
    request = _jazz(metrics=["avg_order"]) | {"segments": _jazz()["segments"] * 12}
    assert not isinstance(bind_metric_request(request, raised), ComposeRefusal)


_COUNTED = (
    "{ SELECT ?member WHERE { ?member <https://example.test/s#placed> ?o } GROUP BY ?member "
    "HAVING (COUNT(DISTINCT ?o) >= ?min_orders) }"
)


def test_a_count_threshold_segment_is_refused_by_name_on_a_sql_source() -> None:
    catalog, _ = _governed()
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    catalog.create_dataset(
        "N1",
        {
            "name": "shoppers",
            "source": {"dataSourceId": "G1", "graphClass": "https://example.test/s#Shopper"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    parameter = {"name": "min_orders", "type": "number", "operator": ">=", "operatorOverride": True}
    doc = {"name": "buyers", "scope": {"dataset": "shoppers"}, "parameters": [parameter], "body": {"sparql": _COUNTED}}
    stored = catalog.create_segment("N1", doc)
    projected = measure_catalog(catalog, "N1")
    assert "buyers" not in projected.segments and stored.segment_id not in projected.segments
    call = {"entity": "customer", "segments": [{"segment": "buyers", "params": {"min_orders": 2}}], "read": "count"}
    refused = bind_metric_request(call, projected)
    assert isinstance(refused, ComposeRefusal), refused
    assert refused.reason is RefusalReason.UNKNOWN_METRIC and "buyers" in refused.detail
