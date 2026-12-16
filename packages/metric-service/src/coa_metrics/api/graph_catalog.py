# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Translate governed graph declarations to the execution engine file formats."""

from __future__ import annotations

import importlib
import json
import os
import secrets
import tempfile
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from coa_common.governed_model.bodies import SparqlBody
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.entities import RdfIriIdentity
from coa_common.governed_model.graph_measures import GRAPH_AGGREGATES
from coa_common.governed_model.metrics import AggMeasure, Metric
from coa_common.governed_model.refusals import (
    SCHEMA_VALIDATION,
    UNSUPPORTED_CAPABILITY,
    UNSUPPORTED_KIND,
    ModelError,
)
from coa_common.governed_model.segments import Parameter, Segment
from coa_common.governed_model.sparql_text import render_sparql
from coa_common.settings import env_count

from coa_metrics.api.graph_contract import (
    _BINDINGS,
    _EXECUTED_STAGES,
    _GRAPH_DATATYPES,
    CATALOG_FILES,
    DEFAULT_MAX_MEMBERS,
    EXECUTOR_FILE,
    INCOHERENT_METADATA,
    INCOMPATIBLE_MEMBER,
    MAX_MEMBERS_SETTING,
    MISSING_DECLARATION,
    PROFILE,
    REGISTERED_MAX_SEGMENTS,
    REGISTERED_TIMEOUT_SECONDS,
    RENDERABLE_DIRECTION,
    GraphFiles,
    GraphRouteUnavailable,
)

RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"


def _measures(catalog: Catalog, namespace: str, entity_name: str) -> dict[str, Any] | None:
    entity = next((e for e in catalog.entities(namespace) if e.name == entity_name), None)
    if entity is None or not isinstance(entity.identity, RdfIriIdentity):
        return None
    dimensions = {}
    for ref in entity.dimensions:
        found = catalog.resolve_field(namespace, ref)[1]
        if found.predicate:
            dimensions[ref] = {"predicate": found.predicate}
    out: dict[str, Any] = {
        "measures": {},
        "dimensions": dimensions,
        "maxSegments": REGISTERED_MAX_SEGMENTS,
        "memberClass": entity.identity.class_iri,
    }
    filterable = _fact_filterable(catalog, namespace, entity.identity.class_iri)
    if filterable:
        out["filterable"] = filterable
    return out


def _fact_filterable(catalog: Catalog, namespace: str, member_class: str) -> dict[str, Any]:
    """The prototype's filterable fields: each filterable field of a fact dataset the entity reaches.

    A call's filter on one of them restricts the facts, as ``{dimension: "app_affinity_records.target", values: [iri]}``
    restricts an app affinity metric to one app. Fields of the member dataset are not offered here.
    """
    members = {d.name for d in catalog.datasets(namespace) if d.source.graph_class == member_class}
    out: dict[str, Any] = {}
    for dataset in catalog.datasets(namespace):
        try:
            related, fact = _fact_path(catalog, namespace, dataset.name, members)
        except ModelError:
            continue  # a relationship the prototype cannot render: its fields are not filterable
        if not related or fact is None:
            continue  # unrelated to the entity, or the member dataset itself
        for f in dataset.fields:
            if f.filterable and f.predicate and f.datatype in _GRAPH_DATATYPES:
                out[f"{dataset.name}.{f.name}"] = {
                    "predicate": f.predicate,
                    "subject": "fact",
                    "datatype": _GRAPH_DATATYPES[f.datatype],
                }
    return out


def graph_metric_entities(catalog: Catalog, namespace: str, metric: Metric) -> list[str]:
    """The ids of the entities a graph metric aggregates over: its dataset holds their members or reaches them."""
    dataset = next((d for d in catalog.datasets(namespace) if d.name == metric.dataset), None)
    if dataset is None or dataset.source.graph_class is None:
        return []
    out = []
    for entity in catalog.entities(namespace):
        if not isinstance(entity.identity, RdfIriIdentity):
            continue
        members = {d.name for d in catalog.datasets(namespace) if d.source.graph_class == entity.identity.class_iri}
        try:
            related, _ = _fact_path(catalog, namespace, dataset.name, members)  # the looked-up dataset: never None
        except ModelError:
            continue  # a relationship the graph measure cannot read
        if related:
            out.append(entity.entity_id)
    return out


