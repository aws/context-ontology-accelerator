# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fragment metrics survive OSI export → YAML → import, and the async import plan payload."""

from __future__ import annotations

import json

import pytest
from coa_common.fragment_contract import Filter, FragmentSpec, Join, JoinOn, MetricParameter
from coa_metrics.api.export_osi import _build_osi_document
from coa_metrics.api.import_job_store import MetricDisposition
from coa_metrics.api.import_osi import _osi_metric_to_definition
from coa_metrics.api.import_plan_payload import (
    OffsetPlanPayload,
    PlannedMetric,
    canonical_plan_payload_bytes,
    parse_plan_payload,
)
from coa_metrics.neptune_client import MetricDefinition, MetricDialect
from coa_metrics.osi_parser import parse_osi_yaml, serialize_osi_yaml

pytestmark = pytest.mark.unit


def _fragment_metric(**overrides) -> MetricDefinition:
    fields = {
        "name": "paid_with",
        "description": "Customers who paid with a payment type",
        "expression_dialects": [],
        "data_source_id": "ds-1",
        "source_table": "customers",
        "fragment": FragmentSpec(
            member_key="c.customer_unique_id",
            joins=[Join("orders", "o", [JoinOn("o.customer_id", "c.customer_id")], "one_to_many")],
            filters=[Filter("o.payment_type", "eq", param="payment_type")],
            parameters=[MetricParameter("payment_type", "entity", entity_class="payment_type")],
            dimensions={"state": "c.customer_state"},
            subject=["customers"],
        ),
    }
    return MetricDefinition(**{**fields, **overrides})


def _planned(definition: MetricDefinition) -> PlannedMetric:
    return PlannedMetric(source_index=0, name="paid_with", disposition=MetricDisposition.CREATE, definition=definition)


def _plan_json(definition: MetricDefinition) -> dict:
    return json.loads(canonical_plan_payload_bytes(OffsetPlanPayload(offset=0, entries=(_planned(definition),))))


def test_fragment_round_trips_through_osi_yaml() -> None:
    original = _fragment_metric()
    yaml_text = serialize_osi_yaml(_build_osi_document([original]))
    parsed = parse_osi_yaml(yaml_text)
    assert not parsed.errors, parsed.errors
    (osi_metric,) = parsed.document.metrics
    imported = _osi_metric_to_definition(osi_metric, parsed.document, "tester")
    assert imported.fragment == original.fragment
    assert imported.expression_dialects == []


def test_invalid_fragment_in_osi_is_rejected_on_import() -> None:
    bad = _fragment_metric()
    bad.fragment.joins[0].table = "orders; DROP TABLE x"  # the API would reject this
    parsed = parse_osi_yaml(serialize_osi_yaml(_build_osi_document([bad])))
    (osi_metric,) = parsed.document.metrics
    with pytest.raises(ValueError, match="not a valid SQL identifier"):
        _osi_metric_to_definition(osi_metric, parsed.document, "tester")


def test_fragment_survives_the_import_plan_payload() -> None:
    plan = OffsetPlanPayload(offset=0, entries=(_planned(_fragment_metric()),))
    back = parse_plan_payload(canonical_plan_payload_bytes(plan))
    assert back.entries[0].definition.fragment == _fragment_metric().fragment


def test_payload_written_before_fragments_still_parses() -> None:
    raw = _plan_json(_fragment_metric(fragment=None, expression_dialects=[MetricDialect("trino", "SELECT 1")]))
    for entry in raw["entries"]:
        entry["definition"].pop("fragment", None)  # an old payload has no "fragment" key at all
    back = parse_plan_payload(json.dumps(raw).encode())
    assert back.entries[0].definition.fragment is None


def test_malformed_fragment_in_plan_payload_is_a_clean_rejection() -> None:
    # Was KeyError/TypeError out of FragmentSpec.from_json — past the callers' `except
    # ValueError`, so a 500 instead of a rejected payload.
    raw = _plan_json(_fragment_metric())
    raw["entries"][0]["definition"]["fragment"]["joins"] = [{"alias": "o"}]  # no table
    with pytest.raises(ValueError):
        parse_plan_payload(json.dumps(raw).encode())


