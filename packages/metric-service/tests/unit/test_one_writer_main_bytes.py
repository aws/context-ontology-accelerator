# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The one writer's review-3 defects, each through the real handler and the real MetricWriter on a local store.

- A raw SQL write never fails on a source the governed mapping can't represent: it is written as main wrote it.
- Writes of different metrics never conflict; the same metric still does.
- An empty ``unit``, ``returnType`` or ``defaultTimeGrain`` is absent, as main writes it.
- A name any stored envelope holds is refused, readable or not.
- An edit of a metric deleted meanwhile is 404, never a create.
- ``view=model`` withholds a graph aggregate's field under ``viewOntology``, and skips a subject without SQL.

Main's projection bytes are main's own ``_build_triples``, reproduced in ``_mains_triples``, compared
as full RDF terms (datatype and language included).
"""

from __future__ import annotations

import copy
import dataclasses
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_authorization.schema_visibility import SchemaVisibility
from coa_common.governed_model.sources import Source
from coa_metrics import governed_store, metric_reader
from coa_metrics import neptune_client as nc
from coa_metrics.api import create_metric, import_osi, update_metric
from coa_metrics.api import metric_writer as metric_writer_module
from coa_metrics.api.metric_writer import MetricWriter
from coa_metrics.governed_store import NeptuneEnvelopeStore
from coa_metrics.neptune_client import MetricAiContext, MetricDefinition, MetricDialect, MetricNeptuneClient
from coa_serve.clients.sources_registry import SourceRegistryUnavailableError
from structlog.testing import capture_logs

from . import golden_compat as gc
from . import h2_recorder as h2

pytestmark = pytest.mark.unit

NS = gc.NAMESPACE
SOURCE = gc.SQL_SOURCE["sourceId"]
CONCEPT = "https://example.test/onto#Order"
RAW: dict[str, Any] = {
    "name": "orders_total",
    "label": "Orders (total)",
    "description": 'Every "order"\nline',
    "dataSourceId": SOURCE,
    "sourceTable": "orders",
    "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT COUNT(*) FROM orders"}]},
    "unit": "orders",
    "returnType": "integer",
    "defaultTimeGrain": "MONTH",
    "aiContext": {"synonyms": ["order count"], "instructions": "Completed only.", "examples": ["orders last week"]},
    "ontologyConcepts": [CONCEPT],
}
UNMAPPED = {
    "jdbc-sqlserver": {"sourceSubType": "JDBC_DATABASE", "queryEngine": "JDBC", "engine": "SQLSERVER"},
    "jdbc-oracle": {"sourceSubType": "JDBC_DATABASE", "queryEngine": "JDBC", "engine": "ORACLE"},
    "s3": {"sourceSubType": "S3"},
    "custom-connector-on-jdbc": {"sourceSubType": "CUSTOM_CONNECTOR", "queryEngine": "JDBC"},
    "databricks-on-jdbc": {"sourceSubType": "DATABRICKS_SQL_WAREHOUSE", "queryEngine": "JDBC"},
    "custom-connector-on-redshift": {"sourceSubType": "CUSTOM_CONNECTOR", "queryEngine": "REDSHIFT"},
    "databricks-on-redshift": {"sourceSubType": "DATABRICKS_SQL_WAREHOUSE", "queryEngine": "REDSHIFT"},
    "max-rows-out-of-range": {"sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA", "maxRows": 10**9},
}


def _record(source_id: str, shape: dict[str, Any]) -> dict[str, Any]:
    item = {"sourceId": source_id, "status": "APPROVED", **{k: v for k, v in shape.items() if k != "engine"}}
    configuration = {k: shape[k] for k in ("engine", "maxRows") if k in shape}
    item.pop("maxRows", None)
    return {**item, **({"configuration": json.dumps(configuration)} if configuration else {})}


@pytest.fixture
def world() -> Iterator[dict[str, Any]]:
    """A fresh local store and registry; the test may add sources to the returned registry items."""
    items = dict(h2.SOURCES)
    quiet = {"_get_opensearch": MagicMock(), "_get_eventbridge": MagicMock()}
    with (
        gc.local_store(),
        patch.object(gc._Sources, "items", items),
        h2._caller(None),
        patch.multiple(create_metric, **quiet),
        patch.multiple(update_metric, **quiet),
        patch.object(MetricNeptuneClient, "resolve_class_uris", lambda self, ns, concepts: list(concepts)),
    ):
        yield items


# -- main's bytes -----------------------------------------------------------------------------------------


def _esc(s: str) -> str:
    """Main's SPARQL string escaping (neptune_client._esc on main)."""
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")


