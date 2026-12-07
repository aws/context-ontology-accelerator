# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The MetricsAgent's tools against COA's current metric-service model.

Pins the tools' enum values and field lists to the Smithy-generated models, so
a model change that adds a dialect, grain or metric field fails here, and the
server-side ``filter``/``deleteAll`` bulk-delete paths.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_control_plane_server.models.create_metric_request_content import CreateMetricRequestContent
from coa_control_plane_server.models.import_job_status import ImportJobStatus
from coa_control_plane_server.models.metric_definition import MetricDefinition
from coa_control_plane_server.models.sql_dialect import SqlDialect
from coa_control_plane_server.models.time_grain import TimeGrain
from coa_control_plane_server.models.update_metric_request_content import UpdateMetricRequestContent
from coa_workflow_agents.clients.coa_api_client import CoaApiError
from coa_workflow_agents.tools import metrics as metrics_module

from tests.unit.conftest import MAY_HAVE_DELETED_FAILURES, FakeMetricsClient
from tests.unit.test_tools_metrics import _metric, _tool

pytestmark = pytest.mark.unit

# MetricDefinition members only the server sets.
_SERVER_SET = {"metricId", "namespaceId", "definedBy", "effectiveFrom"}
# The write models also take a fragment metric's body, which these tools do not write: GetMetric reads
# only raw SQL metrics, so an update could not read a fragment metric back.
_NOT_SENT = {"fragment"}


def _aliases(model: Any) -> set[str]:
    return {f.alias or n for n, f in model.model_fields.items()}


# ── enums and fields follow the generated models ───────────────────────


def test_dialects_time_grains_and_import_states_match_the_generated_enums():
    assert {d.value for d in SqlDialect} == metrics_module._DIALECTS
    assert {g.value for g in TimeGrain} == metrics_module._TIME_GRAINS
    assert {ImportJobStatus.COMPLETED.value, ImportJobStatus.FAILED.value} == metrics_module._IMPORT_TERMINAL
    assert {s.value for s in ImportJobStatus} > metrics_module._IMPORT_TERMINAL


def test_update_metric_preserves_every_settable_metric_field():
    """update_metric rebuilds the full-replace body from _UPDATE_FIELDS: a missing field would be cleared."""
    assert set(metrics_module._UPDATE_FIELDS) == _aliases(UpdateMetricRequestContent) - _NOT_SENT
    assert _aliases(MetricDefinition) - _SERVER_SET == {"name", *metrics_module._UPDATE_FIELDS}
    required = {"description", "expression", "dataSourceId", "sourceTable"}
    assert set(metrics_module._CLEARABLE.values()) == set(metrics_module._UPDATE_FIELDS) - required


def test_create_metric_sends_only_fields_the_model_accepts():
    client = FakeMetricsClient()
    _tool(client, "create_metric")(
        name="m",
        description="d",
        expressions=[{"dialect": "trino", "expression": "SELECT 1 FROM t"}],
        data_source_id="ds1",
        source_table="t",
        label="M",
        default_time_grain="month",
        unit="USD",
        return_type="decimal",
        ai_context={"synonyms": ["x"]},
        ontology_concepts=["C"],
    )
    body = next(c[1][0] for c in client.calls if c[0] == "create_metric")
    assert set(body) <= _aliases(CreateMetricRequestContent)
    assert set(body) == _aliases(CreateMetricRequestContent) - {"clientToken"} - _NOT_SENT
    assert body["defaultTimeGrain"] == TimeGrain.MONTH.value
    CreateMetricRequestContent.model_validate(body)


def test_update_metric_round_trips_every_field_through_the_model():
    full = _metric(
        "m",
        label="M",
        defaultTimeGrain="DAY",
        unit="USD",
        returnType="decimal",
        aiContext={"synonyms": ["x"]},
        ontologyConcepts=["C"],
    )
    client = FakeMetricsClient([full])
    _tool(client, "update_metric")(name="m", description="new")
    body = next(c[1][1] for c in client.calls if c[0] == "update_metric")
    UpdateMetricRequestContent.model_validate(body)
    assert body == {**{k: full[k] for k in metrics_module._UPDATE_FIELDS}, "description": "new"}