def _fact_path(catalog: Catalog, namespace: str, base: str, members: set[str]) -> tuple[bool, str | None]:
    """Whether ``base`` is the entity's, and the predicate from a member to its facts (None on a member dataset)."""
    if base in members:
        return True, None
    for rel in catalog.relationships(namespace):
        if rel.from_dataset == base and rel.to_dataset in members and rel.graph is not None:
            if rel.graph.direction != RENDERABLE_DIRECTION:
                raise ModelError(
                    UNSUPPORTED_CAPABILITY,
                    f"relationship {rel.name!r} runs {rel.graph.direction}; the graph measure reads ?member <fact> ?f",
                )
            return True, str(rel.graph.predicate)
    return False, None


def _measure_core(catalog: Catalog, namespace: str, metric: Metric, fact: str | None) -> dict[str, Any]:
    """What a graph measure computes: its aggregate, fact predicate and value (or COUNT_DISTINCT key) predicate.

    COUNT and COUNT_DISTINCT of the member dataset's identity count members using a registered member-count
    measure. COUNT_DISTINCT of a fact dataset's own IRI counts facts, without inventing a key predicate.
    """
    measure = metric.measure
    assert isinstance(measure, AggMeasure)
    dataset, field = catalog.resolve_field(namespace, measure.field)
    predicate = field.predicate
    identity = predicate is None and dataset.primary_key == (field.name,)
    if measure.agg in ("COUNT", "COUNT_DISTINCT") and fact is None and identity:
        return {"aggregate": "MEMBER_COUNT"}
    out: dict[str, Any] = {"aggregate": GRAPH_AGGREGATES[measure.agg]}
    if fact is not None:
        out["fact"] = fact
    if measure.agg == "COUNT_DISTINCT" and fact is not None and identity:
        out["aggregate"] = "COUNT_FACTS"
    elif measure.agg == "COUNT_DISTINCT":
        out["key"] = predicate
    elif measure.agg != "COUNT":
        out["value"] = predicate
    return out


def _declared_view(catalog: Catalog, namespace: str, metric: Metric, fact: str | None) -> dict[str, Any]:
    """Every answer-affecting field the governed metric declares, under the graph measure's member names.

    Display-only fields (description, unit, returnType, governance) are not part of an answer and are left out.
    """
    measure = metric.measure
    assert isinstance(measure, AggMeasure)
    field = catalog.resolve_field(namespace, measure.field)[1]
    view = _measure_core(catalog, namespace, metric, fact)
    declared = {
        "valueScale": field.scale,
        "scale": metric.scale,
        "timeDimension": metric.time_dimension,
        "timeSemantics": metric.time_semantics,
        "timezone": metric.timezone,
        "defaultTimeGrain": metric.default_time_grain,
        "allowedDimensions": sorted(metric.allowed_dimensions) or None,
        "allowedFilters": sorted(metric.allowed_filters) or None,
        "grain": metric.grain if metric.grain != "FACT" else None,
    }
    return {**view, **{key: value for key, value in declared.items() if value is not None}}


def _check_declared(catalog: Catalog, namespace: str, entity: str, declared: dict[str, Any], names: set[str]) -> None:
    """A declared (bundled) measure answers for a governed metric only if every field the metric declares agrees.

    The aggregate, fact and value/key, and each
    answer-affecting field the governed metric declares (scales, time dimension and semantics, timezone, default
    grain, allowed dimensions and filters, grain), must equal the bundled measure's; a metric filter has no
    counterpart there. Otherwise the call is refused incoherent_metadata before any execution. A field only the
    bundled measure declares stays its own.
    """
    member_class = (_measures(catalog, namespace, entity) or {}).get("memberClass")
    members = {d.name for d in catalog.datasets(namespace) if d.source.graph_class == member_class}
    for metric in catalog.metrics(namespace):
        if metric.name not in names or not isinstance(metric.measure, AggMeasure) or metric.dataset is None:
            continue
        related, fact = _fact_path(catalog, namespace, metric.dataset, members)
        if not related or metric.filters:
            raise ModelError(INCOHERENT_METADATA, f"metric {metric.name!r}: the catalog's measure cannot carry it")
        stored = _declared_view(catalog, namespace, metric, fact)
        bundled = {key: _normal(declared[metric.name].get(key)) for key in stored}
        if stored != bundled:
            raise ModelError(
                INCOHERENT_METADATA,
                f"metric {metric.name!r}: the stored definition declares {stored}, the catalog's measure {bundled}",
            )


