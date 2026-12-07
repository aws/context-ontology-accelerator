# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The filter contract at the handler: Cube-idiom filters, typed refusals, and filter-only cohorts.

A filter is ``{dimension, operator, values}``; the legacy ``{field, op, value}`` still answers. Both engines
take the Smithy seam form, so by default every filter reaches them in it and a multi-value filter is served; with
``COA_SMITHY_FILTER_SEAM`` off, a multi-value filter is ``unsupported_feature`` with 0 executions. A count or members
read may name zero segments when a filter is on the entity's own dimensions; a filter-only cohort on other dimensions
is ``unsupported_composition``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from coa_common import filter_options
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics import governed_store
from coa_metrics.api import filters as filter_rules
from coa_metrics.api import graph_source

from .test_evaluate_metrics_graph import declare_member
from .test_evaluate_metrics_operators_and_numbers import _governed  # declares orders.amount filterable on revenue
from .test_evaluate_metrics_segment_logic import _graph, _sql
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

REVENUE = {"entity": "customer", "metrics": ["revenue"]}


def _with(*filters: dict[str, Any]) -> dict[str, Any]:
    return {**REVENUE, "filters": list(filters)}


@pytest.mark.parametrize(("legacy", "new"), [("eq", "equals"), ("ne", "notEquals"), ("gt", "gt"), ("lte", "lte")])
def test_both_forms_of_one_filter_reach_the_seam_alike(legacy: str, new: str) -> None:
    _governed()
    _, old_body, old_exec, old_seen = _sql(_with({"field": "orders.amount", "op": legacy, "value": 5}))
    _, new_body, new_exec, new_seen = _sql(_with({"dimension": "orders.amount", "operator": new, "values": [5]}))
    assert new_body == old_body and new_body["status"] == "ok", new_body
    assert new_seen == old_seen and new_exec.calls == old_exec.calls


