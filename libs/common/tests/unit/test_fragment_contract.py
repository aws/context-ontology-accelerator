# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the shared fragment contract: serialization + structural validation."""

from __future__ import annotations

import json

import pytest
from coa_common.fragment_contract import (
    Filter,
    FragmentSpec,
    Join,
    JoinOn,
    MetricMeasure,
    MetricParameter,
    body_shape_error,
    structural_errors,
)

pytestmark = pytest.mark.unit


def _spec() -> FragmentSpec:
    return FragmentSpec(
        member_key="m.id",
        joins=[Join("affinities", "a", [JoinOn("a.member_id", "m.id")], "many_to_one")],
        filters=[Filter("a.topic_id", "eq", param="topic")],
        parameters=[
            MetricParameter("topic", "entity", entity_class="topic"),
            MetricParameter("threshold", "number", default="0.5", omit_when_negated=True),
        ],
        presets={"fanatics": {"topic": "jazz"}},
        dimensions={"region": "m.region", "studio_city": "w.studio_city"},
        dimension_joins={"studio_city": Join("workouts", "w", [JoinOn("w.member_id", "m.id")], "one_to_many")},
        subject=["subscribers"],
        numeric=["age"],
        measures=[MetricMeasure("orders", "count", filters=[Filter("o.status", "eq", value="paid")])],
    )


def test_round_trips_through_json() -> None:
    spec = _spec()
    assert FragmentSpec.from_json(spec.to_json()) == spec


def test_record_stored_before_omit_when_negated_loads_with_it_off() -> None:
    stored = json.loads(_spec().to_json())
    for p in stored["parameters"]:
        p.pop("omit_when_negated")
    assert not any(p.omit_when_negated for p in FragmentSpec.from_json(json.dumps(stored)).parameters)


def _body(**fields) -> dict:
    """A write-path camelCase fragment body."""
    return {"memberKey": "m.id", "parameters": [], **fields}


def test_valid_fragment_has_no_errors() -> None:
    body = _body(
        filters=[{"column": "a.topic_id", "op": "EQ", "param": "topic"}],
        parameters=[{"name": "topic", "type": "ENTITY"}],
    )
    assert structural_errors(body) == []


@pytest.mark.parametrize(
    "body,needle",
    [
        (_body(filters=[{"column": "a.x", "op": "EQ", "param": "ghost"}]), "undeclared parameter"),
        (_body(presets={"p": {"ghost": "1"}}), "undeclared parameter"),
        (_body(memberKey="m.id; DROP"), "column reference"),
        (_body(measures=[{"name": "s", "agg": "SUM"}]), "needs a column"),
        (_body(joins=[{"table": "t; DROP", "alias": "a", "on": []}]), "SQL identifier"),
    ],
)
def test_structural_errors_catch_each_defect(body: dict, needle: str) -> None:
    assert any(needle in e for e in structural_errors(body)), structural_errors(body)


@pytest.mark.parametrize(
    "has_expression,has_fragment,expected",
    [(True, False, None), (False, True, None), (True, True, "both"), (False, False, "either")],
)
def test_exactly_one_of_expression_or_fragment(has_expression, has_fragment, expected) -> None:
    error = body_shape_error(has_expression, has_fragment)
    assert (error is None) if expected is None else (expected in error)


