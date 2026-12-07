# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every metric of a namespace, of every kind, in one shape: ``Metric``, the ``models`` member of a /metrics read.

Two stores hold metrics. A governed envelope is the record of every metric this release writes. A raw SQL metric also
has its metric-store subject, the projection main's readers read; main's own raw SQL metrics that were never adopted
have that subject only, and read here under their derived id (``governed_store.metric_store_id``). A raw SQL metric's
body is read from its subject, so ``Metric`` and main's shape show the same statement; an envelope whose subject
is gone (main deleted it after a rollback) is gone too. A name held by both a subject and an envelope of another kind
reads as the subject, as the metric view serves it.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import structlog
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.metrics import (
    AggMeasure,
    FragmentMeasure,
    Metric,
    SparqlStatementMeasure,
    SqlStatementMeasure,
    decode_metric,
)
from coa_common.governed_model.refusals import ModelError

from coa_metrics.api.fragment_mapping import fragment_to_dict
from coa_metrics.api.schema_visibility import SchemaVisibility
from coa_metrics.data_grant import DataGrant, definition_readable
from coa_metrics.governed_store import NeptuneEnvelopeStore, metric_store_id
from coa_metrics.metric_grant import MetricGrant
from coa_metrics.neptune_client import MetricDefinition, MetricNeptuneClient

logger = structlog.get_logger(__name__)

RAW, FRAGMENT, AGGREGATE = "raw", "fragment", "aggregate"
_METADATA = (
    "label",
    "description",
    "unit",
    "returnType",
    "defaultTimeGrain",
    "aiContext",
    "ontologyConcepts",
    "definedBy",
    "effectiveFrom",
)


class ViewError(ValueError):
    """A ``view`` query parameter other than ``metrics``, ``models`` or the alias ``model``."""


class View(StrEnum):
    """Which members a /metrics read answers, and which kinds a read or delete reaches."""

    BOTH = "both"
    """No ``view``: ``metrics`` (raw SQL, ``MetricDefinition``) and ``models`` (every kind); every kind is reached."""
    METRICS = "metrics"
    """v0.3.11: ``metrics`` only; a metric of another kind is not found."""
    MODELS = "models"
    """``models`` only; every kind is reached."""

    @property
    def metrics(self) -> bool:
        """Whether the answer carries main's ``metrics`` (or ``metric``) member."""
        return self is not View.MODELS

    @property
    def models(self) -> bool:
        """Whether the answer carries ``models`` (or ``model``), and a read or delete reaches every kind."""
        return self is not View.METRICS


_REQUESTED = {"metrics": View.METRICS, "models": View.MODELS, "model": View.MODELS}
"""The values a request may send; ``model``, the pre-release value, is an alias of ``models``."""


def parse_view(view: Any) -> View:
    """The request's view; absent is both members.

    Raises:
        ViewError: any other value.
    """
    if view is None:
        return View.BOTH
    if not isinstance(view, str) or view not in _REQUESTED:
        raise ViewError("view must be 'metrics' or 'models'")
    return _REQUESTED[view]


@dataclass(frozen=True)
class ReadMetric:
    """One metric as ``Metric`` (the whole shape, before schema visibility), with what filters match on."""

    metric_id: str
    name: str
    shape: dict[str, Any]
    graph: bool = False
    """Whether the body is an aggregate over a graph dataset: its field names the ontology, not a table."""
    definition: MetricDefinition | None = None
    """A raw SQL metric's metric-store subject, which main's ``MetricDefinition`` member reads; None for other kinds."""

    def matches(self, data_source_id: str | None, source_table: str | None, name_prefix: str | None = None) -> bool:
        """Whether every filter given holds; an aggregate metric has no source or table of its own to match."""
        if not data_source_id and not source_table:
            return not name_prefix or self.name.startswith(name_prefix)
        body: dict[str, Any] = next((self.shape[k] for k in ("sql", "fragment", "sparql") if k in self.shape), {})
        return (
            (not data_source_id or body.get("dataSourceId") == data_source_id)
            and (not source_table or body.get("sourceTable") == source_table)
            and (not name_prefix or self.name.startswith(name_prefix))
        )


