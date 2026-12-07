# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The MetricsAgent's tools (COA 0.3.7 metric-service.smithy) and their client calls.

Traps pinned here are from COA's metric handlers: UpdateMetric replaces the
whole definition, BulkDeleteMetrics' filter/deleteAll modes have no preview,
ImportOsi is async (202 + GetImportJob) and overwrites by name, and
ExportOsi(format=s3) / GetOsiUploadUrl return presigned URLs.
"""

from __future__ import annotations

import os
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from coa_control_plane_server.models.update_metric_request_content import UpdateMetricRequestContent
from coa_control_plane_server.models.validate_metric_request_content import ValidateMetricRequestContent
from coa_workflow_agents.clients.coa_api_client import CoaApiClient, CoaApiError
from coa_workflow_agents.tools import _shared as shared_module
from coa_workflow_agents.tools import metrics as metrics_module
from coa_workflow_agents.tools.metrics import build_metrics_tools
from coa_workflow_agents.tools.polling import PollTimeoutError

from tests.unit.conftest import MAY_HAVE_DELETED_FAILURES, FakeMetricsClient, metric_not_found

pytestmark = pytest.mark.unit

_BODY = {
    "description": "d",
    "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT 1 FROM t"}]},
    "dataSourceId": "ds1",
    "sourceTable": "t",
}
_EXPR = [{"dialect": "trino", "expression": "SELECT SUM(amount) FROM orders"}]


def _metric(name: str, **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "description": f"{name} desc",
        "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT 1 FROM t"}]},
        "dataSourceId": "ds1",
        "sourceTable": "t",
        "definedBy": "someone",
        "effectiveFrom": "2026-10-01",
        **extra,
    }


def _tool(client: FakeMetricsClient, name: str):
    return next(t for t in build_metrics_tools(client, "ns1") if t.tool_name == name)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("coa_workflow_agents.tools.polling.time.sleep", lambda _s: None)


# ── list / get ──────────────────────────────────────────────────────────


def test_list_metrics_follows_every_page_and_passes_the_filters():
    client = FakeMetricsClient([_metric("a"), _metric("b"), _metric("c"), _metric("d", dataSourceId="ds2")])

    everything = _tool(client, "list_metrics")()
    only_ds1 = _tool(client, "list_metrics")(data_source_id="ds1")

    assert [m["name"] for m in everything["metrics"]] == ["a", "b", "c", "d"]
    assert everything["count"] == 4
    assert [m["name"] for m in only_ds1["metrics"]] == ["a", "b", "c"]


def test_list_metrics_returns_at_most_the_cap_and_says_when_more_may_exist(monkeypatch):
    monkeypatch.setattr(metrics_module, "_LIST_MAX_ITEMS", 3)
    client = FakeMetricsClient([_metric(n) for n in "abcde"])
    out = _tool(client, "list_metrics")()
    assert [m["name"] for m in out["metrics"]] == ["a", "b", "c"]
    assert out["count"] == 3 and out["truncated"] is True


def test_list_metrics_at_exactly_the_cap_is_not_truncated(monkeypatch):
    monkeypatch.setattr(metrics_module, "_LIST_MAX_ITEMS", 3)
    out = _tool(FakeMetricsClient([_metric(n) for n in "abc"]), "list_metrics")()
    assert out["count"] == 3 and "truncated" not in out


def test_delete_metrics_previews_every_metric_even_past_the_list_cap(monkeypatch):
    monkeypatch.setattr(metrics_module, "_LIST_MAX_ITEMS", 2)
    client = FakeMetricsClient([_metric(n) for n in "abcd"])
    out = _tool(client, "delete_metrics")(data_source_id="ds1")
    assert out["names"] == ["a", "b", "c", "d"] and out["count"] == 4


def test_get_metric_refuses_a_blank_name_without_calling_coa():
    client = FakeMetricsClient()
    with pytest.raises(ValueError, match="1-128"):
        _tool(client, "get_metric")(name="  ")
    assert client.calls == []


# ── segments ────────────────────────────────────────────────────────────


def _segment(segment_id: str, **extra: Any) -> dict[str, Any]:
    return {"segmentId": segment_id, "name": segment_id, "revision": 1, "parameters": [], "presets": [], **extra}


def _with_segments(*ids: str) -> FakeMetricsClient:
    client = FakeMetricsClient()
    client.segments = {i: _segment(i) for i in ids}
    return client


def test_list_segments_follows_every_page_and_returns_the_cap_with_a_truncated_flag(monkeypatch):
    client = _with_segments("a", "b", "c")
    out = _tool(client, "list_segments")()
    assert [s["segmentId"] for s in out["segments"]] == ["a", "b", "c"] and out["count"] == 3
    assert "truncated" not in out

    monkeypatch.setattr(metrics_module, "_LIST_MAX_ITEMS", 2)
    capped = _tool(client, "list_segments")()
    assert capped["count"] == 2 and capped["truncated"] is True


def test_get_segment_returns_the_definition_and_refuses_a_blank_id_without_calling_coa():
    client = _with_segments("seg1")
    assert _tool(client, "get_segment")(segment_id="seg1")["segment"]["segmentId"] == "seg1"
    client.calls.clear()
    with pytest.raises(ValueError, match="1-128"):
        _tool(client, "get_segment")(segment_id=" ")
    assert client.calls == []


def test_delete_segment_reads_it_first_and_returns_the_deleted_definition():
    client = _with_segments("seg1")
    result = _tool(client, "delete_segment")(segment_id="seg1")
    assert result == {"deleted": True, "segment": _segment("seg1")}
    assert [c[0] for c in client.calls] == ["get_segment", "delete_segment"]


def test_delete_segment_of_a_missing_id_reports_not_found_and_calls_no_delete():
    client = _with_segments()
    assert _tool(client, "delete_segment")(segment_id="ghost") == {
        "deleted": False,
        "notFound": True,
        "segmentId": "ghost",
    }
    assert all(c[0] != "delete_segment" for c in client.calls)


def test_delete_segment_still_referenced_is_a_refusal_that_says_what_references_it():
    client = _with_segments("seg1")
    client.segment_delete_error = CoaApiError(
        "DELETE", "/x", 409, '{"message": "referenced by metric churn", "code": "in_use"}'
    )
    result = _tool(client, "delete_segment")(segment_id="seg1")
    assert result["error"] == "refused" and "referenced by metric churn" in result["errors"][0]
    assert "seg1" in client.segments


def test_delete_segment_raises_a_409_that_is_not_in_use_and_other_errors():
    client = _with_segments("seg1")
    for err in (CoaApiError("DELETE", "/x", 409, '{"message": "busy"}'), CoaApiError("DELETE", "/x", 503, "down")):
        client.segment_delete_error = err
        with pytest.raises(CoaApiError):
            _tool(client, "delete_segment")(segment_id="seg1")


@pytest.mark.parametrize(
    "err",
    [
        CoaApiError("GET", "/x", 403, '{"message":"Missing Authentication Token"}'),
        CoaApiError("GET", "/x", 403, '{"message":"Invalid key=value pair (missing equal-sign) in Authorization"}'),
        CoaApiError("GET", "/x", 501, '{"message": "Not implemented"}'),
    ],
)
def test_every_segment_tool_says_unavailable_when_the_deployment_has_no_segment_routes(err):
    client = _with_segments("seg1")
    client.segment_route_error = err
    for name, args in (
        ("list_segments", {}),
        ("get_segment", {"segment_id": "seg1"}),
        ("delete_segment", {"segment_id": "seg1"}),
    ):
        out = _tool(client, name)(**args)
        assert out["error"] == "unavailable" and "upgrade COA" in out["errors"][0]
    assert "seg1" in client.segments


def test_a_real_permission_403_on_a_segment_read_is_raised_not_called_unavailable():
    client = _with_segments("seg1")
    client.segment_route_error = CoaApiError("GET", "/x", 403, '{"message":"User is not authorized"}')
    with pytest.raises(CoaApiError):
        _tool(client, "list_segments")()


# ── create / validate ───────────────────────────────────────────────────


def test_create_metric_sends_camelcase_body_with_upper_dialect_and_a_fresh_token():
    client = FakeMetricsClient()
    tool = _tool(client, "create_metric")
    args = {
        "name": "revenue",
        "description": "Total revenue",
        "expressions": _EXPR,
        "data_source_id": "ds1",
        "source_table": "orders",
        "default_time_grain": "month",
        "unit": "USD",
    }
    tool(**args)
    tool(**args)

    (_, (body, token1)), (_, (_, token2)) = client.calls
    assert body == {
        "name": "revenue",
        "description": "Total revenue",
        "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT SUM(amount) FROM orders"}]},
        "dataSourceId": "ds1",
        "sourceTable": "orders",
        "defaultTimeGrain": "MONTH",
        "unit": "USD",
    }
    assert token1 != token2


@pytest.mark.parametrize(
    "expressions",
    [
        [],
        [{"dialect": "TRINO"}],
        [{"dialect": " ", "expression": "SELECT 1"}],
        [{"dialect": "TRINO", "expression": ""}],
    ],
)
def test_create_metric_refuses_a_malformed_expression_list(expressions):
    client = FakeMetricsClient()
    with pytest.raises(ValueError):
        _tool(client, "create_metric")(
            name="m", description="d", expressions=expressions, data_source_id="ds1", source_table="t"
        )
    assert client.calls == []


def test_validate_metric_reports_valid_false_only_on_an_error_finding():
    client = FakeMetricsClient()
    tool = _tool(client, "validate_metric")
    args = {"name": "m", "description": "d", "expressions": _EXPR, "data_source_id": "ds1", "source_table": "t"}

    client.validate_warnings = [{"field": "table_reference", "message": "?", "severity": "INFO"}]
    assert tool(**args)["valid"] is True
    client.validate_warnings = [{"field": "sql_shape", "message": "bad", "severity": "ERROR"}]
    assert tool(**args)["valid"] is False


# ── update ──────────────────────────────────────────────────────────────


def test_update_metric_keeps_every_field_it_was_not_given():
    """COA's UpdateMetric clears omitted optional fields; the tool must not."""
    client = FakeMetricsClient([_metric("m", unit="USD", aiContext={"synonyms": ["sales"]}, defaultTimeGrain="DAY")])

    result = _tool(client, "update_metric")(name="m", description="new desc")

    (_, (name, body)) = next(c for c in client.calls if c[0] == "update_metric")
    assert name == "m"
    assert body == {
        "description": "new desc",
        "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT 1 FROM t"}]},
        "dataSourceId": "ds1",
        "sourceTable": "t",
        "defaultTimeGrain": "DAY",
        "unit": "USD",
        "aiContext": {"synonyms": ["sales"]},
    }
    # Server-set and identity fields are never sent back.
    assert not {"name", "definedBy", "effectiveFrom"} & set(body)
    assert result["changedFields"] == ["description"]
    assert result["previous"]["description"] == "m desc"