def _mains_triples(namespace: str, metric: MetricDefinition) -> list[str]:
    """Main's ``MetricNeptuneClient._build_triples``, line for line."""
    iri, uri = nc._iri, nc._metric_uri(namespace, metric.name)
    vocab = nc.COA_VOCAB
    triples = [
        f"{iri(uri)} {iri(nc.RDF + 'type')} {iri(nc.OWL + 'Class')} .",
        f"{iri(uri)} {iri(nc.RDFS + 'subClassOf')} {iri(vocab + 'GovernedMetric')} .",
        f'{iri(uri)} {iri(nc.RDFS + "label")} "{_esc(metric.name)}" .',
        f'{iri(uri)} {iri(nc.RDFS + "comment")} "{_esc(metric.description)}" .',
        f'{iri(uri)} {iri(vocab + "dataSourceId")} "{_esc(metric.data_source_id)}" .',
        f'{iri(uri)} {iri(vocab + "sourceTable")} "{_esc(metric.source_table)}" .',
    ]
    if metric.label:
        triples.append(f'{iri(uri)} {iri(vocab + "displayLabel")} "{_esc(metric.label)}" .')
    dialects = json.dumps([{"dialect": d.dialect, "expression": d.expression} for d in metric.expression_dialects])
    triples.append(f'{iri(uri)} {iri(vocab + "expressionDialects")} "{_esc(dialects)}" .')
    for member, value in (
        ("defaultTimeGrain", metric.default_time_grain),
        ("unit", metric.unit),
        ("returnType", metric.return_type),
        ("definedBy", metric.defined_by),
    ):
        if value:
            triples.append(f'{iri(uri)} {iri(vocab + member)} "{_esc(value)}" .')
    if metric.effective_from:
        triples.append(
            f'{iri(uri)} {iri(vocab + "effectiveFrom")} "{_esc(metric.effective_from)}"^^{iri(nc.XSD + "date")} .'
        )
    if metric.ai_context:
        ai = {
            "synonyms": metric.ai_context.synonyms,
            "instructions": metric.ai_context.instructions,
            "examples": metric.ai_context.examples,
        }
        triples.append(f'{iri(uri)} {iri(vocab + "aiContext")} "{_esc(json.dumps(ai))}" .')
    for concept in metric.ontology_concepts:
        if concept and concept.startswith(("http://", "https://", "urn:")):
            triples.append(f"{iri(uri)} {iri(vocab + 'governedMetricFor')} {iri(concept)} .")
    return triples


def _terms(name: str) -> list[tuple[str, ...]]:
    """The metric-store subject ``name`` as full terms: predicate, kind, value, datatype and language."""
    rows = NeptuneEnvelopeStore([NS]).main_subject(NS, name)
    return sorted(
        (r["p"]["value"], r["o"]["type"], r["o"]["value"], r["o"].get("datatype", ""), r["o"].get("xml:lang", ""))
        for r in rows
    )


def _mains_subject(metric: MetricDefinition) -> list[tuple[str, ...]]:
    """What main's CreateMetric stores for ``metric``, read back the same way, on a store of its own."""
    with gc.local_store():
        graph = nc._iri(nc._named_graph(NS))
        nc._sparql_update(f"INSERT DATA {{ GRAPH {graph} {{ {' '.join(_mains_triples(NS, metric))} }} }}")
        return _terms(metric.name)


def _main_definition(body: dict[str, Any], effective_from: str, **changes: Any) -> MetricDefinition:
    ai = body.get("aiContext")
    return dataclasses.replace(_definition(body, effective_from, ai), **changes)


