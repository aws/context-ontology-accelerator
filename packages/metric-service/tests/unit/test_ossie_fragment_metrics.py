# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A fragment metric is in the Ossie export on request, and an import rebuilds its record.

By default (reader-first) the export keeps each fragment metric a named ``fragment_metric`` loss, as the
previous release wrote it, so that release still imports the file. With ``fragmentMetrics=true`` the export writes
the fragment metric as a native Ossie metric named after the record. Its expression is the
member count (``COUNT(DISTINCT <dataset>.<key column>)``), which is what a plain Ossie reader sees, and its COA
entry carries the whole record under ``fragmentMetric``, as one JSON text in the metric-record file's record form
(numbers travel exactly). It is no longer a ``fragment_metric`` loss. The import reads that entry and rebuilds the
record under the same name, through CreateMetric's own checks, as a governed fragment metric written in the import's
one write. The whole file imports, or nothing does.

An Ossie export of a namespace of raw SQL and fragment metrics, imported into an empty namespace, reads there as in
the namespace it came from under ``view=model`` (definedBy, effectiveFrom, ids and revisions are the import's).
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.fragment_contract import FragmentSpec, MetricParameter
from coa_common.governed_model.catalog import Catalog
from coa_metrics import metric_reader, ossie
from coa_metrics.api import create_metric
from coa_metrics.governed_store import NeptuneEnvelopeStore, fragment_definitions
from coa_metrics.neptune_client import MetricDefinition, MetricDialect, MetricNeptuneClient

from . import golden_compat as gc
from . import h2_recorder as h2
from .test_interchange_sql_statement_sources import _write

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

EXPORT = "/namespaces/{namespaceId}/export-metrics?documentFormat=ossie"
WITH_FRAGMENTS = {"fragmentMetrics": "true"}
_IMPORTS_SET = ("definedBy", "effectiveFrom", "metricId", "revision")


def _read() -> dict[str, dict[str, Any]]:
    """Every metric of the namespace as view=model reads it, by name."""
    return {m.name: m.shape for m in metric_reader.read_all(gc.NAMESPACE)}


def _coa(item: dict[str, Any]) -> dict[str, Any]:
    (payload,) = [json.loads(e["data"]) for e in item.get("custom_extensions", []) if e["vendor_name"] == "COA"]
    return dict(payload)


def _exported(
    world: str = "legacy-osi", query: dict[str, str] | None = WITH_FRAGMENTS, mutate: Any = None
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """(the Ossie document, the route's answer, every metric as view=model reads it) in ``world``, after ``mutate``."""
    with h2.built(world), h2._caller(None):
        if mutate is not None:
            mutate()
        answer = h2._send("GET", EXPORT, query=query)
        got = _read()
    assert answer["status"] == 200, answer
    return ossie.load(answer["body"]["content"]), answer["body"], got


def _served(metric: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in metric.items() if k not in _IMPORTS_SET}


def test_a_fragment_metric_exports_as_its_member_count_with_its_record() -> None:
    doc, answer, got = _exported()
    (paid_with,) = [m for m in doc["metrics"] if m["name"] == "paid_with"]
    assert paid_with["expression"]["dialects"] == [
        {"dialect": "ANSI_SQL", "expression": "COUNT(DISTINCT customers.customer_unique_id)"}
    ]
    record = json.loads(_coa(paid_with)["fragmentMetric"])
    assert record["name"] == "paid_with" and record["fragment"] == got["paid_with"]["fragment"]["spec"]
    assert (record["dataSourceId"], record["sourceTable"]) == ("ds-1", "customers")
    assert "customers" in {d["name"] for d in doc["datasets"]}
    assert not [loss for loss in answer["losses"] if loss["object"] == "metric:paid_with"], answer["losses"]


def _imported_into_an_empty_namespace(content: str, **body: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """The import's answer, and every metric as view=model reads it, in an empty namespace with the same sources."""
    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        answer = h2._send("POST", gc.ROUTES["ossie"], {"content": content, **body})
        got = _read()
        envelopes = repr(NeptuneEnvelopeStore([gc.NAMESPACE]).snapshot())
    return {**answer, "envelopes": envelopes}, got


def test_an_ossie_round_trip_rebuilds_every_metric_store_metric() -> None:
    """Raw SQL and fragment metrics alike read as before, from a copy in another namespace."""
    doc, _, before = _exported()
    answer, after = _imported_into_an_empty_namespace(ossie.dump(doc))
    assert answer["status"] == 200, answer
    assert set(after) == set(before)
    for name in before:
        assert _served(after[name]) == _served(before[name]), name


def test_the_import_writes_the_fragment_metric_as_a_governed_fragment_metric_only() -> None:
    doc, _, _ = _exported()
    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        answer = h2._send("POST", gc.ROUTES["ossie"], {"content": ossie.dump(doc)})
        envelopes = [m.name for m in fragment_definitions(gc.NAMESPACE)]
        subjects = h2._legacy_names()
    assert answer["status"] == 200, answer
    assert "paid_with" in envelopes
    assert "paid_with" not in subjects  # a fragment metric has no metric-store subject


def test_a_refused_fragment_record_imports_nothing() -> None:
    """All or nothing: a file whose names are taken (paid_with, and order_count, which the metric store holds) is
    refused for the first one, and leaves the namespace as it was."""
    doc, _, _ = _exported()
    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        h2._import_osi(gc.INPUTS / "osi-1.0-fragments.yaml")  # paid_with already exists here
        before = sorted(h2._legacy_names()), repr(NeptuneEnvelopeStore([gc.NAMESPACE]).snapshot())
        answer = h2._send("POST", gc.ROUTES["ossie"], {"content": ossie.dump(doc)})
        after = sorted(h2._legacy_names()), repr(NeptuneEnvelopeStore([gc.NAMESPACE]).snapshot())
    assert answer["status"] == 400, answer
    assert "already exists" in answer["body"]["message"], answer
    assert after == before


def test_a_plain_ossie_reader_sees_the_unconditioned_count() -> None:
    """The native metric is valid Ossie on its own: the member count on the record's table, no COA needed."""
    doc, _, _ = _exported()
    stripped = {**doc, "custom_extensions": []}
    stripped["metrics"] = [{k: v for k, v in m.items() if k != "custom_extensions"} for m in doc["metrics"]]
    ossie.validate(stripped)


# -- by default the previous release's reader imports the file (reader-first) -------------------------------------


def test_by_default_a_fragment_metric_stays_a_named_loss_and_the_file_has_no_fragment_entry() -> None:
    doc, answer, _ = _exported(query=None)
    assert ("metric:paid_with", "fragment_metric") in {(x["object"], x["reason"]) for x in answer["losses"]}
    assert "paid_with" not in {m["name"] for m in doc["metrics"]}
    assert "fragmentMetric" not in answer["content"]


def test_fragment_metrics_false_is_the_default_export() -> None:
    with h2.built("legacy-osi"), h2._caller(None):
        by_default = h2._send("GET", EXPORT)["body"]
        off = h2._send("GET", EXPORT, query={"fragmentMetrics": "false"})["body"]
    assert off["content"] == by_default["content"] and off["losses"] == by_default["losses"]


# -- a record today's checks refuse, refused or with acceptLosses a loss -----------------------------------------------


def _with_a_time_window_record() -> None:
    """A fragment metric as the previous release could store it: a TIME_WINDOW parameter, refused today."""
    fragment = FragmentSpec(
        member_key="c.customer_unique_id",
        parameters=[MetricParameter(name="window", type="time_window", default="P30D")],
    )
    metric = MetricDefinition(name="recent_customers", description="Customers seen in a window", data_source_id="ds-1",
                              source_table="customers", expression_dialects=[], fragment=fragment,
                              defined_by="coa-demo@example.com")  # fmt: skip
    _write(h2.NS, metric)


def test_a_record_today_s_checks_refuse_is_refused_by_name_or_with_accept_losses_a_named_loss() -> None:
    """With acceptLosses the file imports as it would without that metric: the same count, and none of its parts
    (another vendor's extension on it is not kept either)."""
    doc, _, before = _exported(mutate=_with_a_time_window_record)
    (recent,) = [m for m in doc["metrics"] if m["name"] == "recent_customers"]
    recent["custom_extensions"].append({"vendor_name": "ACME", "data": "{}"})
    without = {**doc, "metrics": [m for m in doc["metrics"] if m["name"] != "recent_customers"]}
    refused, _ = _imported_into_an_empty_namespace(ossie.dump(doc))
    assert refused["status"] == 400 and "metric:recent_customers" in refused["body"]["message"], refused
    lost, after = _imported_into_an_empty_namespace(ossie.dump(doc), acceptLosses=True)
    assert lost["status"] == 200, lost
    (loss,) = [x for x in lost["body"]["losses"] if x["object"] == "metric:recent_customers"]
    assert (loss["path"], loss["reason"]) == ("fragmentMetric", "metric_not_stored"), loss
    assert "TIME_WINDOW" in loss["message"], loss
    assert set(after) == set(before) - {"recent_customers"}
    clean, _ = _imported_into_an_empty_namespace(ossie.dump(without))
    assert lost["body"]["imported"] == clean["body"]["imported"], (lost["body"], clean["body"])
    assert not [c for c in lost["body"]["carried"] if c["object"] == "metric:recent_customers"], lost["body"]
    assert "ACME" not in lost["envelopes"]


def test_a_written_fragment_metric_keeps_another_vendor_s_extension() -> None:
    """Another vendor's item on a fragment metric is carried once the record is written, and exported again."""
    doc, _, _ = _exported()
    (paid_with,) = [m for m in doc["metrics"] if m["name"] == "paid_with"]
    paid_with["custom_extensions"].append({"vendor_name": "ACME", "data": '{"tag": "kept"}'})
    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        answer = h2._send("POST", gc.ROUTES["ossie"], {"content": ossie.dump(doc)})
        again = h2._send("GET", EXPORT, query=WITH_FRAGMENTS)
    assert answer["status"] == 200, answer
    assert {"object": "metric:paid_with", "vendorName": "ACME"} in answer["body"]["carried"]
    (exported,) = [m for m in ossie.load(again["body"]["content"])["metrics"] if m["name"] == "paid_with"]
    assert {"vendor_name": "ACME", "data": '{"tag": "kept"}'} in exported["custom_extensions"]


def test_when_the_records_can_t_be_checked_the_import_is_a_503_and_writes_nothing() -> None:
    doc, _, _ = _exported()
    with patch("coa_metrics.api.metric_records.admit_metric", side_effect=RuntimeError("catalog unavailable")):
        answer, after = _imported_into_an_empty_namespace(ossie.dump(doc))
    assert (answer["status"], answer["body"]) == (
        503,
        {"message": "The records could not be checked; none was imported"},
    ), answer
    assert after == {}
    assert answer["envelopes"] == "(({}, {}), {}, set())"


# -- a fragmentMetric entry holds a fragment record and nothing else ------------------------------------------


def _with_record(doc: dict[str, Any], change: Any) -> str:
    (paid_with,) = [m for m in doc["metrics"] if m["name"] == "paid_with"]
    entry = _coa(paid_with)
    record = json.loads(entry["fragmentMetric"])
    change(record)
    entry["fragmentMetric"] = json.dumps(record, sort_keys=True)
    paid_with["custom_extensions"] = [{"vendor_name": "COA", "data": json.dumps(entry)}]
    return ossie.dump(doc)


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda r: r.pop("fragment"), "is not a fragment record"),
        (lambda r: r.update(bogus=1), "does not declare ['bogus']"),
        (lambda r: r.update(name="paid_by"), "is not the record of 'paid_with'"),
    ],
    ids=["no-fragment", "unknown-member", "another-metric-s-record"],
)
def test_a_fragment_metric_entry_holds_only_a_fragment_record(change: Any, said: str) -> None:
    doc, _, _ = _exported()
    answer, after = _imported_into_an_empty_namespace(_with_record(doc, change))
    assert (answer["status"], answer["body"]["code"]) == (400, "schema_validation"), answer
    assert answer["body"]["message"].startswith("metric:paid_with: ") and said in answer["body"]["message"], answer
    assert after == {}