def test_update_metric_clear_fields_removes_only_the_named_optional_field():
    client = FakeMetricsClient([_metric("m", unit="USD", returnType="decimal")])

    result = _tool(client, "update_metric")(name="m", clear_fields=["unit"])

    body = next(c for c in client.calls if c[0] == "update_metric")[1][1]
    assert "unit" not in body
    assert body["returnType"] == "decimal"
    assert result["changedFields"] == ["unit"]


@pytest.mark.parametrize("field", sorted(metrics_module._CLEARABLE))
def test_update_metric_clear_fields_removes_every_clearable_field_from_what_coa_stores(field):
    """Each clearable field is gone after the update, including ontologyConcepts, which COA keeps unless sent as []."""
    full = {
        "label": "M",
        "defaultTimeGrain": "DAY",
        "unit": "USD",
        "returnType": "decimal",
        "aiContext": {"synonyms": ["x"]},
        "ontologyConcepts": ["C"],
    }
    client = FakeMetricsClient([_metric("m", **full)])
    wire = metrics_module._CLEARABLE[field]

    result = _tool(client, "update_metric")(name="m", clear_fields=[field])

    assert not client.store["m"].get(wire)
    assert result["changedFields"] == [wire]
    assert {k: client.store["m"][k] for k in full if k != wire} == {k: v for k, v in full.items() if k != wire}


@pytest.mark.parametrize(
    "kwargs",
    [
        {},  # nothing to change
        {"clear_fields": ["description"]},  # a required field
        {"unit": "EUR", "clear_fields": ["unit"]},  # set and cleared
        {"expressions": []},  # no SQL
        {"expressions": [{"dialect": "oracle", "expression": "SELECT 1 FROM t"}]},  # unknown dialect
        {"ai_context": {"synonym": ["x"]}},  # a misspelled key COA would drop silently
    ],
)
def test_update_metric_refuses_before_reading_or_writing(kwargs):
    client = FakeMetricsClient([_metric("m", unit="USD")])
    with pytest.raises(ValueError):
        _tool(client, "update_metric")(name="m", **kwargs)
    assert client.calls == []


def test_update_metric_of_a_missing_metric_raises_and_writes_nothing():
    client = FakeMetricsClient()
    with pytest.raises(CoaApiError):
        _tool(client, "update_metric")(name="ghost", unit="USD")
    assert [c[0] for c in client.calls] == ["get_metric"]


# ── delete_metric ───────────────────────────────────────────────────────


def test_delete_metric_returns_the_deleted_definition():
    client = FakeMetricsClient([_metric("m")])

    result = _tool(client, "delete_metric")(name="m")

    assert result == {"deleted": True, "metric": _metric("m")}
    assert "m" not in client.store


def _fragment(name: str) -> dict[str, Any]:
    return {"name": name, "description": f"{name} desc", "dataSourceId": "ds1", "sourceTable": "t", "fragment": {}}


def test_list_metrics_lists_every_kind_as_metric():
    client = FakeMetricsClient([_metric("a"), _fragment("b")])
    listed = _tool(client, "list_metrics")()["metrics"]
    assert [(m["name"], m["kind"]) for m in listed] == [("a", "raw"), ("b", "fragment")]
    assert "sql" in listed[0] and "fragment" in listed[1]


def test_list_metrics_reads_an_older_coa_s_metrics_member_when_models_is_absent():
    """A COA before 0.4.0 answers ListMetrics with ``metrics`` only: list it, rather than report 0 metrics."""
    client = FakeMetricsClient([_metric("a"), _metric("b"), _metric("c")])
    real = client.list_metrics

    def legacy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        page = real(*args, **kwargs)
        page.pop("models")
        return page

    client.list_metrics = legacy  # type: ignore[method-assign]
    listed = _tool(client, "list_metrics")()
    assert listed["count"] == 3 and [m["name"] for m in listed["metrics"]] == ["a", "b", "c"]
    assert _tool(client, "delete_metrics")(all_metrics_in_namespace=True)["count"] == 3


def test_update_metric_of_a_fragment_metric_names_the_kind_and_writes_nothing():
    client = FakeMetricsClient([_fragment("f")])
    with pytest.raises(ValueError, match=r"'f' is a fragment metric.*raw SQL metrics only"):
        _tool(client, "update_metric")(name="f", unit="USD")
    assert [c[0] for c in client.calls] == ["get_metric"]