def _definition(body: dict[str, Any], effective_from: str, ai: dict[str, Any] | None) -> MetricDefinition:
    return MetricDefinition(
        name=body["name"],
        description=body["description"],
        expression_dialects=[MetricDialect(**d) for d in body["expression"]["dialects"]],
        data_source_id=body["dataSourceId"],
        source_table=body["sourceTable"],
        default_time_grain=body.get("defaultTimeGrain"),
        unit=body.get("unit"),
        return_type=body.get("returnType"),
        ai_context=MetricAiContext(**ai) if ai else None,
        ontology_concepts=list(body.get("ontologyConcepts", [])),
        defined_by=gc.PRINCIPAL,
        effective_from=effective_from,
        label=body.get("label"),
    )


def _envelopes() -> dict[str, dict[str, Any]]:
    store = NeptuneEnvelopeStore([NS])
    out = {}
    for key in store.keys(NS, "metric"):
        stored = store.get((NS, "metric", key))
        out[stored.document["name"]] = {"key": key, "revision": stored.revision, **stored.document}
    return out


def _effective_from(name: str) -> str:
    served = MetricNeptuneClient().get_metric(NS, name)
    assert served is not None and served.effective_from
    return served.effective_from


def test_the_projection_is_main_s_create_term_for_term(world: dict[str, Any]) -> None:
    created = h2._send("POST", h2.METRICS, RAW)
    assert created["status"] == 201, created
    assert "sqlStatement" in _envelopes()["orders_total"]["measure"]
    assert _terms("orders_total") == _mains_subject(_main_definition(RAW, _effective_from("orders_total")))


# -- (1) sources the governed mapping can't represent ------------------------------------------------------


@pytest.mark.parametrize("case", sorted(UNMAPPED))
def test_a_raw_sql_metric_on_an_unmapped_source_is_written_as_main_wrote_it(world: dict[str, Any], case: str) -> None:
    world["s-unmapped"] = _record("s-unmapped", UNMAPPED[case])
    body = {**RAW, "dataSourceId": "s-unmapped"}
    with capture_logs() as logs:
        created = h2._send("POST", h2.METRICS, body)
    assert created["status"] == 201, created
    assert _envelopes() == {}
    assert any(e["event"] == "adoption_refused" and "code" in e and "name" not in e for e in logs), logs
    since = _effective_from("orders_total")
    assert _terms("orders_total") == _mains_subject(_main_definition(body, since))
    edited = {**{k: v for k, v in body.items() if k != "name"}, "description": "Edited"}
    updated = h2._send("PUT", h2.METRIC, edited, name="orders_total")
    assert updated["status"] == 200, updated
    assert _envelopes() == {}
    assert _terms("orders_total") == _mains_subject(_main_definition(body, since, description="Edited"))


def test_an_unmapped_source_elsewhere_in_the_namespace_never_fails_a_write(world: dict[str, Any]) -> None:
    world["s-unmapped"] = _record("s-unmapped", UNMAPPED["jdbc-sqlserver"])
    catalog = MetricWriter(NS).catalog
    catalog.register_source(NS, Source("s-unmapped", "sql", "TRINO"))  # an earlier build's dataset
    catalog.create_dataset(
        NS,
        {"name": "far", "source": {"dataSourceId": "s-unmapped", "table": "far"}, "primaryKey": ["id"],
         "fields": [{"name": "id", "datatype": "string"}]},
    )  # fmt: skip
    created = h2._send("POST", h2.METRICS, RAW)
    assert created["status"] == 201, created
    assert "orders_total" in _envelopes()


def test_a_registry_that_does_not_answer_is_503_on_update(world: dict[str, Any]) -> None:
    MetricNeptuneClient().create_metric(NS, _main_definition(RAW, "2026-01-15"))
    with patch.object(MetricWriter, "_register", side_effect=RuntimeError("registry timed out")):
        answer = h2._send("PUT", h2.METRIC, {k: v for k, v in RAW.items() if k != "name"}, name="orders_total")
    assert answer["status"] == 503, answer


# -- (2) concurrent writes ----------------------------------------------------------------------------------


def _writers(*writers: MetricWriter) -> Any:
    return patch.object(create_metric, "_writer", side_effect=list(writers))