def _normal(value: Any) -> Any:
    return sorted(value) if isinstance(value, list) else value


def _prototype_measure(
    catalog: Catalog, namespace: str, metric: Metric, fact: str | None, carried: Collection[str] = ()
) -> dict[str, Any]:
    """One governed graph metric as the prototype's measure.

    A segment filter is never part of the measure: it is the call's segment (``metric_filters``), so a filtered
    metric translates only when ``carried`` names it, and is refused otherwise.
    """
    measure = metric.measure
    assert isinstance(measure, AggMeasure)
    uncarried = [
        name
        for name, set_ in (
            ("filters", metric.filters and metric.name not in carried),
            ("timeDimension", metric.time_dimension),
        )
        if set_
    ]
    if uncarried:
        raise ModelError(
            UNSUPPORTED_CAPABILITY, f"metric {metric.name!r}: the graph measure does not carry its {uncarried}"
        )
    field = catalog.resolve_field(namespace, measure.field)[1]
    out = _measure_core(catalog, namespace, metric, fact)
    if "value" in out and field.scale is not None:
        out["valueScale"] = field.scale
    if metric.scale is not None:
        out["scale"] = metric.scale
    if measure.agg == "AVG" and "valueScale" not in out and "scale" not in out:
        raise ModelError(
            MISSING_DECLARATION, f"metric {metric.name!r}: AVG needs a declared scale on its field or on the metric"
        )
    if metric.allowed_dimensions:
        out["allowedDimensions"] = list(metric.allowed_dimensions)
    if metric.allowed_filters:
        out["allowedFilters"] = sorted(metric.allowed_filters)
    return out


def prototype_measures(
    catalog: Catalog,
    namespace: str,
    entity_name: str,
    names: Collection[str] | None = None,
    carried: Collection[str] = (),
) -> dict[str, Any]:
    """The prototype's measures.json for an entity: its member class, dimensions and its graph metrics.

    A metric is the entity's when its dataset is the entity's member dataset or reaches it by a graph relationship.
    With ``names``, only those metrics are translated, so a metric a call does not name never refuses it.
    """
    out = _measures(catalog, namespace, entity_name)
    if out is None:
        raise ModelError(UNSUPPORTED_KIND, f"{entity_name!r} is not a graph entity of {namespace!r}")
    members = {d.name for d in catalog.datasets(namespace) if d.source.graph_class == out["memberClass"]}
    for metric in catalog.metrics(namespace):
        if not isinstance(metric.measure, AggMeasure) or metric.dataset is None:
            continue
        if names is not None and metric.name not in names:
            continue
        related, fact = _fact_path(catalog, namespace, metric.dataset, members)
        if related:
            out["measures"][metric.name] = _prototype_measure(catalog, namespace, metric, fact, carried)
    return out


def registered_max_rows() -> int:
    """The most members a members read returns: ``METRIC_GRAPH_MAX_MEMBERS``, below the executor's row cap.

    A members read asks for one row past it to tell a complete answer from a refused one, so it stays at least one
    under ``COA_GRAPH_ROW_CAP``.
    """
    executor = importlib.import_module("coa_metric_graph.neptune_executor")  # bundled in the metric Lambda
    try:
        cap = executor.parsed_row_cap(os.environ.get(executor.ROW_CAP_ENV))
    except executor.NeptuneConfigError as exc:  # the seam is unusable, not a 500
        raise GraphRouteUnavailable(str(exc)) from exc
    if cap < 2:  # one member and the row past it must both fit
        raise GraphRouteUnavailable(f"{executor.ROW_CAP_ENV} must be at least 2 for members reads")
    wanted = env_count(MAX_MEMBERS_SETTING, DEFAULT_MAX_MEMBERS) or DEFAULT_MAX_MEMBERS
    return max(1, min(wanted, cap - 1))