# -- a fragment record named as a governed metric --------------------------------------------------------------


def _only_paid_with(doc: dict[str, Any]) -> dict[str, Any]:
    """The file cut to the fragment metric paid_with and its dataset."""
    doc["metrics"] = [m for m in doc["metrics"] if m["name"] == "paid_with"]
    doc["datasets"] = [d for d in doc["datasets"] if d["name"] == "customers"]
    doc["relationships"] = []
    model = {k: v for k, v in _coa(doc).items() if k in ("formatVersion", "sources")}
    doc["custom_extensions"] = [{"vendor_name": "COA", "data": json.dumps(model)}]
    return doc


def test_a_caller_whose_grant_hides_objects_imports_a_fragment_metric_once() -> None:
    """The import is first checked on the caller's view, then written: the check writes no fragment metric, so
    the write is not refused as if the file's own metric already existed."""
    doc, _, _ = _exported()
    with h2.built("sql-metrics-mixed"), h2._caller(["order_count", "paid_with"]):
        answer = h2._send("POST", gc.ROUTES["ossie"], {"content": ossie.dump(_only_paid_with(doc))})
        stored = fragment_definitions(gc.NAMESPACE, ["paid_with"])
    assert answer["status"] == 200, answer
    assert [m.fragment is not None for m in stored] == [True]