class TestFromDict:
    def test_round_trips_through_the_storage_dict(self) -> None:
        spec = FragmentSpec(member_key="m.id", joins=[Join("orders", "o", [JoinOn("o.mid", "m.id")])])
        assert FragmentSpec.from_dict(spec.to_dict()) == spec
        assert FragmentSpec.from_json(spec.to_json()) == spec

    @pytest.mark.parametrize(
        "bad",
        [
            {"member_key": "m.id", "joins": [{"alias": "o"}]},  # missing required key
            {"member_key": "m.id", "filters": [{"column": "x", "op": "eq", "colour": "red"}]},  # unknown key
            {"member_key": "m.id", "joins": "orders"},  # wrong container
        ],
    )
    def test_malformed_record_raises_value_error_only(self, bad: dict) -> None:
        # One exception type, so callers (catalog load, import plan) catch ValueError alone.
        with pytest.raises(ValueError, match="malformed fragment"):
            FragmentSpec.from_dict(bad)

    @pytest.mark.parametrize(
        "fields",
        [
            {"parameters": [{"name": "p", "type": "quantity"}]},
            {"filters": [{"column": "m.x", "op": "like", "value": "x"}]},
            {"joins": [{"table": "t", "alias": "t", "relationship": "many_to_many"}]},
            {"dimension_joins": {"x": {"table": "t", "alias": "t", "relationship": "*"}}},
            {"measures": [{"name": "n", "agg": "median"}]},
            {"measures": [{"name": "n", "agg": "count", "filters": [{"column": "m.x", "op": "like"}]}]},
        ],
    )
    def test_unknown_storage_enum_is_refused(self, fields: dict) -> None:
        with pytest.raises(ValueError, match="malformed fragment.*unknown"):
            FragmentSpec.from_dict({"member_key": "m.id", **fields})

    @pytest.mark.parametrize(
        ("fields", "needle"),
        [
            ({"member_key": "m.id; DROP"}, "column reference"),
            ({"filters": [{"column": "m.x", "op": "eq", "param": "x", "value": "1"}]}, "exactly one"),
            ({"filters": [{"column": "m.x", "op": "eq", "param": "ghost"}]}, "undeclared parameter"),
            ({"parameters": [{"name": "p", "type": "number"}] * 2}, "Duplicate parameter"),
            ({"parameters": [{"name": "p", "type": "enum"}]}, "allowedValues"),
            ({"presets": {"x": {"ghost": "1"}}}, "undeclared parameter"),
            ({"measures": [{"name": "n", "agg": "sum"}]}, "needs a column"),
            ({"measures": [{"name": "n", "agg": "count"}] * 2}, "Duplicate measure"),
            (
                {"measures": [{"name": "n", "agg": "count", "filters": [{"column": "m.x", "op": "eq"}]}]},
                "exactly one",
            ),
        ],
    )
    def test_invalid_storage_structure_is_refused(self, fields: dict, needle: str) -> None:
        with pytest.raises(ValueError, match=needle):
            FragmentSpec.from_dict({"member_key": "m.id", **fields})

    def test_legacy_null_defaults_mean_absent_on_readback(self) -> None:
        stored = _spec().to_dict()
        stored["parameters"][0]["default"] = None
        assert FragmentSpec.from_dict(stored) == _spec()

    def test_a_previous_release_identifier_with_a_trailing_newline_reads_back_without_it(self) -> None:
        """An earlier release accepted one trailing newline; the record loads with it dropped."""
        stored = FragmentSpec(
            member_key="m.id\n",
            joins=[Join("orders\n", "o\n", [JoinOn("o.member_id", "m.id\n")], "one_to_many")],
            dimensions={"region": "m.region\n"},
        )
        assert FragmentSpec.from_dict(stored.to_dict()) == FragmentSpec(
            member_key="m.id",
            joins=[Join("orders", "o", [JoinOn("o.member_id", "m.id")], "one_to_many")],
            dimensions={"region": "m.region"},
        )
        with pytest.raises(ValueError, match="column reference"):
            FragmentSpec.from_dict({**stored.to_dict(), "member_key": "m.id\n\n"})

    def test_a_previous_release_time_window_record_still_reads_back(self) -> None:
        """Writes refuse TIME_WINDOW, but a stored one loads so it can be listed, exported and refused by name."""
        spec = FragmentSpec(
            member_key="m.id",
            parameters=[MetricParameter("window", "time_window", default="P30D")],
            measures=[MetricMeasure("n", "count", parameters=[MetricParameter("since", "time_window")])],
        )
        assert FragmentSpec.from_dict(spec.to_dict()) == spec
        authored = {"memberKey": "m.id", "parameters": [{"name": "window", "type": "TIME_WINDOW"}]}
        assert structural_errors(authored) == [
            "Fragment parameter 'window' is a TIME_WINDOW; use timeRange on a declared time dimension."
        ]

    def test_validation_does_not_rename_authored_dictionary_keys(self) -> None:
        spec = FragmentSpec(
            member_key="m.id",
            parameters=[MetricParameter("default", "enum", allowed_values=["x"])],
            presets={"member_key": {"default": "x"}},
            dimensions={"dimension_joins": "m.x"},
        )
        assert FragmentSpec.from_dict(spec.to_dict()) == spec


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        ({"memberKey": "m.id\n", "parameters": []}, "column reference"),
        (
            {"memberKey": "m.id", "joins": [{"table": "t\n", "alias": "a", "on": []}], "parameters": []},
            "SQL identifier",
        ),
        ({"memberKey": "m.id", "measures": [{"name": "s\n", "agg": "COUNT"}], "parameters": []}, "SQL identifier"),
    ],
)
def test_an_identifier_with_a_trailing_newline_is_refused(body: dict, needle: str) -> None:
    assert any(needle in e for e in structural_errors(body)), structural_errors(body)