def test_by_default_a_multi_value_filter_reaches_tier1_in_the_smithy_seam_form(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both engines accept the Smithy filter form and serve IN / NOT IN by default."""
    monkeypatch.delenv(filter_rules.SMITHY_SEAM_FLAG, raising=False)
    _governed()
    status, body, executor, seen = _sql(_with({"dimension": "orders.amount", "operator": "equals", "values": [5, 7]}))
    assert (status, body["status"], body["answerExecutions"], len(executor.calls)) == (200, "ok", 1, 1), body
    assert seen[0]["filters"] == [{"dimension": "orders.amount", "operator": "equals", "values": [5, 7]}]
    assert " IN (" in executor.calls[0][0]


def test_with_the_switch_off_a_multi_value_filter_is_refused_with_nothing_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The seam switch stays a reversible lever: off, IN / NOT IN is refused before anything runs."""
    monkeypatch.setenv(filter_rules.SMITHY_SEAM_FLAG, "off")
    _governed()
    status, body, executor, seen = _sql(_with({"dimension": "orders.amount", "operator": "equals", "values": [5, 7]}))
    refused = (200, "refused", "unsupported_feature", 0)
    assert (status, body["status"], body["code"], body["answerExecutions"]) == refused
    assert executor.calls == [] and seen == []


@pytest.mark.parametrize(
    ("entry", "code"),
    [
        ({"dimension": "orders.amount", "operator": "equals", "values": []}, "invalid_shape"),
        ({"dimension": "orders.amount", "operator": "gt", "values": [1, 2]}, "invalid_shape"),
        ({"dimension": "orders.amount", "operator": "equals", "values": list(range(51))}, "unsupported_composition"),
        ({"dimension": "orders.amount", "operator": "eq", "values": [5]}, "not_in_enum"),
        ({"dimension": "orders.amount", "operator": "equals", "values": [True]}, "invalid_type"),
        (
            {"dimension": "orders.amount", "operator": "equals", "values": [5], "field": "orders.amount"},
            "invalid_shape",
        ),
        ({"dimension": "orders.amount", "operator": "equals", "values": [5], "or": []}, "undeclared_field"),
        ({"field": "orders.amount", "op": "like", "value": 1}, "not_in_enum"),
    ],
    ids=["empty", "gt-two", "fifty-one", "eq-in-new", "bool", "mixed", "nested", "legacy-like"],
)
def test_an_unreadable_filter_is_a_typed_refusal_with_no_execution(entry: dict[str, Any], code: str) -> None:
    _governed()
    status, body, executor, seen = _sql(_with(entry))
    assert (status, body["status"], body["code"], body["answerExecutions"]) == (200, "refused", code, 0), body
    assert executor.calls == [] and seen == []
    if code == "unsupported_composition":
        assert body["profileVersion"]


@pytest.mark.parametrize(
    ("dimension", "values", "outcome"),
    [
        ("orders.amount", ["5"], "invalid_type"),
        ("orders.amount", [True], "invalid_type"),
        ("orders.amount", [5, "7"], "invalid_type"),
        ("orders.amount", [5], "ok"),
    ],
    ids=["string-for-decimal", "bool-for-decimal", "one-string-among-numbers", "number"],
)
def test_a_filter_value_must_have_its_fields_type_with_no_coercion(
    dimension: str, values: list[Any], outcome: str
) -> None:
    """The type is checked first, against the field's datatype; "5" is never read as 5."""
    _governed()
    status, body, executor, _ = _sql(_with({"dimension": dimension, "operator": "equals", "values": values}))
    assert (status, body.get("code", body["status"])) == (200, outcome), body
    if outcome != "ok":
        assert body["answerExecutions"] == 0 and executor.calls == []


def _sql_catalog() -> Catalog:
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    return catalog


def _households() -> None:
    """A member space whose entity declares its own dimension, households.dma."""
    catalog = _sql_catalog()
    fields = [
        {"name": "household_id", "datatype": "string"},
        {"name": "dma", "datatype": "string", "dimension": True, "filterable": True},
        {"name": "vip", "datatype": "boolean", "dimension": True, "filterable": True},
    ]
    for name in ("households", "visits"):
        source = {"dataSourceId": "S1", "table": name}
        catalog.create_dataset("N1", {"name": name, "source": source, "primaryKey": ["household_id"], "fields": fields})
    identity = {"kind": "SQL_KEY", "dataset": "households", "key": ["household_id"]}
    dimensions = ["households.dma", "households.vip"]
    catalog.create_entity("N1", {"name": "household", "identity": identity, "dimensions": dimensions})


DMA_ONLY = {"entity": "household", "filters": [{"dimension": "households.dma", "operator": "equals", "values": ["X"]}]}


@pytest.mark.parametrize("read", [{"metrics": ["member_count"]}, {"read": "count"}], ids=["member-count", "count"])
def test_a_filter_only_count_on_the_entity_reaches_the_tier1_seam(read: dict[str, Any]) -> None:
    """The handler forwards it; answering it is tier1's half (sql-agg)."""
    _households()
    _, body, _, seen = _sql({**DMA_ONLY, **read})
    assert len(seen) == 1 and not seen[0].get("segments"), body


def test_a_filter_only_members_read_on_the_entity_is_not_refused_by_the_handler() -> None:
    """Tier 1 compile_members serves this filter form."""
    _households()
    _, body, _, _ = _sql({**DMA_ONLY, "read": "members", "maxMembers": 10})
    assert body.get("code") not in ("unsupported_feature", "unsupported_composition"), body


def test_a_filter_only_cohort_off_the_entity_is_unsupported_composition() -> None:
    _households()
    call = {"entity": "household", "metrics": ["member_count"]}
    call["filters"] = [{"dimension": "visits.dma", "operator": "equals", "values": ["X"]}]
    status, body, executor, seen = _sql(call)
    refused = (200, "unsupported_composition", 0, [], [])
    assert (status, body["code"], body["answerExecutions"], executor.calls, seen) == refused


def test_the_seam_operator_map_covers_every_operator() -> None:
    """An operator added to the contract cannot reach today's seam form unmapped."""
    assert set(filter_rules._TO_OP) == set(filter_options.OPERATORS)


def test_an_unknown_entity_in_a_filter_only_call_keeps_its_code(tmp_path: Path) -> None:
    """On the graph route, the entity check's incompatible_member, as before the filter-only rule
    (the filter is on a filterable field, so  field check passes first)."""
    _graph_members_with_fields()
    filters = [{"dimension": "members.age", "operator": "equals", "values": [2]}]
    body, runtime = _graph(tmp_path, {"entity": "nobody", "metrics": ["member_count"], "filters": filters})
    assert (body.get("code"), body.get("answerExecutions"), runtime.requests) == ("incompatible_member", 0, []), body


@pytest.mark.parametrize("read", [{"metrics": ["member_count"]}, {"read": "count"}], ids=["member-count", "count"])
def test_no_segments_and_no_filters_is_unsupported_composition_on_both_routes(
    tmp_path: Path, read: dict[str, Any]
) -> None:
    """With neither segments nor filters the call is refused, with profileVersion, the same on
    the SQL route and the graph route, whether segments is omitted or empty."""
    _households()
    for segments in ({}, {"segments": []}):
        status, body, executor, seen = _sql({"entity": "household", **read, **segments})
        assert (status, body["code"], body["answerExecutions"], executor.calls) == (
            200,
            "unsupported_composition",
            0,
            [],
        )
        assert body["profileVersion"]
    declare_member()
    for segments in ({}, {"segments": []}):
        body, runtime = _graph(tmp_path, {"entity": "member", **read, **segments})
        got = (body["code"], body["answerExecutions"], runtime.requests, bool(body.get("profileVersion")))
        assert got == ("unsupported_composition", 0, [], True), body


@pytest.mark.parametrize(("value", "typed"), [(True, True), (False, True), ("true", False), (1, False), (0, False)])
def test_a_boolean_field_takes_only_json_booleans(value: object, typed: bool) -> None:
    """A boolean accepts only true or false; "true", 1 and 0 are invalid_type, on every layer."""
    _households()
    filters = [{"dimension": "households.vip", "operator": "equals", "values": [value]}]
    _, body, _, _ = _sql({"entity": "household", "metrics": ["member_count"], "filters": filters})
    assert (body.get("code") != "invalid_type") is typed, body


def _equals(dimension: str, *values: Any) -> dict[str, Any]:
    return {"dimension": dimension, "operator": "equals", "values": list(values)}


@pytest.mark.parametrize(
    "filters",
    [
        [_equals("orders.secret", 5)],
        [_equals("orders.secret", "x")],
        [_equals("orders.nosuch", "2")],
        [_equals("orders.nosuch", 2)],
        [_equals("orders.amount", "5"), _equals("orders.nosuch", 5)],
    ],
    ids=["hidden-wrong-type", "hidden-right-type", "unknown-string", "unknown-number", "check-order-across-filters"],
)
def test_a_field_that_is_not_filterable_is_undeclared_filter_whatever_the_value(filters: list[dict[str, Any]]) -> None:
    """Never reveals whether a field exists or its type; a later undeclared field beats an earlier wrong type."""
    _governed()
    status, body, executor, _ = _sql(_with(*filters))
    assert (status, body["code"], body["answerExecutions"], executor.calls) == (200, "undeclared_filter", 0, []), body


def test_an_unknown_entity_with_no_segments_and_no_filters_keeps_its_code(tmp_path: Path) -> None:
    """On the graph route the entity check's incompatible_member, as before."""
    declare_member()
    body, runtime = _graph(tmp_path, {"entity": "nobody", "metrics": ["member_count"]})
    assert (body.get("code"), body.get("answerExecutions"), runtime.requests) == ("incompatible_member", 0, []), body


def test_a_graph_filter_only_call_gives_the_compiler_an_empty_segment_group() -> None:
    """Segments omitted reaches the graph compiler as segments [] (not undeclared_field)."""
    filters = [{"field": "members.age", "op": "GT", "value": 2}]
    request = graph_source.graph_request({"entity": "member", "metrics": ["member_count"], "filters": filters})
    assert request["segments"] == []


def _graph_members_with_fields() -> None:
    """A graph member space whose dataset declares filterable integer and boolean fields."""
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]))
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    member = "https://example.test/schema/Member"
    fields = [
        {"name": "member", "datatype": "iri"},
        {"name": "age", "datatype": "integer", "filterable": True, "expr": {"predicate": "https://example.test/age"}},
        {"name": "vip", "datatype": "boolean", "filterable": True, "expr": {"predicate": "https://example.test/vip"}},
    ]
    source = {"dataSourceId": "G1", "graphClass": member}
    catalog.create_dataset("N1", {"name": "members", "source": source, "primaryKey": ["member"], "fields": fields})
    identity = {"kind": "RDF_IRI", "class": member, "memberVariable": "member"}
    entity = catalog.create_entity("N1", {"name": "member", "identity": identity})
    body = {"sparql": "?member <https://example.test/p> ?o"}
    scope = {"entityId": entity.entity_id}
    catalog.create_segment(
        "N1", {"name": "soccer_demographic", "scope": scope, "body": body, "absence": "no_row_or_edge"}
    )