def test_concurrent_creates_of_different_metrics_both_succeed(world: dict[str, Any]) -> None:
    first, second = MetricWriter(NS), MetricWriter(NS)  # both read the namespace before either writes
    with _writers(first, second):
        one = h2._send("POST", h2.METRICS, RAW)
        two = h2._send("POST", h2.METRICS, {**RAW, "name": "orders_again"})
    assert (one["status"], two["status"]) == (201, 201), (one, two)
    assert {"orders_total", "orders_again"} <= set(_envelopes())


def test_concurrent_creates_of_one_name_answer_one_409(world: dict[str, Any]) -> None:
    first, second = MetricWriter(NS), MetricWriter(NS)
    with _writers(first, second), patch.object(create_metric, "_get_neptune") as client:
        client.return_value.get_metric.return_value = None  # the second read before the first wrote
        one = h2._send("POST", h2.METRICS, RAW)
        two = h2._send("POST", h2.METRICS, RAW)
    assert (one["status"], two["status"]) == (201, 409), (one, two)
    assert [n for n in _envelopes() if n == "orders_total"] == ["orders_total"]


def test_concurrent_updates_of_one_metric_answer_one_409(world: dict[str, Any]) -> None:
    assert h2._send("POST", h2.METRICS, RAW)["status"] == 201
    first, second = MetricWriter(NS), MetricWriter(NS)
    body = {k: v for k, v in RAW.items() if k != "name"}
    with patch.object(update_metric, "_writer", side_effect=[first, second]):
        one = h2._send("PUT", h2.METRIC, {**body, "description": "one"}, name="orders_total")
        two = h2._send("PUT", h2.METRIC, {**body, "description": "two"}, name="orders_total")
    assert (one["status"], two["status"]) == (200, 409), (one, two)
    assert _envelopes()["orders_total"]["description"] == "one"


def test_a_sync_osi_import_beside_a_concurrent_create_writes_its_metric(world: dict[str, Any]) -> None:
    stale = MetricWriter(NS)
    assert h2._send("POST", h2.METRICS, RAW)["status"] == 201
    text = (h2.EXAMPLES / "sample-osi-import.yaml").read_text()
    with patch.object(import_osi, "_writer", return_value=stale):
        answer = h2._send("POST", gc.ROUTES["osi"], {"content": text})
    assert answer["status"] == 200, answer
    assert answer["body"]["metricsCreated"] >= 1, answer
    assert not [w for w in answer["body"].get("warnings", []) if "write failed" in w], answer


# -- (3) empty optional members -----------------------------------------------------------------------------


@pytest.mark.parametrize("member", ["unit", "returnType"])
def test_an_empty_member_is_absent_as_main_writes_it(world: dict[str, Any], member: str) -> None:
    body = {**RAW, member: ""}
    created = h2._send("POST", h2.METRICS, body)
    assert created["status"] == 201, created
    assert member not in _envelopes()["orders_total"]
    assert _terms("orders_total") == _mains_subject(_main_definition(body, _effective_from("orders_total")))


# -- (4) one name per namespace, readable or not -------------------------------------------------------------

FRAGMENT = {
    "name": "affinity_to",
    "description": "Members with an affinity to a topic",
    "dataSourceId": "ds-1",
    "sourceTable": "members",
    "fragment": {
        "memberKey": "m.id",
        "filters": [{"column": "m.topic_id", "op": "EQ", "param": "topic"}],
        "parameters": [{"name": "topic", "type": "ENTITY"}],
    },
}


def test_a_name_an_unreadable_envelope_holds_is_refused(world: dict[str, Any]) -> None:
    assert h2._send("POST", h2.METRICS, FRAGMENT)["status"] == 201
    del world["ds-1"]  # its source is deleted: the envelope no longer reads
    again = h2._send("POST", h2.METRICS, {**FRAGMENT, "dataSourceId": "ds-warehouse-prod"})
    assert again["status"] == 409, again
    assert [n for n in _envelopes() if n == "affinity_to"] == ["affinity_to"]