def main_shape(metric: MetricDefinition) -> dict[str, Any]:
    """A raw SQL or fragment metric in main's shape, ``MetricDefinition`` (camelCase keys)."""
    # Main's key order (create_metric._metric_to_dict on main), so a raw SQL metric answers in main's bytes.
    result: dict[str, Any] = {"name": metric.name, "description": metric.description}
    if metric.expression_dialects:  # a fragment metric has none: its body is its fragment, read as ``Metric``
        result["expression"] = {
            "dialects": [{"dialect": d.dialect, "expression": d.expression} for d in metric.expression_dialects]
        }
    result["dataSourceId"] = metric.data_source_id
    result["sourceTable"] = metric.source_table
    if metric.label:
        result["label"] = metric.label
    if metric.default_time_grain:
        result["defaultTimeGrain"] = metric.default_time_grain
    if metric.unit:
        result["unit"] = metric.unit
    if metric.return_type:
        result["returnType"] = metric.return_type
    if metric.ai_context:
        result["aiContext"] = {
            "synonyms": metric.ai_context.synonyms,
            "instructions": metric.ai_context.instructions,
            "examples": metric.ai_context.examples,
        }
    if metric.ontology_concepts:
        result["ontologyConcepts"] = metric.ontology_concepts
    if metric.defined_by:
        result["definedBy"] = metric.defined_by
    if metric.effective_from:
        result["effectiveFrom"] = metric.effective_from
    return result


def _from_subject(metric: MetricDefinition, metric_id: str, revision: int) -> ReadMetric:
    main = main_shape(metric)
    shape = {"metricId": metric_id, "name": metric.name, "kind": RAW, "revision": revision}
    shape.update({k: main[k] for k in _METADATA if k in main})
    shape["sql"] = {k: main[k] for k in ("expression", "dataSourceId", "sourceTable")}
    return ReadMetric(metric_id, metric.name, shape, definition=metric)


def _body(metric: Metric) -> tuple[str, str, dict[str, Any]]:
    measure = metric.measure
    if isinstance(measure, FragmentMeasure):
        spec = fragment_to_dict(FragmentSpec.from_dict(dict(measure.spec)))
        return (
            FRAGMENT,
            "fragment",
            {"spec": spec, "dataSourceId": measure.data_source_id, "sourceTable": measure.source_table},
        )
    if isinstance(measure, SparqlStatementMeasure):
        return RAW, "sparql", {"query": measure.query, "dataSourceId": measure.data_source_id}
    if not isinstance(measure, AggMeasure):  # a SQL statement reads from its subject, never from here
        raise TypeError(f"metric {metric.name!r} reads from its metric-store subject")
    body: dict[str, Any] = {"dataset": metric.dataset, "measure": {"agg": measure.agg, "field": measure.field}}
    if metric.filters:
        body["filters"] = [
            {"segment": f.segment_id, "values": {n: str(v) for n, v in f.values.items()}} for f in metric.filters
        ]
    if metric.allowed_dimensions:
        body["allowedDimensions"] = list(metric.allowed_dimensions)
    return AGGREGATE, "aggregate", body


def _from_envelope(metric: Metric, *, graph: bool = False) -> ReadMetric:
    kind, member, body = _body(metric)
    shape: dict[str, Any] = {
        "metricId": metric.metric_id,
        "name": metric.name,
        "kind": kind,
        "revision": metric.revision,
    }
    optional = {
        "label": metric.label,
        "description": metric.description,
        "unit": metric.unit,
        "returnType": metric.return_type,
        "defaultTimeGrain": metric.default_time_grain,
        "ontologyConcepts": list(metric.ontology_concepts) or None,
        "definedBy": metric.defined_by or None,
        "effectiveFrom": metric.effective_from,
    }
    shape.update({k: v for k, v in optional.items() if v is not None})
    if metric.ai_context is not None:
        ai = metric.ai_context
        shape["aiContext"] = {
            "synonyms": list(ai.synonyms),
            "instructions": ai.instructions,
            "examples": list(ai.examples),
        }
    shape[member] = body
    return ReadMetric(metric.metric_id, metric.name, shape, graph=graph)