def test_delete_metric_deletes_a_fragment_metric_and_returns_its_model():
    client = FakeMetricsClient([_fragment("f")])
    result = _tool(client, "delete_metric")(name="f")
    assert result["deleted"] is True and result["metric"]["kind"] == "fragment"
    assert "f" not in client.store and ("delete_metric", "f") in client.calls
    assert _tool(client, "delete_metric")(name="f") == {"deleted": False, "notFound": True, "name": "f"}


def test_delete_metric_of_a_missing_name_reports_not_found():
    client = FakeMetricsClient()
    assert _tool(client, "delete_metric")(name="ghost") == {"deleted": False, "notFound": True, "name": "ghost"}


# ── delete_metrics (bulk) ───────────────────────────────────────────────


def test_delete_metrics_dry_run_by_prefix_deletes_nothing_and_lists_the_exact_names():
    client = FakeMetricsClient([_metric("rev_a"), _metric("rev_b"), _metric("cost")])

    preview = _tool(client, "delete_metrics")(name_prefix="rev_")

    assert preview["dryRun"] is True
    assert preview["names"] == ["rev_a", "rev_b"]
    assert preview["confirmationCode"]
    assert not any(c[0] == "bulk_delete" for c in client.calls)
    assert set(client.store) == {"rev_a", "rev_b", "cost"}


def test_delete_metrics_refuses_a_stale_code_and_a_fresh_code_deletes_the_current_selection():
    client = FakeMetricsClient([_metric("rev_a"), _metric("rev_b")])
    tool = _tool(client, "delete_metrics")
    code = tool(name_prefix="rev_")["confirmationCode"]

    client.store["rev_c"] = _metric("rev_c")  # appeared after the preview
    refused = tool(name_prefix="rev_", apply=True, confirmation_code=code)
    assert refused["error"] == "confirmation"
    assert set(client.store) == {"rev_a", "rev_b", "rev_c"}

    fresh = tool(name_prefix="rev_")["confirmationCode"]
    result = tool(name_prefix="rev_", apply=True, confirmation_code=fresh)
    assert result == {"dryRun": False, "mode": "filter", "deleted": 3}
    # A confirmed small filter selection goes to COA's server-side filter in one call.
    assert [c[1] for c in client.calls if c[0] == "bulk_delete_server"] == [{"filter": {"namePrefix": "rev_"}}]
    assert not any(c[0] == "bulk_delete" for c in client.calls)


@pytest.mark.parametrize(
    "apply_kwargs", [{"all_metrics_in_namespace": True}, {"name_prefix": "rev_"}, {"data_source_id": "ds1"}]
)
def test_delete_metrics_code_from_a_names_preview_cannot_apply_another_selection(apply_kwargs):
    """The same metric names selected another way are a different operation:
    deleteAll or a filter deletes whatever matches when COA runs it."""
    client = FakeMetricsClient([_metric("rev_a"), _metric("rev_b")])
    tool = _tool(client, "delete_metrics")
    code = tool(names=["rev_a", "rev_b"])["confirmationCode"]

    refused = tool(**apply_kwargs, apply=True, confirmation_code=code)

    assert refused["error"] == "confirmation"
    assert set(client.store) == {"rev_a", "rev_b"}


@pytest.mark.parametrize(
    "apply_kwargs",
    [{"all_metrics_in_namespace": True}, {"data_source_id": "ds1"}, {"name_prefix": "rev"}, {"source_table": "t"}],
)
def test_delete_metrics_code_from_a_filter_preview_cannot_apply_another_filter(apply_kwargs):
    """A code binds the filter values and the deleteAll flag, not just the
    names selected today: each of these selects the same two metrics."""
    client = FakeMetricsClient([_metric("rev_a"), _metric("rev_b")])
    tool = _tool(client, "delete_metrics")
    code = tool(name_prefix="rev_")["confirmationCode"]

    refused = tool(**apply_kwargs, apply=True, confirmation_code=code)

    assert refused["error"] == "confirmation"
    assert set(client.store) == {"rev_a", "rev_b"}


def test_delete_metrics_by_names_reports_missing_names_and_skips_them():
    client = FakeMetricsClient([_metric("a")])
    preview = _tool(client, "delete_metrics")(names=["a", "ghost"])
    assert preview["names"] == ["a"]
    assert preview["missing"] == ["ghost"]


def test_delete_metrics_names_chunks_large_selections(monkeypatch):
    monkeypatch.setattr(metrics_module, "_BULK_DELETE_CHUNK", 2)
    client = FakeMetricsClient([_metric(f"m{i}") for i in range(5)], page_size=10)
    tool = _tool(client, "delete_metrics")
    names = [f"m{i}" for i in range(5)]
    code = tool(names=names)["confirmationCode"]

    result = tool(names=names, apply=True, confirmation_code=code)

    assert result["deleted"] == 5
    assert result["mode"] == "names"
    assert [len(c[1]) for c in client.calls if c[0] == "bulk_delete"] == [2, 2, 1]


@pytest.mark.parametrize(
    "kwargs",
    [
        {},  # no selection
        {"names": ["a"], "name_prefix": "a"},  # two selections
        {"names": []},
        {"name_prefix": ""},
        {"all_metrics_in_namespace": True, "data_source_id": "ds1"},
    ],
)
def test_delete_metrics_refuses_an_ambiguous_selection(kwargs):
    client = FakeMetricsClient([_metric("a")])
    with pytest.raises(ValueError):
        _tool(client, "delete_metrics")(**kwargs)
    assert client.calls == []


# ── import ──────────────────────────────────────────────────────────────


def test_import_inline_content_waits_for_the_job_and_tolerates_an_early_404():
    client = FakeMetricsClient()
    client.import_jobs = [
        metric_not_found(),
        {"jobId": "job1", "status": "IN_PROGRESS"},
        {"jobId": "job1", "status": "COMPLETED", "metricsCreated": 2, "errors": [], "warnings": []},
    ]

    result = _tool(client, "import_metrics_osi")(content="osi_spec_version: '1.0'\n")

    assert result["status"] == "COMPLETED"
    (_, (body, token)) = next(c for c in client.calls if c[0] == "import_osi")
    assert body == {"content": "osi_spec_version: '1.0'\n"}
    assert token


def test_import_returns_a_failed_job_instead_of_raising():
    client = FakeMetricsClient()
    client.import_jobs = [{"jobId": "job1", "status": "FAILED", "errors": ["dataset x unresolved"]}]

    result = _tool(client, "import_metrics_osi")(content="x: 1")

    assert result["status"] == "FAILED"
    assert result["errors"] == ["dataset x unresolved"]


def test_import_a_large_file_goes_through_the_upload_url_and_never_returns_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(metrics_module, "_INLINE_IMPORT_MAX_ESCAPED_CHARS", 10)
    (tmp_path / "metrics.yaml").write_text("osi_spec_version: '1.0'\n")
    client = FakeMetricsClient()
    client.import_jobs = [{"jobId": "job1", "status": "COMPLETED"}]

    result = _tool(client, "import_metrics_osi")(file_path="metrics.yaml")

    assert ("get_osi_upload_url", "metrics.yaml") in client.calls
    assert ("put_presigned", (24, "application/x-yaml")) in client.calls
    body = next(c for c in client.calls if c[0] == "import_osi")[1][0]
    assert body == {"s3Key": "ns1/imports/u/metrics.yaml"}
    assert "X-Amz-Signature" not in str(result)


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"file_path": "a.yaml", "content": "x"}, {"file_path": "metrics.json"}, {"content": "   "}],
)
def test_import_refuses_bad_input_without_calling_coa(kwargs):
    client = FakeMetricsClient()
    with pytest.raises(ValueError):
        _tool(client, "import_metrics_osi")(**kwargs)
    assert client.calls == []