def registered_files(
    item: dict[str, Any],
    config: Any,
    catalog: Catalog,
    namespace: str,
    entity_name: str,
    folder: Path,
    *,
    timeout_s: float = REGISTERED_TIMEOUT_SECONDS,
) -> GraphFiles | None:
    """The deployed route's files for a usable registered graph source (``usable_config``).

    The source policy (graph, predicate policy) is the registration's; the segments are filled
    in from the store by ``stored_files``. None when the entity is not a graph entity: the call is then refused as
    before.
    """
    measures = _measures(catalog, namespace, entity_name)
    if measures is None:
        return None
    source_id, graph = item["sourceId"], config.data_named_graph
    members = (
        f"SELECT DISTINCT ?member WHERE {{ GRAPH <{graph}> {{ ?member ?predicate ?object . "
        f"FILTER (?predicate IN (<{RDF_TYPE}>)) }} }}"
    )
    extension = {**PROFILE, "source": {"id": source_id, "graph": graph}, "metrics": []}
    envelope = {
        "version": "0.2.0.dev0",
        "name": namespace,
        "datasets": [{"name": "members", "source": members}],
        "custom_extensions": [{"vendor_name": "COA", "data": json.dumps(extension)}],
    }
    policy = {
        iri: declaration.model_dump(by_alias=True, exclude_none=True)
        for iri, declaration in (config.predicate_policy or {}).items()
    }
    source = {
        "dataset_path": "registered.trig",  # the deployed executor reads Neptune; the loader wants a local file
        "graph": graph,
        "max_rows": registered_max_rows(),
        "timeout_seconds": timeout_s,
        "predicate_policy": policy,
    }
    segments, sources, measures_path = (folder / name for name in CATALOG_FILES)
    segments.write_text(yaml.safe_dump(envelope, sort_keys=False, width=120))
    sources.write_text(json.dumps({"sources": {source_id: source}}, indent=1))
    measures_path.write_text(json.dumps(measures, indent=1))
    # A trusted route setting outside the user's metric documents and the compiler's source schema.
    (folder / EXECUTOR_FILE).write_text(
        json.dumps({"endpoint": config.base_url, "region": config.signing_region(os.environ.get("AWS_REGION", ""))})
    )
    (folder / "registered.trig").write_text("")
    return segments, sources, measures_path


def _json_number(value: Decimal | str, where: str) -> int | float:
    """A stored exact number as the JSON number the prototype reads back to the same decimal; else refused."""
    number = Decimal(value)
    if number == number.to_integral_value():
        return int(number)
    if Decimal(repr(float(number))) != number:
        raise ModelError(SCHEMA_VALIDATION, f"{where} {number} has more digits than the graph catalog can carry")
    return float(number)


def _prototype_parameter(segment: str, parameter: Parameter) -> dict[str, Any]:
    where = f"segment {segment!r} parameter {parameter.name!r}"
    out: dict[str, Any] = {"type": parameter.type, "binding": _BINDINGS[parameter.type]}
    if parameter.type == "number":
        out |= {
            key: _json_number(value, where)
            for key, value in (("minimum", parameter.minimum), ("maximum", parameter.maximum))
            if value is not None
        }
    if parameter.type == "enum":  # an entity's allowedValues is logged on the governed side only
        out["allowedValues"] = list(parameter.allowed_values)
    if parameter.default is not None:
        out["default"] = _json_number(parameter.default, where) if parameter.type == "number" else parameter.default
    return out


def _prototype_metric(segment: Segment, source_id: str) -> dict[str, Any]:
    """A stored graph segment in the prototype's catalog form; its body is the shared renderer's text."""
    assert isinstance(segment.body, SparqlBody)
    params = {p.name: p for p in segment.parameters}
    out: dict[str, Any] = {
        "queryBackend": "SPARQL",
        "dataSourceId": source_id,
        "memberKey": f"?{segment.body.member_variable}",
        "name": segment.name,
        "body": render_sparql(segment.body),
        "parameters": {name: _prototype_parameter(segment.name, p) for name, p in params.items()},
    }
    if segment.presets:
        out["presets"] = {
            preset: {
                name: _json_number(value, f"segment {segment.name!r} preset {preset!r}")
                if params[name].type == "number"
                else value
                for name, value in values.items()
            }
            for preset, values in segment.presets.items()
        }
    return out