def _envelopes(namespace: str, store: NeptuneEnvelopeStore, graph_datasets: set[str]) -> dict[str, Metric]:
    """Every readable governed metric of the namespace, by name; an unreadable one names nothing.

    ``graph_datasets`` is filled with the names of the namespace's graph datasets.
    """
    for key in store.keys(namespace, "dataset"):
        try:
            dataset = store.get((namespace, "dataset", key)).document
        except ModelError:
            continue
        if isinstance(dataset.get("source"), dict) and "graphClass" in dataset["source"]:
            graph_datasets.add(str(dataset.get("name")))
    out: dict[str, Metric] = {}
    for key in store.keys(namespace, "metric"):
        try:
            stored = store.get((namespace, "metric", key))
            principals = (stored.facts.get("definedBy", ""), stored.facts.get("updatedBy", ""))
            metric = decode_metric(stored.document, key, principals, stored.revision)
        except ModelError:
            continue
        out[metric.name] = metric
    return out


def iter_metrics(
    namespace: str, store: NeptuneEnvelopeStore, grant: MetricGrant | None = None, after: str | None = None
) -> Iterator[ReadMetric]:
    """Shape visible metrics in name order as the caller consumes them."""
    subjects = {m.name: m for m in MetricNeptuneClient().get_metrics_bulk(namespace)}
    graph: set[str] = set()
    return _merged(namespace, subjects, _envelopes(namespace, store, graph), graph, grant, after)


def read_all(namespace: str) -> list[ReadMetric]:
    """Every metric of the namespace, sorted by name, before any grant."""
    return list(iter_metrics(namespace, NeptuneEnvelopeStore([namespace])))


def read_one(namespace: str, name: str) -> ReadMetric | None:
    """The namespace's metric ``name``, before any grant; None when there is none.

    Reads that one metric (its metric-store subject and the envelope named ``name``) and the namespace's datasets,
    never every envelope.
    """
    subject = MetricNeptuneClient().get_metric(namespace, name)
    graph: set[str] = set()
    envelope = _envelopes(namespace, NeptuneEnvelopeStore([namespace], metric_name=name), graph).get(name)
    found = _merged(namespace, {name: subject} if subject else {}, {name: envelope} if envelope else {}, graph)
    return next(found, None)


def holds_envelope(namespace: str, name: str) -> bool:
    """Whether a governed envelope holds ``name``, read as ``read_one`` reads it (that one metric only)."""
    return bool(NeptuneEnvelopeStore([namespace], metric_name=name).keys(namespace, "metric"))


@dataclass(frozen=True)
class Served:
    """A metric-store subject as the merged read serves it: under this governed id, at this revision."""

    metric: MetricDefinition
    metric_id: str
    revision: int

    @property
    def name(self) -> str:
        """The subject name used to merge and page both metric representations."""
        return self.metric.name


def _entries(
    namespace: str, subjects: dict[str, MetricDefinition], envelopes: dict[str, Metric]
) -> Iterator[Served | Metric]:
    """Prefer the subject at each name, adopting its governed SQL identity when present."""
    for name in sorted(subjects.keys() | envelopes.keys()):
        envelope = envelopes.get(name)
        if name in subjects:
            adopted = envelope if envelope is not None and isinstance(envelope.measure, SqlStatementMeasure) else None
            metric_id = adopted.metric_id if adopted else metric_store_id(namespace, name)
            yield Served(subjects[name], metric_id, adopted.revision if adopted else 1)
        elif envelope is not None and not isinstance(envelope.measure, SqlStatementMeasure):
            yield envelope


def merge(
    namespace: str, subjects: dict[str, MetricDefinition], envelopes: dict[str, Metric]
) -> tuple[list[Served], list[Metric]]:
    """Partition the canonical entries into metric-store subjects and governed-only metrics for export."""
    served: list[Served] = []
    kept: list[Metric] = []
    for entry in _entries(namespace, subjects, envelopes):
        if isinstance(entry, Served):
            served.append(entry)
        else:
            kept.append(entry)
    return served, kept