def test_import_without_a_job_id_returns_the_sync_response():
    client = FakeMetricsClient()
    client.import_response = {"datasetsResolved": 1, "metricsCreated": 1, "metricsUpdated": 0}
    assert _tool(client, "import_metrics_osi")(content="x: 1") == client.import_response


# ── multi-format import and export ─────────────────────────────────────

_REC = '{"metrics": [{"name": "a"}]}'


def test_import_metrics_sends_the_selected_format_and_only_the_options_that_were_set():
    client = FakeMetricsClient()
    out = _tool(client, "import_metrics")(document_format="metric-records", content=_REC)
    assert out["result"]["metricRecords"]["created"] == ["a"]
    assert next(c for c in client.calls if c[0] == "import_metrics")[1] == {
        "documentFormat": "metric-records",
        "content": _REC,
    }

    client.calls.clear()
    _tool(client, "import_metrics")(
        document_format="governed-documents", content=_REC, data_source_id="ds1", replace=True, validate_only=True
    )
    assert next(c for c in client.calls if c[0] == "import_metrics")[1] == {
        "documentFormat": "governed-documents",
        "content": _REC,
        "dataSourceId": "ds1",
        "replace": True,
        "dryRun": True,
    }
    client.calls.clear()
    _tool(client, "import_metrics")(document_format="ossie", content=_REC, accept_losses=True)
    assert next(c for c in client.calls if c[0] == "import_metrics")[1]["acceptLosses"] is True


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"document_format": "osi", "content": _REC}, "import_metrics_osi"),
        ({"document_format": "csv", "content": _REC}, "unknown document_format"),
        ({"document_format": "metric-records", "content": _REC, "replace": True}, "replace"),
        ({"document_format": "ossie", "content": _REC, "replace": True}, "replace"),
        ({"document_format": "coa-native", "content": _REC, "accept_losses": True}, "accept_losses"),
        ({"document_format": "governed-documents", "content": _REC, "accept_losses": True}, "accept_losses"),
        ({"document_format": "metric-records", "content": _REC, "data_source_id": "ds1"}, "data_source_id"),
        ({"document_format": "governed-documents", "content": _REC}, "needs data_source_id"),
        ({"document_format": "metric-records"}, "exactly one of"),
        ({"document_format": "metric-records", "file_path": "a.json", "content": _REC}, "exactly one of"),
        ({"document_format": "metric-records", "file_path": "a.txt"}, r"\.json or \.yaml or \.yml"),
    ],
)
def test_import_metrics_refuses_bad_arguments_without_calling_coa(kwargs, match):
    client = FakeMetricsClient()
    with pytest.raises(ValueError, match=match):
        _tool(client, "import_metrics")(**kwargs)
    assert client.calls == []


def test_import_metrics_reads_a_json_file_inline_and_uploads_a_big_one_under_a_yaml_name(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "small.json").write_text(_REC)
    (tmp_path / "big.json").write_text('{"metrics": []}' + " " * 9_000)
    client = FakeMetricsClient()
    tool = _tool(client, "import_metrics")

    tool(document_format="metric-records", file_path="small.json")
    assert next(c for c in client.calls if c[0] == "import_metrics")[1]["content"] == _REC
    assert not [c for c in client.calls if c[0] == "get_osi_upload_url"]

    client.calls.clear()
    out = tool(document_format="metric-records", file_path="big.json")
    assert ("get_osi_upload_url", "big.yaml") in client.calls
    assert next(c for c in client.calls if c[0] == "import_metrics")[1] == {
        "documentFormat": "metric-records",
        "s3Key": "ns1/imports/u/big.yaml",
    }
    assert "X-Amz-Signature" not in str(out)


def test_import_metrics_cuts_long_report_lists_and_counts_them():
    client = FakeMetricsClient()
    client.import_metrics_response = {
        "documentFormat": "ossie",
        "result": {"ossie": {"imported": 0, "refused": [{"i": n} for n in range(120)], "carried": []}},
    }
    report = _tool(client, "import_metrics")(document_format="ossie", content=_REC)["result"]["ossie"]
    assert len(report["refused"]) == 50 and report["refusedCount"] == 120
    assert report["carried"] == [] and "carriedCount" not in report


@pytest.mark.parametrize("content", ["", "   \n"])
def test_import_metrics_refuses_empty_content_without_calling_coa(content):
    client = FakeMetricsClient()
    with pytest.raises(ValueError, match="must not be empty"):
        _tool(client, "import_metrics")(document_format="metric-records", content=content)
    assert client.calls == []


def test_import_metrics_uploads_non_ascii_content_whole(monkeypatch):
    monkeypatch.setattr(metrics_module, "_INLINE_IMPORT_MAX_ESCAPED_CHARS", 10)
    client = FakeMetricsClient()
    uploaded: list[bytes] = []
    client.put_presigned = lambda url, data, content_type, **kw: uploaded.append(data)  # type: ignore[method-assign]
    text = '{"metrics": [{"description": "売上 ✓"}]}'
    _tool(client, "import_metrics")(document_format="metric-records", content=text)
    assert uploaded == [text.encode("utf-8")]


def test_import_metrics_cuts_a_long_list_nested_inside_a_short_one():
    client = FakeMetricsClient()
    client.import_metrics_response = {
        "documentFormat": "metric-records",
        "result": {"validation": {"valid": False, "refusals": [{"path": "a", "items": list(range(200))}]}},
    }
    result = _tool(client, "import_metrics")(document_format="metric-records", content=_REC)["result"]
    (refusal,) = result["validation"]["refusals"]
    assert len(refusal["items"]) == 50 and refusal["itemsCount"] == 200


@pytest.mark.parametrize(
    "err",
    [
        CoaApiError("POST", "/x", 501, '{"message": "Not implemented"}'),
        CoaApiError("POST", "/x", 403, '{"message":"Missing Authentication Token"}'),
    ],
)
def test_import_and_export_metrics_say_unavailable_when_the_deployment_has_no_interchange_routes(err):
    client = FakeMetricsClient()
    client.interchange_error = err
    imported = _tool(client, "import_metrics")(document_format="ossie", content=_REC)
    exported = _tool(client, "export_metrics")(document_format="ossie")
    for out in (imported, exported):
        assert out["error"] == "unavailable" and "upgrade COA" in out["errors"][0]


def test_import_metrics_raises_a_refusal_from_coa():
    client = FakeMetricsClient()
    client.interchange_error = CoaApiError("POST", "/x", 400, '{"message": "duplicate_name"}')
    with pytest.raises(CoaApiError, match="duplicate_name"):
        _tool(client, "import_metrics")(document_format="metric-records", content=_REC)