def test_the_flush_refuses_a_name_another_writer_gave_an_envelope_meanwhile(world: dict[str, Any]) -> None:
    stale = MetricWriter(NS)
    assert h2._send("POST", h2.METRICS, FRAGMENT)["status"] == 201
    with pytest.raises(governed_store.ModelError) as refused:
        stale.create(
            MetricDefinition(**{**vars(MetricWriter(NS).definition("affinity_to")), "description": "again"}), "P"
        )
    assert refused.value.code == "duplicate_name"


# -- (6) an edit never resurrects a deleted metric -----------------------------------------------------------


def _deleted_after_the_read() -> Any:
    real = MetricWriter.stored

    def read_then_main_deletes(self: MetricWriter, name: str) -> Any:
        found = real(self, name)
        MetricNeptuneClient().delete_metric(NS, name)
        return found

    return patch.object(MetricWriter, "stored", read_then_main_deletes)


@pytest.mark.parametrize(
    "dialects",
    [RAW["expression"]["dialects"], [*RAW["expression"]["dialects"], *RAW["expression"]["dialects"]]],
    ids=["governed-form", "old-form"],
)
def test_an_edit_of_a_metric_main_deleted_meanwhile_is_404(world: dict[str, Any], dialects: list[Any]) -> None:
    MetricNeptuneClient().create_metric(NS, _main_definition(RAW, "2026-01-15"))
    body = {**{k: v for k, v in RAW.items() if k != "name"}, "expression": {"dialects": dialects}}
    with _deleted_after_the_read():
        answer = h2._send("PUT", h2.METRIC, body, name="orders_total")
    assert answer["status"] == 404, answer
    assert _envelopes() == {} and _terms("orders_total") == []


def test_an_old_form_edit_never_overwrites_a_concurrent_main_update(world: dict[str, Any]) -> None:
    MetricNeptuneClient().create_metric(NS, _main_definition(RAW, "2026-01-15"))
    real = MetricWriter.stored

    def read_then_main_writes(self: MetricWriter, name: str) -> Any:
        found = real(self, name)
        MetricNeptuneClient().update_metric(NS, name, _main_definition(RAW, "2026-01-15", description="Main's"))
        return found

    dialects = [*RAW["expression"]["dialects"], *RAW["expression"]["dialects"]]
    body = {**{k: v for k, v in RAW.items() if k != "name"}, "expression": {"dialects": dialects}}
    with patch.object(MetricWriter, "stored", read_then_main_writes):
        answer = h2._send("PUT", h2.METRIC, body, name="orders_total")
    assert answer["status"] == 409, answer
    served = MetricNeptuneClient().get_metric(NS, "orders_total")
    assert served is not None and served.description == "Main's"


# -- (7), (8) view=model ---------------------------------------------------------------------------------------

GRAPH_AGGREGATE = {
    "metricId": "01J00000000000000000000AGG",
    "name": "households",
    "kind": "aggregate",
    "aggregate": {"dataset": "household", "measure": {"agg": "COUNT", "field": "household.id"}},
}


@pytest.mark.parametrize(
    ("graph", "source", "ontology", "shown"),
    [(True, True, False, False), (True, False, True, True), (False, False, True, False), (False, True, False, True)],
)
def test_an_aggregate_s_field_is_withheld_under_the_schema_it_names(
    graph: bool, source: bool, ontology: bool, shown: bool
) -> None:
    out = metric_reader.withhold(copy.deepcopy(GRAPH_AGGREGATE), SchemaVisibility(source, ontology), graph)
    assert ("field" in out["aggregate"]["measure"]) is shown
    assert out["aggregate"]["measure"]["agg"] == "COUNT"


def test_a_subject_with_no_sql_is_left_out_of_view_model(world: dict[str, Any]) -> None:
    assert h2._send("POST", h2.METRICS, RAW)["status"] == 201
    leftover = MetricDefinition(
        name="dev_fragment", description="", expression_dialects=[], data_source_id="ds-1", source_table="t"
    )
    graph = nc._iri(nc._named_graph(NS))
    triples = MetricNeptuneClient()._build_triples(NS, leftover)
    nc._sparql_update(f"INSERT DATA {{ GRAPH {graph} {{ {' '.join(triples)} }} }}")
    listed = h2._send("GET", h2.METRICS, query={"view": "models"})
    assert listed["status"] == 200, listed
    names = {m["name"] for m in listed["body"]["models"]}
    assert "orders_total" in names and "dev_fragment" not in names