@pytest.mark.parametrize("allowed", [None, ["order_count"]], ids=["visible", "hidden"])
def test_a_fragment_record_named_as_a_governed_metric_is_refused_as_the_governed_half_refuses_it(
    allowed: list[str] | None,
) -> None:
    """An unrestricted caller sees the duplicate; an ungranted target is refused before the conflict check."""
    doc, _, _ = _exported()
    content = _with_record(_only_paid_with(doc), lambda r: r.update(name="revenue"))
    content = content.replace('"name": "paid_with"', '"name": "revenue"')
    with h2.built("sql-metrics-mixed"), h2._caller(allowed):
        before = repr(NeptuneEnvelopeStore([gc.NAMESPACE]).snapshot()), sorted(h2._legacy_names())
        answer = h2._send("POST", gc.ROUTES["ossie"], {"content": content})
        after = repr(NeptuneEnvelopeStore([gc.NAMESPACE]).snapshot()), sorted(h2._legacy_names())
    expected = (
        (400, {"code": "duplicate_name", "message": "metric 'revenue' already exists"})
        if allowed is None
        else (403, {"message": "Access denied"})
    )
    assert (answer["status"], answer["body"]) == expected, answer
    assert after == before


# -- the fragment metrics are written in the import's one write ------------------------------------------------