@pytest.mark.parametrize("tool_name", ["create_metric", "validate_metric"])
def test_an_unknown_time_grain_is_refused_before_any_call(tool_name):
    client = FakeMetricsClient()
    with pytest.raises(ValueError, match="default_time_grain"):
        _tool(client, tool_name)(
            name="m",
            description="d",
            expressions=[{"dialect": "TRINO", "expression": "SELECT 1 FROM t"}],
            data_source_id="ds1",
            source_table="t",
            default_time_grain="HOUR",
        )
    assert client.calls == []


def test_update_metric_refuses_an_unknown_time_grain_before_reading():
    client = FakeMetricsClient([_metric("m")])
    with pytest.raises(ValueError):
        _tool(client, "update_metric")(name="m", default_time_grain="fortnight")
    assert client.calls == []


# ── delete_metrics: COA's server-side modes ────────────────────────────


def test_delete_all_uses_coa_delete_all_after_the_confirmed_preview():
    client = FakeMetricsClient([_metric(f"m{i}") for i in range(30)], page_size=100)
    tool = _tool(client, "delete_metrics")
    preview = tool(all_metrics_in_namespace=True)
    assert preview["count"] == 30
    assert not any(c[0].startswith("bulk_delete") for c in client.calls)

    result = tool(all_metrics_in_namespace=True, apply=True, confirmation_code=preview["confirmationCode"])

    assert result == {"dryRun": False, "mode": "deleteAll", "deleted": 30}
    assert [c[1] for c in client.calls if c[0] == "bulk_delete_server"] == [{"deleteAll": True}]
    assert client.store == {}


def test_delete_all_refuses_when_the_namespace_changed_since_the_preview():
    client = FakeMetricsClient([_metric("a")])
    tool = _tool(client, "delete_metrics")
    code = tool(all_metrics_in_namespace=True)["confirmationCode"]
    client.store["b"] = _metric("b")

    assert tool(all_metrics_in_namespace=True, apply=True, confirmation_code=code)["error"] == "confirmation"
    assert set(client.store) == {"a", "b"}


def test_delete_all_of_an_empty_namespace_calls_nothing():
    client = FakeMetricsClient()
    tool = _tool(client, "delete_metrics")
    code = tool(all_metrics_in_namespace=True)["confirmationCode"]
    assert tool(all_metrics_in_namespace=True, apply=True, confirmation_code=code) == {
        "dryRun": False,
        "mode": "names",
        "deleted": 0,
    }
    assert not any(c[0].startswith("bulk_delete") for c in client.calls)


def test_filter_sends_only_the_given_criteria():
    client = FakeMetricsClient([_metric("a"), _metric("b", sourceTable="other")])
    tool = _tool(client, "delete_metrics")
    code = tool(source_table="t", name_prefix="a")["confirmationCode"]
    tool(source_table="t", name_prefix="a", apply=True, confirmation_code=code)
    assert [c[1] for c in client.calls if c[0] == "bulk_delete_server"] == [
        {"filter": {"sourceTable": "t", "namePrefix": "a"}}
    ]
    assert set(client.store) == {"b"}


def test_a_filter_selection_larger_than_a_chunk_is_deleted_by_name(monkeypatch):
    """COA's filter mode deletes one metric at a time inside one 29 s request."""
    monkeypatch.setattr(metrics_module, "_BULK_DELETE_CHUNK", 2)
    client = FakeMetricsClient([_metric(f"r{i}") for i in range(3)], page_size=10)
    tool = _tool(client, "delete_metrics")
    code = tool(name_prefix="r")["confirmationCode"]

    result = tool(name_prefix="r", apply=True, confirmation_code=code)

    assert result == {"dryRun": False, "mode": "names", "deleted": 3}
    assert not any(c[0] == "bulk_delete_server" for c in client.calls)
    assert [c[1] for c in client.calls if c[0] == "bulk_delete"] == [["r0", "r1"], ["r2"]]


