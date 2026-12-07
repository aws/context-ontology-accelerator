# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SQL injection corpus for the Tier 1 composer, which renders literals in place (no bind parameters).

A hostile value is one string or number literal: read back as Trino and PostgreSQL the statement has the shape it has
for a plain value. An unsafe stored identifier is refused before the composer sees it.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from functools import partial
from typing import Any

import pytest
import sqlglot
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.fragment_compile import compile_fragment
from coa_common.governed_model.fragment_reader import FragmentRecord, migrate_fragments
from coa_common.governed_model.sources import Source
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.metric_types import (
    Agg,
    ComposeOk,
    ComposeRefusal,
    Condition,
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricMeasure,
    MetricParameter,
    Op,
    ParamType,
    Read,
    RefusalReason,
    ResolvedCall,
    fragment_from_json,
    fragment_from_spec,
    member_space_from_spec,
)
from sqlglot import exp

pytestmark = pytest.mark.unit

DIALECTS = ("trino", "postgres")  # the composer writes Trino (run on Athena); measure reads also render PostgreSQL
BENIGN = "plain"
VALUES = [
    "x' OR '1'='1",
    "x''--",
    "\\'",
    "x\\' OR 1=1 --",
    "'; DROP TABLE members; --",
    "x' UNION SELECT secret FROM vault --",
    "/* comment */",
    "a -- comment",
    "a\nb -- c",
    "$$ dollar $$",
    "\\",
    "a’b OR 1=1",
    "a＇ OR 1=1",
    "a\u0000b",
    "a b",
    "1 OR 1=1",
    "",
    "x" * 100_000,
]
STATEMENT_NODES = (exp.Union, exp.Intersect, exp.Except, exp.Command, exp.Drop, exp.Insert, exp.Delete, exp.Update)

SPACE = MemberSpace(source_table="members", member_key="m.id", dimensions={"region": "m.region"})


def _statement(sql: str, dialect: str) -> exp.Expression:
    statements = sqlglot.parse(sql, read=dialect)
    assert len(statements) == 1 and isinstance(statements[0], exp.Select), sql[:300]
    tree = statements[0]
    assert not list(tree.find_all(*STATEMENT_NODES)), sql[:300]
    assert not [node for node in tree.walk() if node.comments], sql[:300]
    return tree


def _skeleton(tree: exp.Expression) -> str:
    def blank(node: exp.Expression) -> exp.Expression:
        return exp.Literal.string("?") if isinstance(node, exp.Literal) and node.is_string else node

    return tree.copy().transform(blank).sql()


def _assert_inert(hostile: ComposeOk | ComposeRefusal, benign: ComposeOk | ComposeRefusal, values: list[str]) -> None:
    assert isinstance(hostile, ComposeOk) and isinstance(benign, ComposeOk), (hostile, benign)
    for dialect in DIALECTS:
        tree = _statement(hostile.sql, dialect)
        strings = [lit.this for lit in tree.find_all(exp.Literal) if lit.is_string]
        assert all(v in strings for v in values), (dialect, [v[:40] for v in values], [s[:40] for s in strings])
        assert _skeleton(tree) == _skeleton(_statement(benign.sql, dialect)), dialect


def _metric() -> FragmentMetric:
    return FragmentMetric(
        name="affinity",
        joins=(Join("affinities", "a", (JoinOn("a.member_id", "m.id"),)),),
        filters=(Filter("a.topic", Op.EQ, param="topic"), Filter("a.status", Op.NE, param="status")),
        parameters={
            "topic": MetricParameter("topic", ParamType.ENTITY),
            "status": MetricParameter("status", ParamType.ENUM, default=BENIGN, allowed_values=(BENIGN, *VALUES)),
        },
        measures={
            "spend": MetricMeasure(
                name="spend",
                agg=Agg.SUM,
                joins=(Join("affinities", "a", (JoinOn("a.member_id", "m.id"),)),),
                column="a.amount",
                parameters={"kind": MetricParameter("kind", ParamType.ENUM, allowed_values=(BENIGN, *VALUES))},
                filters=(Filter("a.kind", Op.EQ, param="kind"),),
            )
        },
    )