def test_a_plan_fragment_a_write_would_refuse_is_refused_though_storage_reads_it() -> None:
    """The plan's fragment is about to be written, so it gets the write-time check, not only the read-back one."""
    raw = _plan_json(_fragment_metric())
    window = FragmentSpec(member_key="c.id", parameters=[MetricParameter("window", "time_window")]).to_dict()
    raw["entries"][0]["definition"]["fragment"]["parameters"] += window["parameters"]
    FragmentSpec.from_dict(raw["entries"][0]["definition"]["fragment"])  # a stored record like this still loads
    with pytest.raises(ValueError, match="entry 0 definition fragment is refused: .*'window' is a TIME_WINDOW"):
        parse_plan_payload(json.dumps(raw).encode())


def test_plan_payload_with_both_expression_and_fragment_is_rejected() -> None:
    both = _fragment_metric(expression_dialects=[MetricDialect("trino", "SELECT 1")])
    with pytest.raises(ValueError, match="both"):  # rejected as soon as the plan entry is built
        _planned(both)


def _plan(*definitions: MetricDefinition) -> OffsetPlanPayload:
    return OffsetPlanPayload(
        offset=0,
        entries=tuple(
            PlannedMetric(source_index=i, name=d.name, disposition=MetricDisposition.CREATE, definition=d)
            for i, d in enumerate(definitions)
        ),
    )


def _sql_metric(label: str | None = None) -> MetricDefinition:
    return _fragment_metric(
        name="revenue", fragment=None, expression_dialects=[MetricDialect("trino", "SELECT 1")], label=label
    )


class TestPlanSchemaVersions:
    """v2 = no extension, v3 = label, v4 = fragment; cumulative, so v4 also carries labels.

    A fragment metric is written only at v4, so a worker without fragments refuses its plan by version
    instead of reading a definition it cannot apply."""

    def test_a_plan_with_a_fragment_metric_is_v4_and_round_trips(self) -> None:
        plan = _plan(_fragment_metric(), _sql_metric())
        data = canonical_plan_payload_bytes(plan)
        raw = json.loads(data)
        assert raw["schemaVersion"] == 4
        fragment_def, sql_def = (entry["definition"] for entry in raw["entries"])
        assert fragment_def["fragment"] == _fragment_metric().fragment.to_dict()
        assert "fragment" not in sql_def
        assert fragment_def["label"] is None and sql_def["label"] is None
        assert parse_plan_payload(data) == plan
        assert canonical_plan_payload_bytes(parse_plan_payload(data)) == data

    def test_a_plan_with_a_label_and_a_fragment_is_v4_and_keeps_both(self) -> None:
        plan = _plan(_fragment_metric(label="支払方法"), _sql_metric(label="売上合計"))
        data = canonical_plan_payload_bytes(plan)
        assert json.loads(data)["schemaVersion"] == 4
        back = parse_plan_payload(data)
        assert back == plan
        assert [e.definition.label for e in back.entries] == ["支払方法", "売上合計"]

    @pytest.mark.parametrize(("label", "version"), [(None, 2), ("売上合計", 3)])
    def test_a_plan_without_fragments_stays_at_v2_or_v3_with_no_fragment_key(self, label, version) -> None:
        raw = json.loads(canonical_plan_payload_bytes(_plan(_sql_metric(label=label))))
        assert raw["schemaVersion"] == version
        assert "fragment" not in raw["entries"][0]["definition"]

    @pytest.mark.parametrize("version", [2, 3])
    def test_a_fragment_below_v4_is_refused(self, version) -> None:
        raw = json.loads(canonical_plan_payload_bytes(_plan(_fragment_metric())))
        raw["schemaVersion"] = version
        if version == 2:
            raw["entries"][0]["definition"].pop("label")
        with pytest.raises(ValueError, match="fragment needs schema version 4"):
            parse_plan_payload(json.dumps(raw).encode())

    def test_a_v4_definition_without_its_label_key_is_refused(self) -> None:
        raw = json.loads(canonical_plan_payload_bytes(_plan(_fragment_metric())))
        raw["entries"][0]["definition"].pop("label")
        with pytest.raises(ValueError):
            parse_plan_payload(json.dumps(raw).encode())

    def test_an_earlier_plan_with_fragment_null_still_parses(self) -> None:
        plan = _plan(_sql_metric())
        raw = json.loads(canonical_plan_payload_bytes(plan))
        assert raw["schemaVersion"] == 2
        raw["entries"][0]["definition"]["fragment"] = None
        assert parse_plan_payload(json.dumps(raw).encode()) == plan