def named_segments(request: dict[str, Any]) -> set[str]:
    """The segment names a call uses: its top-level segments and each group's."""
    groups = request.get("segmentGroups") or []
    entries = [
        *(request.get("segments") or []),
        *(e for g in groups if isinstance(g, dict) for e in g.get("segments") or []),
    ]
    return {e["segment"] for e in entries if isinstance(e, dict) and isinstance(e.get("segment"), str)}


def _admissible(metrics: list[dict[str, Any]], source: dict[str, Any]) -> list[dict[str, Any]]:
    """Omit legacy or disallowed definitions from a catalog built without a request."""
    try:
        admission = importlib.import_module("coa_metric_graph.admission")
        refusal = importlib.import_module("coa_metric_graph.models").AdmissionError
    except ImportError:
        return metrics
    retained = []
    for item in metrics:
        try:
            admission.metric(item, source["id"])
        except refusal:
            continue
        retained.append(item)
    return retained


def stored_catalog_text(
    catalog: Catalog,
    namespace: str,
    bundled: Path,
    extra: Sequence[tuple[str, Segment]] = (),
    named: Collection[str] | None = None,
) -> str:
    """The bundled catalog with its segments replaced by the namespace's stored graph segments.

    The bundled file keeps what the store does not hold: the source (its named graph) and the member
    dataset. Every segment the prototype compiles is then the one EvaluateMetrics bound. ``extra``
    adds the segments of the call's metric filters, each under its request's private name (``metric_filters``).
    An unscoped catalog omits stored segments the engine refuses. A scoped call keeps each named segment so the
    engine can return its own typed refusal.
    """
    envelope = yaml.safe_load(bundled.read_text())
    (extension,) = envelope["custom_extensions"]
    payload = json.loads(extension["data"])
    source_id = payload["source"]["id"]
    stored = [
        _prototype_metric(segment, source_id)
        for segment in catalog.segments(namespace)
        if isinstance(segment.body, SparqlBody)
        and (named is None or segment.name in named or segment.segment_id in named)
    ]
    if named is None:
        stored = _admissible(stored, payload["source"])
    payload["metrics"] = stored + [_prototype_metric(replace(segment, name=name), source_id) for name, segment in extra]
    extension["data"] = json.dumps(payload)
    members = _member_query(payload)
    if members is not None:
        envelope["datasets"][0]["source"] = members
    return str(yaml.safe_dump(envelope, sort_keys=False, width=120))


def _member_query(payload: dict[str, Any]) -> str | None:
    """The member-view query over the stored segments' anchors, as the prototype's metadata admission requires.

    The anchors are the prototype's own (``coa_metric_graph.metadata.anchors`` over its admitted segments). When the
    prototype is absent or refuses a segment, None keeps the bundled query and the runtime answers its own refusal.
    """
    try:
        admission = importlib.import_module("coa_metric_graph.admission")
        metadata = importlib.import_module("coa_metric_graph.metadata")
        refusal = importlib.import_module("coa_metric_graph.models").AdmissionError
    except ImportError:
        return None
    source = payload["source"]
    try:
        admitted = tuple(admission.metric(m, source["id"]) for m in payload["metrics"])
        anchors = sorted(str(a) for a in metadata.anchors(admitted))
    except refusal:  # the runtime re-admits the catalog and answers the typed refusal
        return None
    if not anchors:
        return None
    listed = ", ".join(f"<{a}>" for a in anchors)
    return (
        f"SELECT DISTINCT ?member WHERE {{ GRAPH <{source['graph']}> {{ ?member ?predicate ?object . "
        f"FILTER (?predicate IN ({listed})) }} }}"
    )


def named_metrics(catalog: Catalog, namespace: str, request: dict[str, Any]) -> list[str]:
    """The governed metrics a call names (by id or by name), as names; member_count is the prototype's own."""
    metrics = catalog.metrics(namespace)
    names = []
    for ref in request.get("metrics") or []:
        found = [m for m in metrics if m.metric_id == ref] or [m for m in metrics if m.name == ref]
        if len(found) == 1:
            names.append(found[0].name)
    return names