def _two_fragment_metrics(doc: dict[str, Any]) -> str:
    (paid_with,) = [m for m in doc["metrics"] if m["name"] == "paid_with"]
    second = json.loads(json.dumps(paid_with))
    entry = _coa(second)
    record = json.loads(entry["fragmentMetric"])
    record["name"] = second["name"] = "paid_with_2"
    entry["fragmentMetric"] = json.dumps(record, sort_keys=True)
    second["custom_extensions"] = [{"vendor_name": "COA", "data": json.dumps(entry)}]
    doc["metrics"].append(second)
    return ossie.dump(doc)


def test_when_the_write_fails_the_import_is_a_503_and_writes_nothing() -> None:
    doc, _, _ = _exported()

    def failing(self: Catalog) -> None:
        if self._depth == 0:
            raise RuntimeError("Neptune unavailable")

    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        with patch.object(Catalog, "_settle", failing):
            answer = h2._send("POST", gc.ROUTES["ossie"], {"content": _two_fragment_metrics(doc)})
        stored = repr(NeptuneEnvelopeStore([gc.NAMESPACE]).snapshot()), h2._legacy_names()
    assert (answer["status"], answer["body"]) == (503, {"message": "the metric catalog is unavailable; retry later"})
    assert stored == ("(({}, {}), {}, set())", [])


