# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Binding a structured EvaluateMetrics request to a metric read.

The metric-read request shape is ``{entity, segments: [{segment, preset?, params?}],
metrics: [name], groupBy?: [{field}], filters?: [{field, op, value}]}``. Every supplied
qualifier is either applied or refused with a typed code before execution; none is dropped.
"""

from __future__ import annotations

import dataclasses
from decimal import Decimal

import pytest
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.metric_types import (
    BoundSegment,
    ComposeRefusal,
    MetricParameter,
    MetricRead,
    Op,
    ParamType,
    QueryFilter,
    RefusalReason,
)

from .test_metric_read_sql import CATALOG, JAZZ

pytestmark = pytest.mark.unit

_IRI_TOPIC = dataclasses.replace(
    CATALOG.segments["interested_in"],
    parameters={
        **CATALOG.segments["interested_in"].parameters,
        "topic": MetricParameter("topic", ParamType.ENTITY, iri=True),
    },
    presets={"interested in": {"threshold": "0.5"}, "fanatics": {"threshold": "0.8"}},
)
_CATALOG = dataclasses.replace(CATALOG, segments={**CATALOG.segments, "interested_in": _IRI_TOPIC})


def _jazz(**params: object) -> dict[str, object]:
    return {"segment": "interested_in", "params": {"topic": JAZZ, **params}}


def _request(*segments: dict[str, object], **kw: object) -> dict[str, object]:
    return {"entity": "customer", "segments": list(segments), "metrics": ["sum_amount"], **kw}


def _bound(request: dict[str, object]) -> MetricRead:
    read = bind_metric_request(request, _CATALOG)
    assert isinstance(read, MetricRead), read
    return read


def _code(request: dict[str, object]) -> RefusalReason:
    read = bind_metric_request(request, _CATALOG)
    assert isinstance(read, ComposeRefusal), read
    return read.reason


def test_metrics_group_by_and_filters_bind_to_one_read() -> None:
    read = _bound(
        _request(
            _jazz(),
            groupBy=[{"field": "customers.region"}],
            filters=[{"field": "orders.product", "op": "eq", "value": "P1"}],
        )
    )
    assert read == MetricRead(
        entity="customer",
        metric="sum_amount",
        segments=(BoundSegment("interested_in", {"topic": JAZZ, "threshold": Decimal("0.5"), "evidence": "observed"}),),
        group_by="customers.region",
        filters=(QueryFilter("orders.product", Op.EQ, ("P1",)),),
    )


def test_presets_bind_exactly() -> None:
    fanatics = {"segment": "interested_in", "preset": "fanatics", "params": {"topic": JAZZ}}
    assert _bound(_request(fanatics)).segments[0].params["threshold"] == Decimal("0.8")
    equal = fanatics | {"params": {"topic": JAZZ, "threshold": Decimal("0.8")}}
    assert _bound(_request(equal)).segments[0].params["threshold"] == Decimal("0.8")
    assert _code(_request(fanatics | {"params": {"topic": JAZZ, "threshold": Decimal("0.5")}})) is (
        RefusalReason.BINDING_CONFLICT
    )
    assert _code(_request(fanatics | {"preset": "nosuch"})) is RefusalReason.UNKNOWN_PRESET


def test_zero_segments_is_every_member() -> None:
    assert _bound(_request()).segments == ()


@pytest.mark.parametrize(
    ("request_", "code"),
    [
        (_request(_jazz(), group_by=[{"field": "customers.region"}]), RefusalReason.UNDECLARED_FIELD),
        (_request(_jazz(), mandatoryFilters=[]), RefusalReason.UNDECLARED_FIELD),
        (
            _request({"segment": "account_type_is", "params": {"kind": "test"}, "replaceMandatory": True}),
            RefusalReason.UNDECLARED_FIELD,
        ),
        # a lone exclusion has no positive segment to narrow (flag off: test_tier1_segment_exclusion).
        (_request(_jazz() | {"polarity": "exclude"}), RefusalReason.UNSUPPORTED_FEATURE),
        (_request(_jazz(), orderBy=[{"metric": "sum_amount"}]), RefusalReason.UNSUPPORTED_FEATURE),
        (_request(_jazz(), limit=1), RefusalReason.UNSUPPORTED_FEATURE),
        (
            _request(_jazz(), groupBy=[{"field": "customers.region"}, {"field": "orders.channel"}]),
            RefusalReason.UNSUPPORTED_FEATURE,
        ),
        # Beyond the default ceiling of 8 segments (3 now bind, test_tier1_segment_logic).
        (_request(*[{"segment": "buyers"}] * 9), RefusalReason.UNSUPPORTED_COMPOSITION),
        (_request(_jazz(), metrics=["nosuch_metric"]), RefusalReason.UNKNOWN_METRIC),
        (_request(_jazz(), metrics=["interested_in"]), RefusalReason.WRONG_KIND),
        (_request({"segment": "sum_amount"}), RefusalReason.WRONG_KIND),
        (_request({"segment": "nosuch_segment"}), RefusalReason.UNKNOWN_METRIC),
        (_request(_jazz(), metrics=["sum_amount", "avg_amount"]), RefusalReason.UNSUPPORTED_COMPOSITION),
        # a declared field's operator outside the enum is not_in_enum, in either form
        (
            _request(_jazz(), filters=[{"field": "orders.product", "op": "LIKE", "value": "P%"}]),
            RefusalReason.NOT_IN_ENUM,
        ),
        (_request(_jazz(), read="members", groupBy=[{"field": "customers.region"}]), RefusalReason.UNSUPPORTED_FEATURE),
    ],
)
def test_qualifiers_that_cannot_apply_are_refused(request_: dict[str, object], code: RefusalReason) -> None:
    assert _code(request_) is code


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"topic": "jazz"}, RefusalReason.INVALID_IRI),
        ({"topic": "https://example.test/a> ?x"}, RefusalReason.INVALID_IRI),
        ({"topic": JAZZ, "evidence": "bad"}, RefusalReason.NOT_IN_ENUM),
        ({"topic": JAZZ, "threshold": "0.6"}, RefusalReason.INVALID_TYPE),
        ({"topic": JAZZ, "threshold": True}, RefusalReason.INVALID_TYPE),
        ({"topic": JAZZ, "threshold": float("nan")}, RefusalReason.INVALID_TYPE),
        ({"topic": JAZZ, "threshold": Decimal("1.5")}, RefusalReason.OUT_OF_BOUNDS),
        ({"topic": JAZZ, "threshold": None}, RefusalReason.INVALID_TYPE),
        ({"topic": JAZZ, "evidence": 1}, RefusalReason.INVALID_TYPE),
        ({}, RefusalReason.UNBOUND_PARAMETER),
        ({"topic": JAZZ, "missing": 1}, RefusalReason.UNDECLARED_FIELD),
        ([], RefusalReason.INVALID_SHAPE),
    ],
)
def test_segment_values_refuse_as_on_members_and_count_reads(params: object, code: RefusalReason) -> None:
    for metric in ("sum_amount", "member_count"):
        assert _code(_request({"segment": "interested_in", "params": params}, metrics=[metric])) is code


def test_undeclared_field_is_reported_before_an_unknown_segment_whatever_the_key_order() -> None:
    late = _request({"segment": "nosuch_segment"}, bogus=1)
    early = {"bogus": 1, **late}
    assert _code(late) is _code(early) is RefusalReason.UNDECLARED_FIELD


def test_wrong_kind_is_reported_before_an_unbound_parameter_in_either_slot_order() -> None:
    kind_first = _request({"segment": "sum_amount"}, {"segment": "interested_in"})
    kind_last = _request({"segment": "interested_in"}, {"segment": "sum_amount"})
    assert _code(kind_first) is _code(kind_last) is RefusalReason.WRONG_KIND


def test_an_unbound_parameter_is_reported_before_any_composition_refusal() -> None:
    # credit_via_orders would refuse fan_out_refused at composition; binding comes first.
    assert _code(_request({"segment": "interested_in"}, metrics=["credit_via_orders"])) is (
        RefusalReason.UNBOUND_PARAMETER
    )


_RED_REVIEW = "red: review finding (binding robustness)"


@pytest.mark.parametrize(
    "request_",
    [
        _request(_jazz(), groupBy=[{}]),
        _request(_jazz(), groupBy=[{"field": 5}]),
        _request(_jazz(), groupBy={"field": "customers.region"}),
        _request(_jazz(), filters=[{"field": "orders.product", "op": ["EQ"], "value": "P1"}]),
        _request(_jazz(), filters=[{"field": "orders.product", "op": "eq"}]),
        _request(_jazz(), filters=[{"field": "orders.product", "op": "eq", "value": None}]),
        _request({"segment": ["buyers"]}),
        _request({"segment": "interested_in", "preset": ["fanatics"], "params": {"topic": JAZZ}}),
        _request(_jazz(), metrics="sum_amount"),
        _request(_jazz(), entity=["customer"]),
    ],
)
def test_malformed_entries_refuse_invalid_shape_never_raise(request_: dict[str, object]) -> None:
    assert _code(request_) is RefusalReason.INVALID_SHAPE


def test_max_members_on_a_metric_read_is_refused_not_ignored() -> None:
    assert _code(_request(_jazz(), maxMembers=1)) is RefusalReason.UNSUPPORTED_FEATURE


@pytest.mark.parametrize("value", [float("inf"), float("nan")])
def test_filter_values_must_be_finite_scalars(value: object) -> None:
    request_ = _request(_jazz(), filters=[{"field": "orders.product", "op": "eq", "value": value}])
    assert _code(request_) in (RefusalReason.INVALID_TYPE, RefusalReason.INVALID_SHAPE)


def test_a_boolean_filter_value_on_a_field_that_is_not_boolean_is_refused_at_binding() -> None:
    # a boolean only fits a boolean field; the shared validator refuses it before anything compiles.
    refused = bind_metric_request(
        _request(_jazz(), filters=[{"field": "orders.product", "op": "eq", "value": True}]), _CATALOG
    )
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.INVALID_TYPE, refused


def test_a_segment_bound_by_its_stable_key_keeps_that_key() -> None:
    by_id = dataclasses.replace(_CATALOG, segments={**_CATALOG.segments, "seg-id-1": _CATALOG.segments["buyers"]})
    read = bind_metric_request(_request({"segment": "seg-id-1"}), by_id)
    assert isinstance(read, MetricRead) and read.segments[0].segment == "seg-id-1"


def test_read_count_and_member_count_are_one_read() -> None:
    # metrics: [member_count] and read: count bind to the same read, so they compile to
    # the same text and return the same value.
    count = {"entity": "customer", "segments": [_jazz()], "read": "count"}
    member_count = {"entity": "customer", "segments": [_jazz()], "metrics": ["member_count"]}
    assert _bound(count) == _bound(member_count)


@pytest.mark.parametrize(
    "request_",
    [
        {"entity": "customer", "segments": [_jazz()], "read": "count", "metrics": ["member_count"]},
        {"entity": "customer", "segments": [_jazz()], "read": "count", "groupBy": [{"field": "customers.region"}]},
    ],
)
def test_other_reads_stay_refused(request_: dict[str, object]) -> None:
    assert _code(request_) in (RefusalReason.UNSUPPORTED_FEATURE, RefusalReason.UNSUPPORTED_COMPOSITION)


def test_a_members_read_follows_the_shared_validator() -> None:
    # a members read without maxMembers is undeclared_field (its bound is required), as the handler answers
    assert _code({"entity": "customer", "segments": [_jazz()], "read": "members"}) is RefusalReason.UNDECLARED_FIELD


@pytest.mark.parametrize("entity", [None, ""])
def test_a_request_without_an_entity_is_invalid_shape(entity: object) -> None:
    request_ = _request(_jazz())
    if entity is None:
        del request_["entity"]
    else:
        request_["entity"] = entity
    assert _code(request_) is RefusalReason.INVALID_SHAPE


@pytest.mark.parametrize("op", ["EQ", "NE", "GT", "GTE", "LT", "LTE"])
def test_the_upper_case_seam_spelling_is_not_in_enum(op: str) -> None:
    request_ = _request(_jazz(), filters=[{"field": "orders.product", "op": op, "value": "P1"}])
    assert _code(request_) is RefusalReason.NOT_IN_ENUM


@pytest.mark.parametrize("op", ["eq", "ne"])  # the ordering ops are pinned in test_tier1_multi_value_filters.py
def test_the_smithy_seam_spelling_the_handler_sends_binds(op: str) -> None:
    read = _bound(_request(_jazz(), filters=[{"field": "orders.product", "op": op, "value": "P1"}]))
    assert read.filters[0].values == ("P1",), read
