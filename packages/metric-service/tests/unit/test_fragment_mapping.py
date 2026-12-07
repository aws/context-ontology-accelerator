# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the fragment request<->storage mapping."""

from __future__ import annotations

import pytest
from coa_control_plane_server.models.fragment_spec import FragmentSpec as FragmentSpecRequest
from coa_metrics.api.fragment_mapping import fragment_from_request, fragment_to_dict

pytestmark = pytest.mark.unit


def _request_fragment() -> FragmentSpecRequest:
    return FragmentSpecRequest.model_validate(
        {
            "memberKey": "m.id",
            "joins": [
                {
                    "table": "affinities",
                    "alias": "a",
                    "on": [{"left": "a.member_id", "right": "m.id"}],
                    "relationship": "MANY_TO_ONE",
                }
            ],
            "filters": [
                {"column": "a.topic_id", "op": "EQ", "param": "topic"},
                {"column": "m.gender", "op": "EQ", "value": "F"},
            ],
            "parameters": [
                {"name": "topic", "type": "ENTITY", "entityClass": "topic"},
                {
                    "name": "threshold",
                    "type": "NUMBER",
                    "defaultValue": "0.5",
                    "minimum": 0,
                    "maximum": 1,
                    "omitWhenNegated": True,
                },
            ],
            "presets": {"interested in": {"threshold": "0.5"}},
            "dimensions": {"region": "m.region", "age": "m.age"},
            "dimensionJoins": {
                "region": {
                    "table": "regions",
                    "alias": "r",
                    "on": [{"left": "r.id", "right": "m.region_id"}],
                    "relationship": "ONE_TO_ONE",
                }
            },
            "subject": ["members", "listeners"],
            "numeric": ["age"],
            "measures": [
                {
                    "name": "orders",
                    "agg": "COUNT",
                    "column": "o.id",
                    "joins": [{"table": "orders", "alias": "o", "on": [{"left": "o.member_id", "right": "m.id"}]}],
                    "parameters": [{"name": "minimum_total", "type": "NUMBER", "defaultValue": "2"}],
                    "filters": [{"column": "o.total", "op": "GTE", "param": "minimum_total"}],
                }
            ],
        }
    )


def test_none_maps_to_none() -> None:
    assert fragment_from_request(None) is None
    assert fragment_to_dict(None) is None


def test_from_request_lowercases_enums() -> None:
    frag = fragment_from_request(_request_fragment())
    assert frag is not None
    assert frag.member_key == "m.id"
    assert frag.joins[0].relationship == "many_to_one"
    assert frag.filters[0].op == "eq"
    assert frag.parameters[0].type == "entity"
    assert frag.parameters[0].entity_class == "topic"  # ENTITY param's A-Box class survives mapping
    assert frag.parameters[1].type == "number"
    assert frag.measures[0].agg == "count"
    assert frag.measures[0].joins[0].relationship == "one_to_many"  # default when omitted


def test_literal_and_param_filters_preserved() -> None:
    frag = fragment_from_request(_request_fragment())
    assert frag is not None
    param_filter, literal_filter = frag.filters
    assert param_filter.param == "topic" and param_filter.value is None
    assert literal_filter.value == "F" and literal_filter.param is None


def test_to_dict_restores_upper_enums_and_camel_case() -> None:
    frag = fragment_from_request(_request_fragment())
    d = fragment_to_dict(frag)
    assert d is not None
    assert d["memberKey"] == "m.id"
    assert d["joins"][0]["relationship"] == "MANY_TO_ONE"
    assert d["filters"][0]["op"] == "EQ"
    assert d["parameters"][0]["entityClass"] == "topic"
    assert d["parameters"][1]["type"] == "NUMBER"
    assert d["parameters"][1]["defaultValue"] == "0.5"
    assert d["parameters"][1]["omitWhenNegated"] is True
    assert "omitWhenNegated" not in d["parameters"][0]  # unset stays absent on the wire
    assert d["measures"][0]["agg"] == "COUNT"
    assert d["dimensions"] == {"region": "m.region", "age": "m.age"}
    assert d["dimensionJoins"]["region"] == {
        "table": "regions",
        "alias": "r",
        "on": [{"left": "r.id", "right": "m.region_id"}],
        "relationship": "ONE_TO_ONE",
    }
    assert "dimension_joins" not in d
    assert d["subject"] == ["members", "listeners"] and d["numeric"] == ["age"]
    assert d["measures"][0]["column"] == "o.id"
    assert d["measures"][0]["parameters"] == [{"name": "minimum_total", "type": "NUMBER", "defaultValue": "2"}]
    assert d["measures"][0]["filters"] == [{"column": "o.total", "op": "GTE", "param": "minimum_total"}]
    assert d["presets"] == {"interested in": {"threshold": "0.5"}}


def test_round_trip_request_to_dict_is_stable() -> None:
    # request -> storage -> dict -> storage -> dict is a fixed point.
    once = fragment_to_dict(fragment_from_request(_request_fragment()))
    twice = fragment_to_dict(fragment_from_request(FragmentSpecRequest.model_validate(once)))
    assert once == twice