@pytest.mark.parametrize(
    ("dimension", "value", "typed"),
    [
        ("members.age", "2", False),
        ("members.age", 2.0, False),
        ("members.age", True, False),
        ("members.age", 2, True),
        ("members.vip", "true", False),
        ("members.vip", 1, False),
        ("members.vip", True, True),
    ],
)
def test_the_graph_route_coerces_nothing(tmp_path: Path, dimension: str, value: object, typed: bool) -> None:
    """The same no-coercion check on the graph route, before the runtime."""
    _graph_members_with_fields()
    call = {"entity": "member", "segments": [{"segment": "soccer_demographic"}], "metrics": ["member_count"]}
    call["filters"] = [{"dimension": dimension, "operator": "equals", "values": [value]}]
    body, runtime = _graph(tmp_path, call)
    assert (body.get("code") != "invalid_type") is typed and (bool(runtime.requests) is typed), body


@pytest.mark.parametrize("read", [{"metrics": ["member_count"]}, {"read": "members", "maxMembers": 10}])
def test_no_segments_and_an_undeclared_dimension_is_undeclared_filter(read: dict[str, Any]) -> None:
    """The field step comes before the filter-only composition rule."""
    _households()
    filters = [{"dimension": "households.nosuch", "operator": "equals", "values": ["X"]}]
    status, body, executor, _ = _sql({"entity": "household", **read, "filters": filters})
    assert (status, body["code"], body["answerExecutions"], executor.calls) == (200, "undeclared_filter", 0, []), body