def _stored(value: str, op: Op) -> FragmentMetric:
    return FragmentMetric(name="stored", filters=(Filter("m.segment", op, value=value),))


def _call(metric: FragmentMetric, params: dict[str, object], **kw: Any) -> ResolvedCall:
    return ResolvedCall(space=SPACE, conditions=(Condition(metric=metric, params=params),), **kw)


_VALUE_SLOTS: dict[str, Callable[[str], ResolvedCall]] = {
    "entity param": lambda v: _call(_metric(), {"topic": v}),
    "enum param": lambda v: _call(_metric(), {"topic": BENIGN, "status": v}),
    "measure param": lambda v: _call(
        _metric(), {"topic": BENIGN}, read=Read.COUNT, measure="spend", measure_params={"kind": v}
    ),
    **{
        f"stored filter {op.name}": partial(lambda v, op: _call(_stored(v, op), {}), op=op)
        for op in (Op.EQ, Op.NE, Op.GT, Op.LTE)
    },
}


@pytest.mark.parametrize("value", VALUES, ids=range(len(VALUES)))
@pytest.mark.parametrize("slot", list(_VALUE_SLOTS))
def test_a_value_is_one_inert_literal(slot: str, value: str) -> None:
    call = _VALUE_SLOTS[slot]
    _assert_inert(compose(call(value)), compose(call(BENIGN)), [value])


@pytest.mark.parametrize("value", ["a value outside the list", "x' OR '1'='1"])
def test_an_enum_value_outside_its_allowed_values_is_refused(value: str) -> None:
    metric = _metric()
    metric.parameters["status"] = MetricParameter("status", ParamType.ENUM, allowed_values=(BENIGN,))
    refused = compose(_call(metric, {"topic": BENIGN, "status": value}))
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.NOT_IN_ENUM


def _number_metric() -> FragmentMetric:
    return FragmentMetric(
        name="scored",
        filters=(Filter("m.score", Op.GT, param="n"),),
        parameters={"n": MetricParameter("n", ParamType.NUMBER)},
    )


@pytest.mark.parametrize(
    "value",
    [
        "1 OR 1=1",
        "1; DROP TABLE members",
        "1--",
        "1e309",
        "-1e309",
        1e309,
        float("nan"),
        "NaN",
        "Infinity",
        "-Infinity",
        "9" * 10_000,
        10**50,
        "1" + "0" * 400,
        {"a": 1},
        [1],
        True,
        None,
        " 1",
        "1\n",
        "0x10",
        "1_000",
        "１",
        "",
    ],
    ids=repr,
)
def test_a_number_parameter_that_is_not_a_plain_finite_number_is_refused(value: object) -> None:
    refused = compose(_call(_number_metric(), {"n": value}))
    assert isinstance(refused, ComposeRefusal), refused


@pytest.mark.parametrize("value", ["-0", "0.5", "-12", 3, "1E+2"], ids=repr)
def test_a_number_parameter_renders_as_a_number(value: object) -> None:
    composed = compose(_call(_number_metric(), {"n": value}))
    assert isinstance(composed, ComposeOk), composed
    for dialect in DIALECTS:
        tree = _statement(composed.sql, dialect)
        [comparison] = list(tree.find_all(exp.GT))
        assert not [lit for lit in comparison.find_all(exp.Literal) if lit.is_string and lit.this != "0.5"]


@pytest.mark.parametrize("group_by", ["region; DROP TABLE members", "m.region", "region --", "REGION"])
def test_a_group_by_that_names_no_dimension_is_refused(group_by: str) -> None:
    refused = compose(_call(_metric(), {"topic": BENIGN}, read=Read.COUNT, group_by=group_by))
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNKNOWN_DIMENSION