# -- re-review: M1, M2, m1-m5 ------------------------------------------------------------------------------------

_BODY = {k: v for k, v in RAW.items() if k != "name"}


def test_a_governed_metric_moved_to_an_unmapped_source_stays_governed(world: dict[str, Any]) -> None:
    assert h2._send("POST", h2.METRICS, RAW)["status"] == 201
    since = _effective_from("orders_total")
    world["s-s3"] = _record("s-s3", UNMAPPED["s3"])
    moved = h2._send("PUT", h2.METRIC, {**_BODY, "dataSourceId": "s-s3"}, name="orders_total")
    assert moved["status"] == 200, moved
    assert _envelopes()["orders_total"]["measure"]["sqlStatement"]["dataSourceId"] == "s-s3"
    expected = _main_definition({**RAW, "dataSourceId": "s-s3"}, since)
    assert _terms("orders_total") == _mains_subject(expected)


def test_an_edit_after_the_source_record_becomes_unmapped_is_200(world: dict[str, Any]) -> None:
    world["s-x"] = _record("s-x", {"sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"})
    assert h2._send("POST", h2.METRICS, {**RAW, "dataSourceId": "s-x"})["status"] == 201
    since = _effective_from("orders_total")
    world["s-x"] = _record("s-x", UNMAPPED["jdbc-sqlserver"])
    edited = h2._send("PUT", h2.METRIC, {**_BODY, "dataSourceId": "s-x", "description": "Edited"}, name="orders_total")
    assert edited["status"] == 200, edited
    assert _envelopes()["orders_total"]["description"] == "Edited"
    expected = _main_definition({**RAW, "dataSourceId": "s-x"}, since, description="Edited")
    assert _terms("orders_total") == _mains_subject(expected)


def test_a_governed_metric_edited_to_repeat_a_dialect_is_refused_saying_so(world: dict[str, Any]) -> None:
    assert h2._send("POST", h2.METRICS, RAW)["status"] == 201
    dialects = [*RAW["expression"]["dialects"], *RAW["expression"]["dialects"]]
    refused = h2._send("PUT", h2.METRIC, {**_BODY, "expression": {"dialects": dialects}}, name="orders_total")
    assert refused["status"] == 400 and "each dialect once" in refused["body"]["message"], refused


def test_a_concurrent_modification_exception_is_sent_again(world: dict[str, Any]) -> None:
    real, refused = nc._sparql_update, []

    def once(update: str) -> None:
        if not refused:
            refused.append(update)
            raise RuntimeError('{"code": "ConcurrentModificationException", "detailedMessage": "retry"}')
        real(update)

    with patch.object(nc, "_sparql_update", once):
        created = h2._send("POST", h2.METRICS, RAW)
    assert created["status"] == 201, created
    assert refused and "orders_total" in _envelopes()


def test_a_post_commit_read_that_fails_answers_the_write_s_success(world: dict[str, Any]) -> None:
    writer = MetricWriter(NS)  # loads before the read starts failing
    with (
        patch.object(create_metric, "_writer", return_value=writer),
        patch.object(NeptuneEnvelopeStore, "_read_catalog_revision", side_effect=RuntimeError("Neptune timed out")),
    ):
        created = h2._send("POST", h2.METRICS, RAW)
    assert created["status"] == 201, created
    assert "orders_total" in _envelopes()


def test_a_registry_that_does_not_answer_is_503_on_create(world: dict[str, Any]) -> None:
    """The writer registers the sources the namespace's metrics name when it is built: the registry is read there."""
    assert h2._send("POST", h2.METRICS, {**RAW, "name": "first"})["status"] == 201
    with patch.object(
        metric_writer_module.governed_deletes, "_lookup", side_effect=SourceRegistryUnavailableError("down")
    ):
        answer = h2._send("POST", h2.METRICS, RAW)
    assert answer["status"] == 503, answer
    assert "orders_total" not in _envelopes() and _terms("orders_total") == []