def test_a_name_another_writer_took_meanwhile_refuses_the_import_and_writes_nothing() -> None:
    """Admitted, then taken by a metric-store metric before the write: the write is refused, and stores none."""
    doc, _, _ = _exported()
    dialects = [MetricDialect("TRINO", "SELECT 1")]
    taken = MetricDefinition(name="paid_with_2", description="another writer's", data_source_id="ds-1",
                             source_table="customers", expression_dialects=dialects)  # fmt: skip
    settle = Catalog._settle

    def taken_first(self: Catalog) -> None:
        if self._depth == 0:
            MetricNeptuneClient().create_metric(gc.NAMESPACE, taken)
        settle(self)

    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        with patch.object(Catalog, "_settle", taken_first):
            answer = h2._send("POST", gc.ROUTES["ossie"], {"content": _two_fragment_metrics(doc)})
        envelopes = [m.name for m in fragment_definitions(gc.NAMESPACE)]
        kept = MetricNeptuneClient().get_metric(gc.NAMESPACE, "paid_with_2")
    assert answer["status"] == 400 and "paid_with_2" in answer["body"]["message"], answer
    assert envelopes == []
    assert kept is not None and kept.description == "another writer's"


def test_a_record_create_refuses_is_named_with_its_field_in_the_fragment_metric_entry() -> None:
    """The record-file route names the field (metrics[0].fragment.memberKey); Ossie names it in the metric's entry."""
    doc, _, _ = _exported()
    answer, after = _imported_into_an_empty_namespace(_with_record(doc, lambda r: r["fragment"].update(memberKey=5)))
    assert answer["status"] == 400, answer
    assert answer["body"]["message"].startswith("metric:paid_with.fragmentMetric.fragment.memberKey: "), answer
    assert after == {}


def test_each_fragment_metric_written_is_announced_once() -> None:
    """As CreateMetric announces a metric (embedding and event), once the import is written; never on its check."""
    doc, _, _ = _exported()
    with (
        h2.built("sql-metrics-mixed"),
        h2._caller(["order_count", "paid_with"]),
        patch.object(create_metric, "publish", return_value=[]) as published,
    ):
        answer = h2._send("POST", gc.ROUTES["ossie"], {"content": ossie.dump(_only_paid_with(doc))})
    assert answer["status"] == 200, answer
    assert [[m.name for m in call.args[1]] for call in published.call_args_list] == [["paid_with"]]


class _Cancelled(BaseException):
    """What a cancelled or timed-out invocation raises: not an Exception."""


def test_a_cancelled_write_stores_nothing_and_is_raised() -> None:
    doc, _, _ = _exported()
    settle = Catalog._settle

    def cancelled(self: Catalog) -> None:
        if self._depth == 0:
            raise _Cancelled
        settle(self)

    with gc.local_store(), patch.object(gc._Sources, "items", h2.SOURCES), h2._caller(None):
        with patch.object(Catalog, "_settle", cancelled), pytest.raises(_Cancelled):
            h2._send("POST", gc.ROUTES["ossie"], {"content": _two_fragment_metrics(doc)})
        left = h2._legacy_names(), [m.name for m in fragment_definitions(gc.NAMESPACE)]
    assert left == ([], [])