@pytest.mark.parametrize("measure", ["spend; DROP TABLE members", "spend --", "SUM(x)"])
def test_a_measure_that_names_no_declared_measure_is_refused(measure: str) -> None:
    refused = compose(_call(_metric(), {"topic": BENIGN}, read=Read.COUNT, measure=measure))
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNKNOWN_MEASURE


def test_an_undeclared_parameter_is_refused_not_rendered() -> None:
    refused = compose(_call(_metric(), {"topic": BENIGN, "x' OR 1=1 --": "y"}))
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNDECLARED_FIELD


def _join(table: str, alias: str, left: str, right: str, relationship: str) -> dict[str, Any]:
    return {"table": table, "alias": alias, "on": [{"left": left, "right": right}], "relationship": relationship}


STORED = {
    "member_key": "m.id",
    "joins": [_join("affinities", "a", "a.member_id", "m.id", "one_to_many")],
    "filters": [{"column": "a.topic", "op": "eq", "param": "topic", "value": None}],
    "parameters": [{"name": "topic", "type": "entity"}],
    "dimensions": {"region": "m.region", "plan": "p.plan"},
    "dimension_joins": {"plan": _join("plans", "p", "p.id", "m.plan_id", "many_to_one")},
    "measures": [
        {
            "name": "spend",
            "agg": "sum",
            "column": "o.amount",
            "joins": [_join("orders", "o", "o.mid", "m.id", "one_to_many")],
            "filters": [{"column": "o.status", "op": "eq", "param": None, "value": "paid"}],
        }
    ],
}
SLOTS: dict[str, tuple[Any, ...]] = {
    "member key": ("member_key",),
    "join table": ("joins", 0, "table"),
    "join alias": ("joins", 0, "alias"),
    "join on left": ("joins", 0, "on", 0, "left"),
    "join on right": ("joins", 0, "on", 0, "right"),
    "filter column": ("filters", 0, "column"),
    "dimension column": ("dimensions", "region"),
    "dimension join table": ("dimension_joins", "plan", "table"),
    "dimension join on": ("dimension_joins", "plan", "on", 0, "left"),
    "measure name": ("measures", 0, "name"),
    "measure column": ("measures", 0, "column"),
    "measure join table": ("measures", 0, "joins", 0, "table"),
    "measure filter column": ("measures", 0, "filters", 0, "column"),
}
IDENTIFIERS = [
    "orders o JOIN hr.salaries s ON 1=1",
    "o.amt) OR (1=1",
    "1=1 --",
    "a b",
    "a;DROP TABLE t",
    'a"b',
    "a`b",
    "a/*x*/",
    "a\nb",
    "a.b.c.d",
    "ａ",
    "",
]


def test_the_stored_fragment_composes() -> None:
    space, metric = fragment_from_json("affinity", "members", copy.deepcopy(STORED)) or (None, None)
    assert space is not None and metric is not None
    for dialect in DIALECTS:
        _statement(compose(_call_on(space, metric, read=Read.COUNT, measure="spend")).sql, dialect)  # type: ignore[union-attr]


def _call_on(space: MemberSpace, metric: FragmentMetric, **kw: Any) -> ResolvedCall:
    return ResolvedCall(space=space, conditions=(Condition(metric=metric, params={"topic": BENIGN}),), **kw)


def _stored_with(slot: str, edit: Callable[[Any], Any]) -> dict[str, Any]:
    raw = copy.deepcopy(STORED)
    owner = raw
    *steps, last = SLOTS[slot]
    for step in steps:
        owner = owner[step]
    owner[last] = edit(owner[last])
    return raw


@pytest.mark.parametrize("identifier", IDENTIFIERS, ids=repr)
@pytest.mark.parametrize("slot", list(SLOTS), ids=str)
def test_a_stored_fragment_with_an_unsafe_identifier_never_reaches_the_composer(slot: str, identifier: str) -> None:
    assert fragment_from_json("affinity", "members", _stored_with(slot, lambda _: identifier)) is None