def test_an_old_form_edit_main_rewrites_right_after_still_answers_its_success(world: dict[str, Any]) -> None:
    MetricNeptuneClient().create_metric(NS, _main_definition(RAW, "2026-01-15"))
    real = governed_store._update_retrying

    def then_main_writes(update: str) -> None:
        real(update)
        MetricNeptuneClient().update_metric(NS, "orders_total", _main_definition(RAW, "2026-01-15", unit="Main's"))

    dialects = [*RAW["expression"]["dialects"], *RAW["expression"]["dialects"]]
    with patch.object(governed_store, "_update_retrying", then_main_writes):
        answer = h2._send("PUT", h2.METRIC, {**_BODY, "expression": {"dialects": dialects}}, name="orders_total")
    assert answer["status"] == 200, answer


def test_an_old_form_edit_whose_evidence_is_not_released_still_answers_its_success(world: dict[str, Any]) -> None:
    MetricNeptuneClient().create_metric(NS, _main_definition(RAW, "2026-01-15"))
    real = nc._sparql_update

    def evidence_stays(update: str) -> None:
        if update.startswith("DELETE DATA") and ":metricWrite:" in update:
            raise RuntimeError("Neptune timed out")
        real(update)

    dialects = [*RAW["expression"]["dialects"], *RAW["expression"]["dialects"]]
    with patch.object(nc, "_sparql_update", evidence_stays):
        answer = h2._send("PUT", h2.METRIC, {**_BODY, "expression": {"dialects": dialects}}, name="orders_total")
    assert answer["status"] == 200, answer
    served = MetricNeptuneClient().get_metric(NS, "orders_total")
    assert served is not None and len(served.expression_dialects) == 2


def test_a_graph_aggregate_is_read_as_one(world: dict[str, Any]) -> None:
    """The graph-dataset wiring: an aggregate over a graph dataset reads with ``graph`` set, a SQL one without."""
    store = NeptuneEnvelopeStore([NS])
    graph_dataset = {"name": "household", "source": {"dataSourceId": "g", "graphClass": "https://example.test/H"}}
    sql_dataset = {"name": "orders", "source": {"dataSourceId": "s", "table": "orders"}}
    for key, document in (("household", graph_dataset), ("orders", sql_dataset)):
        store.put((NS, "dataset", key), document, 1, {})
    for key, dataset in (("01J0000000000000000000GRPH", "household"), ("01J00000000000000000000SQL", "orders")):
        measure = {"agg": "COUNT", "field": f"{dataset}.id"}
        store.put((NS, "metric", key), {"name": f"{dataset}_count", "dataset": dataset, "measure": measure}, 1, {})
    store.flush()
    read = {m.name: m.graph for m in metric_reader.read_all(NS)}
    assert read == {"household_count": True, "orders_count": False}


def test_a_name_another_envelope_holds_is_refused_before_any_update_is_sent(world: dict[str, Any]) -> None:
    store = NeptuneEnvelopeStore([NS])
    document = {"name": "taken", "measure": {"fragment": {"spec": {"member_key": "m.id"}, "sourceTable": "t",
                                                          "dataSourceId": "ds-1"}}}  # fmt: skip
    store.put((NS, "metric", "01J0000000000000000000ONE1"), document, 1, {})
    store.flush()
    sent = []
    again = NeptuneEnvelopeStore([NS])
    again.put((NS, "metric", "01J0000000000000000000TWO2"), document, 1, {})
    with patch.object(nc, "_sparql_update", side_effect=sent.append), pytest.raises(governed_store.ModelError) as err:
        again.flush()
    assert err.value.code == "duplicate_name" and sent == []


def test_a_writer_within_an_import_never_writes_the_old_form(world: dict[str, Any]) -> None:
    catalog = MetricWriter(NS).catalog
    repeated = _main_definition(
        {**RAW, "expression": {"dialects": [*RAW["expression"]["dialects"], *RAW["expression"]["dialects"]]}},
        "2026-01-15",
    )
    with pytest.raises(governed_store.ModelError) as err:
        MetricWriter.within(catalog, NS).create(repeated, "importer")
    assert err.value.code == "unsupported_kind"
    assert _terms("orders_total") == [] and _envelopes() == {}