def _served_entries(
    namespace: str, subjects: dict[str, MetricDefinition], envelopes: dict[str, Metric]
) -> Iterator[Served | Metric]:
    """``_entries`` without the subjects that carry no SQL statement; a governed metric of such a name shows."""
    for entry in _entries(namespace, subjects, envelopes):
        if not isinstance(entry, Served) or entry.metric.expression_dialects:
            yield entry
            continue
        envelope = envelopes.get(entry.name)
        if envelope is not None and not isinstance(envelope.measure, SqlStatementMeasure):
            yield envelope


def _merged(
    namespace: str,
    subjects: dict[str, MetricDefinition],
    envelopes: dict[str, Metric],
    graph_datasets: set[str],
    grant: MetricGrant | None = None,
    after: str | None = None,
) -> Iterator[ReadMetric]:
    """The subjects and envelopes as one metric each, sorted by name (see the module docstring).

    A subject with no SQL statement (a leftover development ``fragmentSpec`` record) is not a metric this release
    serves: it is left out, logged by code only, so it never fails the read of its namespace. A governed metric of
    the same name is read in its place.
    """
    unread = sum(not m.expression_dialects for m in subjects.values())
    if unread:
        logger.info("metric_subject_unread", code="no_expression", count=unread)
    entries: Iterable[Served | Metric] = _served_entries(namespace, subjects, envelopes)
    if grant is not None:
        entries = (e for e in entries if grant.permits_object(e.name, e.metric_id))
        if not grant.strict and grant.allowed is not None:
            # Report mode records hypothetical denials for the entire catalog, including later pages.
            entries = list(entries)
    for entry in entries:
        if after is not None and entry.name <= after:
            continue
        if isinstance(entry, Served):
            yield _from_subject(entry.metric, entry.metric_id, entry.revision)
        else:
            yield _from_envelope(entry, graph=entry.dataset in graph_datasets)


def readable(grant: MetricGrant) -> list[ReadMetric]:
    """The namespace's metrics the grant permits, by name or by id, sorted by name."""
    return list(iter_metrics(grant.namespace, NeptuneEnvelopeStore([grant.namespace]), grant))


def withhold(shape: dict[str, Any], vis: SchemaVisibility, graph: bool = False) -> dict[str, Any]:
    """One ``Metric`` without the schema the caller may not read (returns a new dict); its body member stays.

    Without ``viewSource``: SQL text, tables and fragment specs, and a SQL aggregate's dataset, field and dimensions
    (its function and segment filters stay). Without ``viewOntology``: SPARQL text, the ontology concepts, and a
    ``graph`` aggregate's dataset, field and dimensions, as the Evaluate catalog withholds them
    (``withhold_catalog_schema``). A body keeps its ``dataSourceId``, as main's shape does.
    """
    out = dict(shape)
    if not vis.source:
        for member in ("sql", "fragment"):
            if member in out:
                out[member] = {"dataSourceId": out[member]["dataSourceId"]}
    if "aggregate" in out and not (vis.ontology if graph else vis.source):
        aggregate = out["aggregate"]
        out["aggregate"] = {"measure": {"agg": aggregate["measure"]["agg"]}}
        if "filters" in aggregate:
            out["aggregate"]["filters"] = aggregate["filters"]
    if not vis.ontology:
        if "sparql" in out:
            out["sparql"] = {"dataSourceId": out["sparql"]["dataSourceId"]}
        out.pop("ontologyConcepts", None)
    return out


def data_grant(
    namespace: str, profile: dict[str, Any] | None, store: NeptuneEnvelopeStore | None = None
) -> DataGrant | None:
    """The caller's table and column grant over the namespace's governed catalog; None when nothing restricts."""
    if not profile:
        return None
    if store is None:
        store = NeptuneEnvelopeStore([namespace])
    return DataGrant(Catalog(store=store, require_segment_semantics=False), namespace, profile)


def granted_visibility(
    shape: dict[str, Any], vis: SchemaVisibility, grant: DataGrant | None, graph: bool = False
) -> SchemaVisibility:
    """``vis``, narrowed for a definition over a table, column or graph source the data grant denies.

    Such a definition reads as for a caller without ``viewSource`` (and without ``viewOntology`` for a graph body):
    the metric is listed, its definition withheld.
    """
    if grant is None or definition_readable(shape, grant.profile, grant):
        return vis
    return SchemaVisibility(source=False, ontology=vis.ontology and not (graph or "sparql" in shape))