def entity_name(catalog: Catalog, namespace: str, ref: object) -> str | None:
    """The call's entity, named by id or by name, as its name."""
    entities = catalog.entities(namespace)
    found = [e for e in entities if e.entity_id == ref] or [e for e in entities if e.name == ref]
    return found[0].name if len(found) == 1 else None


def metric_filters(
    catalog: Catalog, namespace: str, request: dict[str, Any]
) -> tuple[dict[str, Any], list[tuple[str, Segment]]]:
    """The call with its metrics' segment filter added as its own segment, and those segments by private name.

    A graph metric filtered by a segment (a SPARQL SUM, AVG, MIN or MAX) answers as the metric named
    with that segment in the call: the path a call-time segment takes, ANDed with the call's own. Each name is drawn
    per request, so no call can name one. One call carries one filter: a filtered metric beside a metric with
    another filter or none, or top-level segments the call ORs, is refused before any execution.
    """
    named = set(named_metrics(catalog, namespace, request))
    metrics = [m for m in catalog.metrics(namespace) if m.name in named]
    filters = {tuple((f.segment_id, tuple(sorted(f.values.items()))) for f in m.filters) for m in metrics}
    if not any(m.filters for m in metrics):
        return request, []
    _refuse_other_members(catalog, namespace, request, metrics)
    if len(filters) != 1 or len(metrics) != len(request.get("metrics") or []):
        raise ModelError(UNSUPPORTED_CAPABILITY, "one call carries one metric filter: name a filtered metric alone")
    ored = request.get("segments") or request.get("segmentGroups")
    if ored and request.get("segmentLogic", "AND") != "AND":
        raise ModelError(UNSUPPORTED_CAPABILITY, "a filtered metric's segment is ANDed with the call's segments")
    extra = [(f"metricFilter{secrets.token_hex(8)}", catalog.get_segment(namespace, f.segment_id), f.values)
             for f in metrics[0].filters]  # fmt: skip
    added = [{"segment": name, "params": dict(values)} for name, _, values in extra]
    out = {**request, "segments": [*(request.get("segments") or []), *added], "segmentLogic": "AND"}
    return out, [(name, segment) for name, segment, _ in extra]


def _refuse_other_members(catalog: Catalog, namespace: str, request: dict[str, Any], metrics: list[Metric]) -> None:
    """A filter's segment selects the call's members only when scoped on the call's entity, as a call-time one is."""
    entity = next((e for e in catalog.entities(namespace) if e.name == request.get("entity")), None)
    datasets = catalog.datasets(namespace)
    for f in (f for m in metrics for f in m.filters):
        scope = catalog.get_segment(namespace, f.segment_id).scope
        classes = {d.source.graph_class for d in datasets if d.name == scope.dataset}
        on_entity = entity is not None and (
            scope.entity_id == entity.entity_id
            or (isinstance(entity.identity, RdfIriIdentity) and entity.identity.class_iri in classes)
        )
        if not on_entity:
            raise ModelError(INCOMPATIBLE_MEMBER, "the metric's segment filter is scoped on another entity")


def with_metric_names(catalog: Catalog, namespace: str, request: dict[str, Any]) -> dict[str, Any]:
    """The call with each governed metric reference written as its name (the prototype keys measures by name)."""
    metrics = catalog.metrics(namespace)
    by_id = {m.metric_id: m.name for m in metrics}
    if not request.get("metrics"):
        return request
    return {**request, "metrics": [by_id.get(ref, ref) for ref in request["metrics"]]}