def test_a_coa_without_the_server_side_mode_falls_back_to_names():
    client = FakeMetricsClient([_metric("a"), _metric("b")])
    tool = _tool(client, "delete_metrics")
    code = tool(all_metrics_in_namespace=True)["confirmationCode"]

    def refuse(namespace_id, **_kwargs):
        raise CoaApiError("POST", "/x", 400, '{"message": "One of names is required"}')

    client.bulk_delete_metrics = refuse  # type: ignore[method-assign]
    result = tool(all_metrics_in_namespace=True, apply=True, confirmation_code=code)

    assert result == {"dryRun": False, "mode": "names", "deleted": 2}


def test_a_server_side_mode_refusal_other_than_400_raises():
    client = FakeMetricsClient([_metric("a")])
    tool = _tool(client, "delete_metrics")
    code = tool(name_prefix="a")["confirmationCode"]

    def fail(namespace_id, **_kwargs):
        raise CoaApiError("POST", "/x", 403, "no")

    client.bulk_delete_metrics = fail  # type: ignore[method-assign]
    with pytest.raises(CoaApiError):
        tool(name_prefix="a", apply=True, confirmation_code=code)
    assert not any(c[0] == "bulk_delete" for c in client.calls)


@pytest.mark.parametrize("failure", MAY_HAVE_DELETED_FAILURES)
@pytest.mark.parametrize("kwargs", [{"name_prefix": "a"}, {"all_metrics_in_namespace": True}])
def test_a_server_side_mode_that_may_have_deleted_is_reported_as_partial_not_retried_by_name(kwargs, failure):
    client = FakeMetricsClient([_metric("a"), _metric("ab")])
    tool = _tool(client, "delete_metrics")
    code = tool(**kwargs)["confirmationCode"]

    def fail(namespace_id, **_kwargs):
        raise failure

    client.bulk_delete_metrics = fail  # type: ignore[method-assign]
    result = tool(**kwargs, apply=True, confirmation_code=code)

    assert result["error"] == "partial"
    assert result["unconfirmed"] == ["a", "ab"]
    assert result["mode"] == ("deleteAll" if "all_metrics_in_namespace" in kwargs else "filter")
    assert "deleted" not in result
    assert not any(c[0] == "bulk_delete" for c in client.calls)


def test_a_409_partway_through_delete_all_is_reported_as_partial_but_a_filter_409_raises():
    client = FakeMetricsClient([_metric("a"), _metric("ab")])
    tool = _tool(client, "delete_metrics")

    def refuse(namespace_id, **_kwargs):
        raise CoaApiError("POST", "/x", 409, '{"code": "in_use"}')

    client.bulk_delete_metrics = refuse  # type: ignore[method-assign]
    code = tool(all_metrics_in_namespace=True)["confirmationCode"]
    result = tool(all_metrics_in_namespace=True, apply=True, confirmation_code=code)
    assert result["error"] == "partial" and result["unconfirmed"] == ["a", "ab"]

    code = tool(name_prefix="a")["confirmationCode"]
    with pytest.raises(CoaApiError):
        tool(name_prefix="a", apply=True, confirmation_code=code)


def test_a_metric_created_between_the_recheck_and_the_delete_is_reported():
    client = FakeMetricsClient([_metric("a")])
    tool = _tool(client, "delete_metrics")
    code = tool(name_prefix="a")["confirmationCode"]
    real = client.bulk_delete_metrics

    def racing(namespace_id, **kwargs):
        client.store["a2"] = _metric("a2")
        return real(namespace_id, **kwargs)

    client.bulk_delete_metrics = racing  # type: ignore[method-assign]
    result = tool(name_prefix="a", apply=True, confirmation_code=code)

    assert result == {"dryRun": False, "mode": "filter", "deleted": 2, "deletedBeyondPreview": 1}


def test_a_server_side_delete_that_deletes_fewer_says_so():
    client = FakeMetricsClient([_metric("a"), _metric("ab")])
    tool = _tool(client, "delete_metrics")
    code = tool(name_prefix="a")["confirmationCode"]
    client.bulk_delete_metrics = lambda namespace_id, **_k: {"deleted": 1}  # type: ignore[method-assign]

    result = tool(name_prefix="a", apply=True, confirmation_code=code)

    assert result["deleted"] == 1
    assert "1 of the 2" in result["note"]