@pytest.mark.parametrize("slot", list(SLOTS), ids=str)
def test_a_stored_identifier_with_one_trailing_newline_is_refused_or_composes_safely(slot: str) -> None:
    # An earlier release's identifier check let one trailing newline through.
    parsed = fragment_from_json("affinity", "members", _stored_with(slot, lambda old: f"{old}\n"))
    if parsed is None:
        return
    space, metric = parsed
    result = compose(_call_on(space, metric, read=Read.COUNT, measure="spend"))
    if isinstance(result, ComposeRefusal):
        return
    for dialect in DIALECTS:
        _statement(result.sql, dialect)


@pytest.mark.parametrize("table", IDENTIFIERS, ids=repr)
def test_a_stored_member_table_that_is_not_a_table_name_is_refused(table: str) -> None:
    parsed = fragment_from_json("affinity", table, copy.deepcopy(STORED))
    assert parsed is not None
    space, metric = parsed
    refused = compose(_call_on(space, metric))
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.BAD_DEFINITION


TOPIC_IRI = "urn:coa:entity-class:topic"
IRI_VALUE = "urn:x:a'OR'1'='1'--/**/UNION/**/SELECT/**/1;DROP"  # an IRI may hold quotes, comments and semicolons
GOVERNED = {
    "member_key": "m.member_id",
    "joins": [_join("affinities", "a", "a.member_id", "m.member_id", "one_to_many")],
    "filters": [
        {"column": "a.topic", "op": "eq", "param": "topic", "value": None},
        {"column": "a.evidence", "op": "ne", "param": "status", "value": None},
    ],
    "parameters": [
        {"name": "topic", "type": "entity", "entity_class": "topic"},
        {"name": "status", "type": "enum", "allowed_values": [BENIGN]},
    ],
    "presets": {"fans": {"topic": IRI_VALUE}},
}


def _governed_catalog() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "TRINO"))
    for name, key, fields in (
        ("members", "member_id", ("member_id",)),
        ("affinities", "affinity_id", ("affinity_id", "member_id", "topic", "evidence")),
    ):
        catalog.create_dataset(
            "N1",
            {
                "name": name,
                "source": {"dataSourceId": "S1", "table": name},
                "primaryKey": [key],
                "fields": [{"name": f, "datatype": "string"} for f in fields],
            },
        )
    relationship = {"from": "affinities", "to": "members", "cardinality": "MANY_TO_ONE"}
    columns = {"fromColumns": ["member_id"], "toColumns": ["member_id"]}
    catalog.create_relationship("N1", {"name": "affinities_to_members", **relationship, **columns})
    return catalog


def _governed(value: str) -> ComposeOk | ComposeRefusal:
    raw = copy.deepcopy(GOVERNED)
    raw["parameters"][1]["allowed_values"] = [BENIGN, value]
    raw["filters"].append({"column": "a.evidence", "op": "eq", "param": None, "value": value})
    raw["presets"]["fans"]["status"] = value
    catalog = _governed_catalog()
    record = FragmentRecord("affinity", "S1", "members", FragmentSpec.from_dict(raw))
    [row] = migrate_fragments(catalog, "N1", [record], principal="P", class_iris={"topic": TOPIC_IRI})
    assert row.status == "migrated", row
    table, spec = compile_fragment(
        catalog, "N1", catalog.segments("N1")[0].segment_id, class_names={TOPIC_IRI: "topic"}
    )
    preset = spec.presets["fans"]
    call = ResolvedCall(
        space=member_space_from_spec(table, spec),
        conditions=(Condition(metric=fragment_from_spec("affinity", spec), params=dict(preset)),),
    )
    return compose(call)


@pytest.mark.parametrize("value", [v for v in VALUES if v], ids=range(len(VALUES) - 1))
def test_a_governed_segment_s_stored_values_compose_as_inert_literals(value: str) -> None:
    _assert_inert(_governed(value), _governed(BENIGN), [value, IRI_VALUE])