@contextmanager
def stored_files(
    catalog: Catalog,
    namespace: str,
    files: GraphFiles,
    request: dict[str, Any] | None = None,
    extra: Sequence[tuple[str, Segment]] = (),
) -> Iterator[GraphFiles]:
    """``files`` with the segments file replaced by a temporary copy holding the stored segments.

    When the call names governed metrics the measures file lacks, it is also a temporary copy: the file as it is,
    plus exactly those metrics translated by ``prototype_measures``. A measure the file already declares
    is kept as declared (a bundled catalog's hand-written measures, e.g. with a time window, are unchanged), and a
    call that names none keeps the file itself.
    """
    segments, sources, measures = files
    named = named_metrics(catalog, namespace, request or {})
    entity = entity_name(catalog, namespace, (request or {}).get("entity")) if named else None
    try:
        requested = named_segments(request) if request is not None else None
        text = stored_catalog_text(catalog, namespace, segments, extra, requested)
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as exc:
        raise GraphRouteUnavailable("the bundled graph catalog is unreadable") from exc
    with tempfile.TemporaryDirectory(prefix="coa-graph-catalog-") as folder:
        stored = Path(folder) / segments.name
        stored.write_text(text)
        if entity is not None:  # the call's filtered metrics are carried exactly when extra holds their segments
            carried = named if extra else []
            measures = _with_named_measures(catalog, namespace, entity, named, measures, Path(folder), carried)
        yield stored, sources, measures


def _with_named_measures(
    catalog: Catalog,
    namespace: str,
    entity: str,
    named: list[str],
    measures: Path,
    folder: Path,
    carried: Collection[str] = (),
) -> Path:
    try:
        declared = json.loads(measures.read_text())
    except (OSError, ValueError) as exc:
        raise GraphRouteUnavailable("the graph measures file is unreadable") from exc
    present = {name for name in named if name in declared.get("measures", {})}
    if present:
        _check_declared(catalog, namespace, entity, declared["measures"], present)
    missing = set(named) - present
    if not missing:
        return measures
    translation = prototype_measures(catalog, namespace, entity, missing, carried)
    merged_doc = {**declared, "measures": {**declared.get("measures", {}), **translation["measures"]}}
    if translation.get("filterable"):
        merged_doc["filterable"] = {**declared.get("filterable", {}), **translation["filterable"]}
    merged = folder / measures.name
    merged.write_text(json.dumps(merged_doc))
    return merged


def refuse_another_member_space(catalog: Catalog, namespace: str, request: dict[str, Any], measures: Path) -> None:
    """Refuse a call on an entity the graph runtime does not answer over.

    The runtime has one member space per source (the measures file's ``memberClass``), so another entity's call
    would run over those members and answer empty.
    """
    entity = next((e for e in catalog.entities(namespace) if e.name == request.get("entity")), None)
    if entity is None or not isinstance(entity.identity, RdfIriIdentity):
        return
    try:
        member_class = json.loads(measures.read_text()).get("memberClass")
    except (OSError, ValueError, AttributeError) as exc:
        raise GraphRouteUnavailable("the graph measures file is unreadable") from exc
    if member_class is not None and member_class != entity.identity.class_iri:
        raise ModelError(
            INCOMPATIBLE_MEMBER, f"entity {entity.name!r} is not the member space this graph source answers over"
        )


def graph_request(request: dict[str, Any]) -> dict[str, Any]:
    """The prototype's request: one member space per source (no entity); a count is ``metrics: [member_count]``."""
    out = {k: v for k, v in request.items() if k != "entity"}
    if out.get("read") == "count" and "metrics" not in out:
        del out["read"]
        out["metrics"] = ["member_count"]
    if out.get("filters") and "segments" not in out:
        out["segments"] = []  # a filter-only call reaches the compiler as an empty group
    return out


def to_wire(answer: dict[str, Any]) -> dict[str, Any]:
    """The prototype's answer in the EvaluateMetrics output shape."""
    if answer.get("status") != "ok":
        executed = 1 if answer.get("stage") in _EXECUTED_STAGES else 0
        message = answer.get("message")
        # The compiler's reason for a refusal before execution; an engine failure's text can carry the engine's reply.
        reason = {"message": message} if not executed and isinstance(message, str) and message else {}
        return {"status": "refused", "code": answer.get("code", ""), **reason, "answerExecutions": executed}
    body: dict[str, Any] = {"status": "ok"}
    body.update({k: answer[k] for k in ("value", "groups", "members", "overlap", "grain") if k in answer})
    if "resolved_range" in answer:
        body["resolvedRange"] = answer["resolved_range"]
    return {**body, "answerExecutions": 1, "query": answer["query"]}