@pytest.mark.parametrize("seam", ["on", "off"])
def test_the_graph_request_keeps_each_filter_in_the_form_the_seam_sent(
    seam: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a legacy filter's op is upper-cased; a Smithy-form filter gains no op member."""
    monkeypatch.setenv(filter_rules.SMITHY_SEAM_FLAG, seam)
    sent = filter_rules.seam_filters([{"dimension": "households.dma", "operator": "equals", "values": ["Lakeside"]}])
    request = graph_source.graph_request({"entity": "household", "read": "count", "filters": sent})
    assert request["filters"] == sent
    assert all("op" not in f for f in request["filters"] if "operator" in f)


@pytest.mark.parametrize(
    "entry",
    [
        {"dimension": "orders.amount", "operator": "gte", "values": [5]},
        {"field": "orders.amount", "op": "ne", "value": 5},
    ],
    ids=["smithy-form", "legacy-form"],
)
def test_the_seam_form_tier1_receives_is_what_the_shared_validator_takes(
    entry: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tier1 validates the filters the handler sends it, so their op is a Smithy value (eq..lte)."""
    monkeypatch.setenv(filter_rules.SMITHY_SEAM_FLAG, "off")
    _governed()
    _, body, _, seen = _sql(_with(entry))
    assert body["status"] == "ok", body
    sent = seen[0]["filters"]
    assert [f["op"] for f in sent] == [{"gte": "gte", "ne": "ne"}[entry.get("operator", entry.get("op"))]]


def _households_with_a_band() -> None:
    """A member space whose entity declares bands.band as a dimension, but not filterable."""
    catalog = _sql_catalog()
    fields = [{"name": "household_id", "datatype": "string"}, {"name": "band", "datatype": "string", "dimension": True}]
    source = {"dataSourceId": "S1", "table": "bands"}
    catalog.create_dataset("N1", {"name": "bands", "source": source, "primaryKey": ["household_id"], "fields": fields})
    identity = {"kind": "SQL_KEY", "dataset": "bands", "key": ["household_id"]}
    catalog.create_entity("N1", {"name": "banded", "identity": identity, "dimensions": ["bands.band"]})


@pytest.mark.parametrize(
    "read",
    [
        {"read": "count"},
        {"read": "members", "maxMembers": 10},
        {"metrics": ["member_count"]},
    ],
    ids=["count", "members", "member-count"],
)
def test_an_entity_dimension_not_declared_filterable_is_undeclared_filter_on_every_read(read: dict[str, Any]) -> None:
    """Being an entity dimension does not make a field filterable; only filterable does."""
    _households_with_a_band()
    filters = [{"dimension": "bands.band", "operator": "equals", "values": ["b1"]}]
    status, body, executor, seen = _sql({"entity": "banded", **read, "filters": filters})
    refused = (200, "refused", "undeclared_filter", 0)
    assert (status, body["status"], body.get("code"), body["answerExecutions"]) == refused, body
    assert executor.calls == [] and seen == []


def _metrics_with_allowed_filters() -> None:
    """orders with filterable amount and status (and a non-filterable note); revenue lists amount and note."""
    catalog = _sql_catalog()
    customers = {"source": {"dataSourceId": "S1", "table": "customers"}, "primaryKey": ["customer_id"]}
    catalog.create_dataset(
        "N1", {"name": "customers", **customers, "fields": [{"name": "customer_id", "datatype": "string"}]}
    )
    orders = [
        {"name": "order_id", "datatype": "string"},
        {"name": "customer_id", "datatype": "string"},
        {"name": "amount", "datatype": "decimal", "filterable": True},
        {"name": "status", "datatype": "string", "filterable": True},
        {"name": "note", "datatype": "string"},
    ]
    source = {"dataSourceId": "S1", "table": "orders"}
    catalog.create_dataset("N1", {"name": "orders", "source": source, "primaryKey": ["order_id"], "fields": orders})
    relationship = {"from": "orders", "to": "customers", "cardinality": "MANY_TO_ONE"}
    keys = {"fromColumns": ["customer_id"], "toColumns": ["customer_id"]}
    catalog.create_relationship("N1", {"name": "orders_to_customers", **relationship, **keys})
    identity = {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}
    catalog.create_entity("N1", {"name": "customer", "identity": identity})
    measure = {"agg": "SUM", "field": "orders.amount"}
    allowed = ["orders.amount", "orders.note"]
    catalog.create_metric(
        "N1", {"name": "revenue", "dataset": "orders", "measure": measure, "allowedFilters": allowed}, "P"
    )
    catalog.create_metric("N1", {"name": "spend", "dataset": "orders", "measure": measure}, "P")


@pytest.mark.parametrize(
    ("metric", "dimension", "value", "allowed"),
    [
        ("revenue", "orders.amount", 5, True),
        ("revenue", "orders.status", "paid", False),
        ("revenue", "orders.note", "x", False),
        ("spend", "orders.status", "paid", True),
        ("spend", "orders.note", "x", False),
    ],
    ids=[
        "listed-and-filterable",
        "filterable-not-listed",
        "listed-not-filterable",
        "no-list-filterable",
        "no-list-not-filterable",
    ],
)
def test_a_filter_needs_a_filterable_field_that_the_metrics_allowed_filters_list(
    metric: str, dimension: str, value: object, allowed: bool
) -> None:
    """A filter is allowed only on a field declared filterable AND, if the metric lists allowedFilters, in it."""
    _metrics_with_allowed_filters()
    filters = [{"dimension": dimension, "operator": "equals", "values": [value]}]
    _, body, _, seen = _sql({"entity": "customer", "metrics": [metric], "filters": filters})
    if allowed:
        assert len(seen) == 1, body
    else:
        assert (body["status"], body.get("code"), body["answerExecutions"], seen) == (
            "refused",
            "undeclared_filter",
            0,
            [],
        )