def test_export_metrics_asks_for_the_format_and_only_the_options_that_were_set():
    client = FakeMetricsClient()
    _tool(client, "export_metrics")(document_format="metric-records", name="churn", serialization="yaml")
    assert next(c for c in client.calls if c[0] == "export_metrics")[1] == (
        "metric-records",
        {"serialization": metrics_module.ExportSerialization.YAML, "name": "churn"},
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"document_format": "ossie"},
        {"document_format": "governed-documents", "data_source_id": "ds1"},
        {"document_format": "metric-records"},
        {"document_format": "coa-native"},
    ],
)
def test_export_metrics_sends_no_serialization_unless_the_caller_chose_one(kwargs):
    """COA refuses an ``as`` control for ossie and governed-documents, so a default must send none."""
    client = FakeMetricsClient()
    _tool(client, "export_metrics")(**kwargs)
    (_, (_, options)) = next(c for c in client.calls if c[0] == "export_metrics")
    assert "serialization" not in options


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"document_format": "osi"}, "export_metrics_osi"),
        ({"document_format": "ossie", "name": "m"}, "name"),
        ({"document_format": "metric-records", "fragment_metrics": True}, "fragment_metrics"),
        ({"document_format": "coa-native", "kind": "segment"}, "go together"),
        ({"document_format": "coa-native", "key": "s1"}, "go together"),
        ({"document_format": "coa-native", "kind": "table", "key": "x"}, "kind 'table' is not one of"),
        ({"document_format": "ossie", "serialization": "xml"}, "serialization 'xml' is not one of"),
        ({"document_format": "ossie", "serialization": "yaml"}, "do not apply"),
        ({"document_format": "governed-documents", "data_source_id": "ds1", "serialization": "json"}, "do not apply"),
        ({"document_format": "governed-documents"}, "needs data_source_id"),
        ({"document_format": "metric-records", "data_source_id": "ds1"}, "data_source_id"),
        ({"document_format": "metric-records", "output_path": "out.yaml"}, r"\.json file"),
        ({"document_format": "metric-records", "serialization": "yaml", "output_path": "out.json"}, "yaml or .yml"),
    ],
)
def test_export_metrics_refuses_bad_arguments_without_calling_coa(kwargs, match, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = FakeMetricsClient()
    with pytest.raises(ValueError, match=match):
        _tool(client, "export_metrics")(**kwargs)
    assert client.calls == []


def test_export_metrics_writes_a_new_file_reports_what_it_leaves_out_and_never_replaces(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = FakeMetricsClient()
    client.export_content = '{"metrics": []}'
    client.export_extra = {"losses": [{"object": "segment:s"}], "withheld": 2}
    out = _tool(client, "export_metrics")(document_format="coa-native", kind="segment", key="s1", output_path="e.json")
    assert out["path"].endswith("e.json") and (tmp_path / "e.json").read_text() == '{"metrics": []}'
    assert out["losses"] == [{"object": "segment:s"}] and out["withheld"] == 2
    with pytest.raises(ValueError, match="already exists"):
        _tool(client, "export_metrics")(document_format="coa-native", output_path="e.json")


def test_export_metrics_with_no_match_is_empty_not_an_error():
    client = FakeMetricsClient()
    client.export_content = None
    out = _tool(client, "export_metrics")(document_format="metric-records", name="ghost")
    assert out["content"] is None and out["count"] == 0
    assert "Metric not found in namespace" in out["note"]


# ── export ──────────────────────────────────────────────────────────────


def test_export_truncates_inline_and_writes_the_full_yaml_to_output_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(metrics_module, "_EXPORT_INLINE_MAX_CHARS", 5)
    client = FakeMetricsClient()
    client.export_content = "0123456789"

    result = _tool(client, "export_metrics_osi")(names=["a"], output_path="out.yaml")

    assert result["content"] == "01234"
    assert result["truncated"] is True
    assert result["path"] == str((tmp_path / "out.yaml").resolve())
    assert (tmp_path / "out.yaml").read_text() == "0123456789"
    assert ("export_osi", ["a"]) in client.calls


def test_export_reports_what_the_file_leaves_out_and_what_the_grant_hides():
    client = FakeMetricsClient()
    loss = {"object": "graph_source", "path": "a", "reason": "not in OSI", "message": "m"}
    client.export_extra = {"losses": [loss], "withheld": 2}

    result = _tool(client, "export_metrics_osi")()

    assert result["losses"] == [loss]
    assert result["withheld"] == 2
    assert "lossesCount" not in result


def test_export_caps_a_long_losses_list_and_reports_the_count(monkeypatch):
    monkeypatch.setattr(metrics_module, "_EXPORT_LOSSES_MAX", 2)
    client = FakeMetricsClient()
    client.export_extra = {"losses": [{"object": f"o{i}"} for i in range(5)]}

    result = _tool(client, "export_metrics_osi")()

    assert result["losses"] == [{"object": "o0"}, {"object": "o1"}]
    assert result["lossesCount"] == 5


def test_export_omits_losses_and_withheld_when_there_are_none():
    client = FakeMetricsClient()
    client.export_extra = {"losses": [], "withheld": 0}
    assert set(_tool(client, "export_metrics_osi")()) == {"content", "truncated", "characters"}


def test_export_with_no_matching_metric_returns_none():
    client = FakeMetricsClient()
    client.export_content = None
    assert _tool(client, "export_metrics_osi")() == {"content": None, "count": 0}


def test_export_refuses_a_path_outside_the_working_directory():
    client = FakeMetricsClient()
    with pytest.raises(ValueError):
        _tool(client, "export_metrics_osi")(output_path="../escape.yaml")
    assert client.calls == []


@pytest.mark.parametrize("path", [".hidden.yaml", ".git/out.yaml", "out.txt", "out"])
def test_export_refuses_a_hidden_or_non_yaml_path_before_calling_coa(path, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = FakeMetricsClient()
    with pytest.raises(ValueError, match="not hidden"):
        _tool(client, "export_metrics_osi")(output_path=path)
    assert client.calls == []


def test_import_refuses_a_hidden_file_before_calling_coa(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".secret.yaml").write_text("a: 1")
    client = FakeMetricsClient()
    with pytest.raises(ValueError, match="hidden"):
        _tool(client, "import_metrics_osi")(file_path=".secret.yaml")
    assert client.calls == []


def test_import_refuses_a_yaml_named_link_to_another_kind_of_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "notes.json").write_text("a: 1")
    os.symlink(tmp_path / "notes.json", tmp_path / "m.yaml")
    client = FakeMetricsClient()
    with pytest.raises(ValueError, match=r"\.yaml or \.yml"):
        _tool(client, "import_metrics_osi")(file_path="m.yaml")
    assert client.calls == []


def test_export_never_replaces_an_existing_file_and_asks_coa_for_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "out.yaml").write_text("mine")
    client = FakeMetricsClient()
    with pytest.raises(ValueError, match="already exists"):
        _tool(client, "export_metrics_osi")(output_path="out.yaml")
    assert (tmp_path / "out.yaml").read_text() == "mine"
    assert client.calls == []


def test_export_refuses_a_missing_directory_before_asking_coa(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = FakeMetricsClient()
    with pytest.raises(ValueError, match="directory does not exist"):
        _tool(client, "export_metrics_osi")(output_path="nope/out.yaml")
    assert client.calls == []


def test_update_metric_of_a_metric_with_a_dialect_outside_coas_six_is_refused_before_any_write():
    stored = _metric("m")
    stored["expression"] = {"dialects": [{"dialect": "bigquery", "expression": "SELECT 1 FROM t"}]}
    client = FakeMetricsClient([stored])
    with pytest.raises(ValueError, match="dialects.0.dialect"):
        _tool(client, "update_metric")(name="m", unit="USD")
    assert not any(c[0] == "update_metric" for c in client.calls)


def test_export_does_not_follow_a_symlink_planted_after_the_path_check(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path.resolve() / "keep.txt"
    target.write_text("keep")
    link = tmp_path.resolve() / "out.yaml"
    os.symlink(target, link)
    # The check saw a plain path; the link appeared before the write.
    monkeypatch.setattr(metrics_module, "safe_relative_path", lambda path, *, label: str(link))
    monkeypatch.setattr(metrics_module, "refuse_existing", lambda path, label: None)
    with pytest.raises((OSError, ValueError)):
        _tool(FakeMetricsClient(), "export_metrics_osi")(output_path="out.yaml")
    assert target.read_text() == "keep"


# ── client ──────────────────────────────────────────────────────────────


class _Tokens:
    def get_id_token(self) -> str:
        return "t"


def _http_client() -> CoaApiClient:
    return CoaApiClient(base_url="https://coa.example.com", token_provider=_Tokens())


def _ok(body: dict[str, Any]) -> MagicMock:
    resp = MagicMock(status_code=200, content=b"{}", text="{}", headers={})
    resp.json.return_value = body
    return resp


def test_client_export_osi_is_always_inline_with_repeated_names():
    client = _http_client()
    with patch.object(client._session, "request", return_value=_ok({"content": "y"})) as req:
        client.export_osi("ns1", names=["a b", "c"])

    url = req.call_args.args[1]
    assert urlsplit(url).path == "/namespaces/ns1/export-osi"
    assert parse_qs(urlsplit(url).query) == {"format": ["inline"], "names": ["a b", "c"]}


# ── more update, delete, import and export cases ────────────────────────


def test_mutating_tool_names_are_exactly_the_seven_writers():
    """Pinned exactly: a superset check would still pass with a writer dropped from the gate."""
    assert {
        "create_metric",
        "update_metric",
        "delete_metric",
        "delete_metrics",
        "delete_segment",
        "import_metrics_osi",
        "import_metrics",
    } == metrics_module.MUTATING_TOOL_NAMES
    tool_names = {t.tool_name for t in build_metrics_tools(FakeMetricsClient(), "ns1")}  # type: ignore[arg-type]
    assert tool_names - metrics_module.MUTATING_TOOL_NAMES == {
        "list_metrics",
        "get_metric",
        "list_segments",
        "get_segment",
        "validate_metric",
        "get_import_job",
        "export_metrics_osi",
        "export_metrics",
    }


@pytest.mark.parametrize("dialect", ["ATHENA", "bigquery", "ansi_sql"])
def test_unknown_dialect_is_refused_locally_even_for_validate(dialect):
    """COA's ValidateMetric does not check the dialect enum; create/update reject it."""
    client = FakeMetricsClient()
    with pytest.raises(ValueError, match="unknown dialect") as excinfo:
        _tool(client, "validate_metric")(
            name="m",
            description="d",
            expressions=[{"dialect": dialect, "expression": "SELECT 1 FROM t"}],
            data_source_id="ds1",
            source_table="t",
        )
    assert "expected one of" in str(excinfo.value)
    assert ("use TRINO for Athena" in str(excinfo.value)) == (dialect == "ATHENA")
    assert client.calls == []


@pytest.mark.parametrize(
    ("warnings", "valid"),
    [
        ([{"severity": "INFO"}, {"severity": "ERROR"}], False),
        ([{"severity": "INFO"}, {"severity": "WARNING"}], True),
        ([], True),
        (None, True),
    ],
)
def test_validate_metric_valid_flag_over_mixed_findings(warnings, valid):
    client = FakeMetricsClient()
    client.validate_warnings = warnings  # type: ignore[assignment]
    result = _tool(client, "validate_metric")(
        name="m", description="d", expressions=_EXPR, data_source_id="ds1", source_table="t"
    )
    assert result["valid"] is valid
    assert result["warnings"] == (warnings or [])


def test_get_metric_refuses_an_over_long_name():
    with pytest.raises(ValueError):
        _tool(FakeMetricsClient(), "get_metric")(name="a" * 129)


def test_update_metric_changed_fields_ignores_a_value_set_to_its_current_value():
    client = FakeMetricsClient([_metric("m", unit="USD")])
    result = _tool(client, "update_metric")(name="m", description="m desc", unit="EUR")
    assert result["changedFields"] == ["unit"]


def test_update_metric_never_sends_a_null_previous_field():
    client = FakeMetricsClient([_metric("m", unit=None, returnType="decimal")])
    _tool(client, "update_metric")(name="m", description="x")
    body = next(c for c in client.calls if c[0] == "update_metric")[1][1]
    assert "unit" not in body
    assert body["returnType"] == "decimal"


def test_delete_metric_reraises_a_non_404_error():
    client = FakeMetricsClient([_metric("m")])
    client.get_metric = MagicMock(side_effect=CoaApiError("GET", "/x", 500, "boom"))  # type: ignore[method-assign]
    with pytest.raises(CoaApiError):
        _tool(client, "delete_metric")(name="m")


def test_delete_metrics_by_data_source_filter_selects_only_that_source():
    client = FakeMetricsClient([_metric("a"), _metric("b", dataSourceId="ds2"), _metric("c", sourceTable="other")])
    tool = _tool(client, "delete_metrics")

    by_source = tool(data_source_id="ds1")
    by_table = tool(source_table="other")
    combined = tool(data_source_id="ds1", name_prefix="c")

    assert by_source["names"] == ["a", "c"]
    assert by_table["names"] == ["c"]
    assert combined["names"] == ["c"]
    result = tool(data_source_id="ds1", apply=True, confirmation_code=by_source["confirmationCode"])
    assert result == {"dryRun": False, "mode": "filter", "deleted": 2}
    assert set(client.store) == {"b"}


def test_delete_metrics_prefix_matches_only_at_the_start():
    client = FakeMetricsClient([_metric("rev_a"), _metric("old_rev_x")])
    assert _tool(client, "delete_metrics")(name_prefix="rev_")["names"] == ["rev_a"]


@pytest.mark.parametrize("kwargs", [{"data_source_id": ""}, {"source_table": "  "}, {"names": [" "]}])
def test_delete_metrics_refuses_a_blank_filter_or_name(kwargs):
    """A blank filter is dropped from the ListMetrics query, which would select the whole namespace."""
    client = FakeMetricsClient([_metric("a")])
    with pytest.raises(ValueError):
        _tool(client, "delete_metrics")(**kwargs)
    assert client.calls == []


def test_delete_metrics_reports_names_coa_did_not_delete():
    client = FakeMetricsClient([_metric("a"), _metric("b")])
    tool = _tool(client, "delete_metrics")
    code = tool(names=["a", "b"])["confirmationCode"]
    real_bulk = client.bulk_delete_metrics_by_name

    def bulk_with_b_vanishing(namespace_id, names):
        client.store.pop("b", None)  # deleted by someone else after the apply's re-list
        return real_bulk(namespace_id, names)

    client.bulk_delete_metrics_by_name = bulk_with_b_vanishing  # type: ignore[method-assign]
    result = tool(names=["a", "b"], apply=True, confirmation_code=code)

    assert result == {"dryRun": False, "mode": "names", "deleted": 1, "notDeleted": ["b"]}


def test_delete_metrics_partial_failure_reports_the_chunks_already_deleted(monkeypatch):
    monkeypatch.setattr(metrics_module, "_BULK_DELETE_CHUNK", 2)
    client = FakeMetricsClient([_metric(f"m{i}") for i in range(5)], page_size=10)
    tool = _tool(client, "delete_metrics")
    names = [f"m{i}" for i in range(5)]
    code = tool(names=names)["confirmationCode"]
    real_bulk = client.bulk_delete_metrics_by_name
    calls = {"n": 0}

    def flaky(namespace_id, names):
        calls["n"] += 1
        if calls["n"] == 2:
            raise CoaApiError("POST", "/x", 504, "Endpoint request timed out")
        return real_bulk(namespace_id, names)

    client.bulk_delete_metrics_by_name = flaky  # type: ignore[method-assign]
    result = tool(names=names, apply=True, confirmation_code=code)

    assert result["error"] == "partial"
    assert result["deleted"] == 2
    assert result["unconfirmed"] == ["m2", "m3", "m4"]


def test_delete_metrics_first_chunk_refusal_raises_because_nothing_was_deleted():
    client = FakeMetricsClient([_metric("a")])
    tool = _tool(client, "delete_metrics")
    code = tool(names=["a"])["confirmationCode"]
    client.bulk_delete_metrics_by_name = MagicMock(  # type: ignore[method-assign]
        side_effect=CoaApiError("POST", "/x", 403, "no")
    )
    with pytest.raises(CoaApiError):
        tool(names=["a"], apply=True, confirmation_code=code)


@pytest.mark.parametrize("failure", MAY_HAVE_DELETED_FAILURES)
def test_delete_metrics_first_chunk_that_may_have_deleted_is_reported_as_partial(failure):
    client = FakeMetricsClient([_metric("a"), _metric("b")])
    tool = _tool(client, "delete_metrics")
    code = tool(names=["a", "b"])["confirmationCode"]
    client.bulk_delete_metrics_by_name = MagicMock(side_effect=failure)  # type: ignore[method-assign]

    result = tool(names=["a", "b"], apply=True, confirmation_code=code)

    assert result["error"] == "partial"
    assert result["unconfirmed"] == ["a", "b"]
    assert result["deleted"] == 0


def test_import_uses_a_fresh_client_token_per_call():
    client = FakeMetricsClient()
    client.import_jobs = [{"jobId": "job1", "status": "COMPLETED"}, {"jobId": "job1", "status": "COMPLETED"}]
    tool = _tool(client, "import_metrics_osi")
    tool(content="x: 1")
    tool(content="x: 1")
    tokens = [c[1][1] for c in client.calls if c[0] == "import_osi"]
    assert len(tokens) == 2 and tokens[0] != tokens[1]


def test_import_a_small_file_is_sent_inline_without_an_upload(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "metrics.yml").write_text("osi_spec_version: '1.0'\n")
    client = FakeMetricsClient()
    client.import_jobs = [{"jobId": "job1", "status": "COMPLETED"}]

    _tool(client, "import_metrics_osi")(file_path="metrics.yml")

    assert [c[0] for c in client.calls if c[0] in ("get_osi_upload_url", "put_presigned")] == []
    assert next(c for c in client.calls if c[0] == "import_osi")[1][0] == {"content": "osi_spec_version: '1.0'\n"}


def test_import_refuses_a_file_over_what_coa_reads_from_an_upload_before_uploading(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(metrics_module, "_UPLOAD_IMPORT_MAX_BYTES", 20)
    (tmp_path / "big.yaml").write_text("osi_spec_version: '1.0'\n# padding padding\n")
    client = FakeMetricsClient()

    with pytest.raises(ValueError, match="1 byte to 20 bytes"):
        _tool(client, "import_metrics_osi")(file_path="big.yaml")

    assert client.calls == []


def test_get_import_job_reads_the_named_job():
    client = FakeMetricsClient()
    client.import_jobs = [{"jobId": "j9", "status": "IN_PROGRESS"}]
    assert _tool(client, "get_import_job")(job_id="j9") == {"jobId": "j9", "status": "IN_PROGRESS"}
    assert ("get_import_job", "j9") in client.calls


def test_import_names_the_upload_after_the_file_that_was_opened(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.yaml").write_text("x: 123456")
    (tmp_path / "b.yml").write_text("y: 123456")
    monkeypatch.setattr(metrics_module, "_INLINE_IMPORT_MAX_ESCAPED_CHARS", 5)
    real = metrics_module.read_local_file
    monkeypatch.setattr(metrics_module, "read_local_file", lambda _p, **kw: real("b.yml", **kw))
    client = FakeMetricsClient()
    client.import_jobs = [{"jobId": "job1", "status": "COMPLETED"}]
    _tool(client, "import_metrics_osi")(file_path="a.yaml")
    assert ("get_osi_upload_url", "b.yml") in client.calls


def test_import_uploads_content_too_large_to_send_inline_and_refuses_content_over_the_upload_limit(monkeypatch):
    monkeypatch.setattr(metrics_module, "_INLINE_IMPORT_MAX_ESCAPED_CHARS", 5)
    monkeypatch.setattr(metrics_module, "_UPLOAD_IMPORT_MAX_BYTES", 20)
    client = FakeMetricsClient()
    client.import_jobs = [{"jobId": "job1", "status": "COMPLETED"}]

    _tool(client, "import_metrics_osi")(content="x: 123456")

    assert ("get_osi_upload_url", "metrics.yaml") in client.calls
    assert next(c for c in client.calls if c[0] == "import_osi")[1][0] == {"s3Key": "ns1/imports/u/metrics.yaml"}
    client.calls.clear()
    with pytest.raises(ValueError, match="at most 20 bytes"):
        _tool(client, "import_metrics_osi")(content="x: " + "1" * 30)
    assert client.calls == []


def test_import_uploads_a_document_over_the_apis_8kb_body_limit_with_the_real_limits():
    """The API's WAF answers 403 to a request body over 8 KB; the inline path must stay under it."""
    client = FakeMetricsClient()
    client.import_jobs = [{"jobId": "job1", "status": "COMPLETED"}] * 2
    tool = _tool(client, "import_metrics_osi")

    tool(content="osi_spec_version: '1.0'\n# " + "x" * 6_000)
    assert next(c for c in client.calls if c[0] == "import_osi")[1][0].keys() == {"content"}
    client.calls.clear()

    tool(content="osi_spec_version: '1.0'\n# " + "x" * 9_000)
    assert next(c for c in client.calls if c[0] == "import_osi")[1][0].keys() == {"s3Key"}


def test_import_bounds_inline_by_the_json_escaped_size(tmp_path, monkeypatch):
    """Non-ASCII text grows to \\uXXXX in the JSON body; such a file goes through the upload path."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(metrics_module, "_INLINE_IMPORT_MAX_ESCAPED_CHARS", 20)
    (tmp_path / "m.yaml").write_text("d: 売上売上売上", encoding="utf-8")  # 21 bytes, 32 escaped chars
    client = FakeMetricsClient()
    client.import_jobs = [{"jobId": "job1", "status": "COMPLETED"}]

    _tool(client, "import_metrics_osi")(file_path="m.yaml")

    assert ("get_osi_upload_url", "m.yaml") in client.calls


def test_import_refuses_a_non_utf8_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "bad.yaml").write_bytes(b"\xff\xfe\x00x")
    client = FakeMetricsClient()
    with pytest.raises(ValueError, match="UTF-8"):
        _tool(client, "import_metrics_osi")(file_path="bad.yaml")
    assert client.calls == []


def test_import_upload_url_without_url_raises_without_echoing_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(metrics_module, "_INLINE_IMPORT_MAX_ESCAPED_CHARS", 1)
    (tmp_path / "m.yaml").write_text("x: 1")
    client = FakeMetricsClient()
    client.get_osi_upload_url = lambda ns, fn: {"s3Key": "k", "note": "X-Amz-Signature=zzz"}  # type: ignore[method-assign]
    with pytest.raises(RuntimeError) as exc_info:
        _tool(client, "import_metrics_osi")(file_path="m.yaml")
    assert "X-Amz-Signature" not in str(exc_info.value)
    assert not any(c[0] == "import_osi" for c in client.calls)


def test_import_404_grace_is_bounded(monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(shared_module.time, "monotonic", lambda: clock["t"])
    client = FakeMetricsClient()

    def get_job(namespace_id, job_id):
        clock["t"] += 20.0
        raise metric_not_found()

    client.get_import_job = get_job  # type: ignore[method-assign]
    with pytest.raises(CoaApiError):
        _tool(client, "import_metrics_osi")(content="x: 1")
    assert clock["t"] <= 60.0


def test_import_honours_timeout_seconds():
    client = FakeMetricsClient()
    client.import_jobs = [{"jobId": "job1", "status": "IN_PROGRESS"}] * 5
    with pytest.raises(PollTimeoutError):
        _tool(client, "import_metrics_osi")(content="x: 1", timeout_seconds=0)


def test_export_reraises_a_non_404_error_instead_of_reporting_no_metrics():
    client = FakeMetricsClient()
    client.export_osi = MagicMock(side_effect=CoaApiError("GET", "/x", 500, "boom"))  # type: ignore[method-assign]
    with pytest.raises(CoaApiError):
        _tool(client, "export_metrics_osi")()


def test_export_without_content_raises():
    client = FakeMetricsClient()
    client.export_osi = lambda ns, names=None: {}  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        _tool(client, "export_metrics_osi")()


def test_export_exact_cap_is_not_truncated(monkeypatch):
    monkeypatch.setattr(metrics_module, "_EXPORT_INLINE_MAX_CHARS", 10)
    client = FakeMetricsClient()
    client.export_content = "0123456789"
    result = _tool(client, "export_metrics_osi")()
    assert result == {"content": "0123456789", "truncated": False, "characters": 10}


def test_export_refuses_an_empty_names_list():
    client = FakeMetricsClient()
    with pytest.raises(ValueError):
        _tool(client, "export_metrics_osi")(names=[])
    assert client.calls == []


def test_list_metrics_tool_asks_for_the_largest_page_coa_allows():
    client = FakeMetricsClient()
    seen: list[int] = []
    real = client.list_metrics

    def spy(namespace_id, **kwargs):
        seen.append(kwargs["max_results"])
        return real(namespace_id, **kwargs)

    client.list_metrics = spy  # type: ignore[method-assign]
    _tool(client, "list_metrics")()
    assert seen == [200]


@pytest.mark.parametrize(
    ("call", "verb", "path", "body"),
    [
        (lambda c: c.get_metric("ns1", "m/x"), "GET", "/namespaces/ns1/metrics/m%2Fx", None),
        (
            lambda c: c.update_metric("ns1", "m/x", UpdateMetricRequestContent.model_validate(_BODY)),
            "PUT",
            "/namespaces/ns1/metrics/m%2Fx",
            _BODY,
        ),
        (
            lambda c: c.validate_metric("ns1", ValidateMetricRequestContent.model_validate({"name": "m", **_BODY})),
            "POST",
            "/namespaces/ns1/metrics/validate",
            {"name": "m", **_BODY},
        ),
        (
            lambda c: c.get_osi_upload_url("ns1", "a.yaml"),
            "POST",
            "/namespaces/ns1/import-osi/upload-url",
            {"filename": "a.yaml"},
        ),
    ],
)
def test_client_metric_method_routes(call, verb, path, body):
    client = _http_client()
    with patch.object(client._session, "request", return_value=_ok({})) as req:
        call(client)
    assert req.call_args.args == (verb, f"https://coa.example.com{path}")
    assert req.call_args.kwargs["json"] == body


def test_client_list_metrics_sends_camelcase_filters():
    client = _http_client()
    with patch.object(client._session, "request", return_value=_ok({"metrics": []})) as req:
        client.list_metrics("ns1", data_source_id="d", source_table="t")
    url = req.call_args.args[1]
    assert parse_qs(urlsplit(url).query) == {"maxResults": ["200"], "dataSourceId": ["d"], "sourceTable": ["t"]}


# ── label (display-only) ────────────────────────────────────────────────

_LABEL_ARGS = {"name": "m", "description": "d", "expressions": _EXPR, "data_source_id": "ds1", "source_table": "t"}


@pytest.mark.parametrize(
    ("tool_name", "call"), [("create_metric", "create_metric"), ("validate_metric", "validate_metric")]
)
def test_create_and_validate_send_the_label(tool_name, call):
    client = FakeMetricsClient()
    _tool(client, tool_name)(**_LABEL_ARGS, label="Monthly Revenue")
    (_, sent) = next(c for c in client.calls if c[0] == call)
    body = sent[0] if call == "create_metric" else sent
    assert body["label"] == "Monthly Revenue"


def test_create_without_a_label_omits_it():
    client = FakeMetricsClient()
    _tool(client, "create_metric")(**_LABEL_ARGS)
    (_, (body, _token)) = next(c for c in client.calls if c[0] == "create_metric")
    assert "label" not in body


def test_update_metric_preserves_an_existing_label():
    """UpdateMetric is a full replace: omitting the label would clear it."""
    client = FakeMetricsClient([_metric("m", label="Revenue")])
    _tool(client, "update_metric")(name="m", description="new desc")
    (_, (_name, body)) = next(c for c in client.calls if c[0] == "update_metric")
    assert body["label"] == "Revenue"


def test_update_metric_sets_and_clears_the_label():
    client = FakeMetricsClient([_metric("m", label="Old")])
    _tool(client, "update_metric")(name="m", label="New")
    assert client.store["m"]["label"] == "New"

    result = _tool(client, "update_metric")(name="m", clear_fields=["label"])
    assert "label" not in client.store["m"]
    assert "label" in result["changedFields"]


def test_update_metric_refuses_when_the_pre_read_returns_no_definition():
    client = FakeMetricsClient()
    client.get_metric = lambda ns, name: {}
    with pytest.raises(RuntimeError, match="no definition"):
        _tool(client, "update_metric")(name="m1", description="new")
    assert not any(c[0] == "update_metric" for c in client.calls)


def test_delete_metric_deletes_nothing_when_the_pre_read_returns_no_definition():
    client = FakeMetricsClient()
    client.get_metric = lambda ns, name: {"metric": None}
    with pytest.raises(RuntimeError, match="nothing was deleted"):
        _tool(client, "delete_metric")(name="m1")
    assert not any(c[0] == "delete_metric" for c in client.calls)


def test_a_server_side_delete_answer_without_a_count_is_partial_not_zero():
    client = FakeMetricsClient([_metric("a"), _metric("c")])
    client.bulk_delete_metrics = lambda namespace_id, **kwargs: {}
    tool = _tool(client, "delete_metrics")
    preview = tool(data_source_id="ds1")

    result = tool(data_source_id="ds1", apply=True, confirmation_code=preview["confirmationCode"])

    assert result["error"] == "partial"
    assert result["unconfirmed"] == ["a", "c"]
    assert "deleted" not in result


def test_a_by_name_delete_chunk_answered_without_a_count_is_partial_from_that_chunk_on():
    client = FakeMetricsClient([_metric(f"m{i:02d}") for i in range(30)])
    answers = iter([{"deleted": 25}, {}])
    client.bulk_delete_metrics_by_name = lambda namespace_id, names: next(answers)
    tool = _tool(client, "delete_metrics")
    preview = tool(name_prefix="m", all_metrics_in_namespace=False)

    result = tool(name_prefix="m", apply=True, confirmation_code=preview["confirmationCode"])

    assert result["error"] == "partial"
    assert result["deleted"] == 25
    assert len(result["unconfirmed"]) == 5


def test_a_by_name_delete_whose_first_chunk_has_no_count_deletes_nothing_it_can_confirm():
    client = FakeMetricsClient([_metric(f"m{i:02d}") for i in range(30)])
    client.bulk_delete_metrics_by_name = lambda namespace_id, names: {}
    tool = _tool(client, "delete_metrics")
    preview = tool(name_prefix="m")

    result = tool(name_prefix="m", apply=True, confirmation_code=preview["confirmationCode"])

    assert result["error"] == "partial"
    assert result["deleted"] == 0
    assert len(result["unconfirmed"]) == 30
