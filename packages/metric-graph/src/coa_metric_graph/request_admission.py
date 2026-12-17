# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The shared request validator (coa_common.request_validation.validate_request) on every graph call.

The graph catalogs are read as a RequestCatalog: one entity on its member dataset, the fact dataset joined
many-to-one to it, the segments and the measures. An undotted field name is a field of the nameless dataset, which
the validator's copy of the call names ".field"; seam ops (EQ..LTE) are spelled as the Smithy ones (eq..lte).

A refusal's graph stage is the step that gave it: if the same call without its filters, or without its segment
parameters, no longer gives that refusal, those gave it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import cast

from coa_metric_graph.measure_catalog import allow_exclusion
from coa_metric_graph.measure_filters import GOVERNED, filter_stage
from coa_metric_graph.measure_models import MeasureCatalog, located, pointer
from coa_metric_graph.models import AdmissionError, Catalog
from coa_metric_graph.models import Metric as SegmentMetric
from coa_metric_graph.shared_options import filter_options, request_validation

DEFAULT_ENTITY = "member"
KEY = "member"
SEAM_SPELLINGS = frozenset({"EQ", "NE", "GT", "GTE", "LT", "LTE"})
UNDECLARED = "undeclared:"  # a prefix no declared field name carries
PARAMS_SHAPE = frozenset({"invalid_shape", "undeclared_field"})  # a params object's shape and names: request_shape
NAMED = {  # the stage of a code from the shape, metric or segment steps, when no later part gave it
    "unknown_metric": "references",
    "wrong_kind": "references",
    "unknown_preset": "references",
    "incompatible_member": "composition",
    "unreachable_dimension": "composition",
    "ambiguous_join_path": "composition",
    "fan_out_refused": "composition",
    "binding_conflict": "binding",
    "unbound_parameter": "binding",
    "invalid_iri": "binding",
}


@dataclass(frozen=True)
class Field:
    """A declared field of a dataset."""

    name: str
    datatype: str
    dimension: bool = False
    filterable: bool = False
    allowed_values: tuple[object, ...] = ()


@dataclass(frozen=True)
class Dataset:
    """A dataset: the member's, the fact's, or the nameless one."""

    name: str
    fields: dict[str, Field]


@dataclass(frozen=True)
class Relationship:
    """The fact dataset's many-to-one join to the member dataset."""

    name: str
    from_dataset: str
    to_dataset: str
    to_columns: tuple[str, ...]
    cardinality: str


@dataclass(frozen=True)
class Entity:
    """The catalog's one entity."""

    name: str
    dataset: str
    key: str
    dimensions: tuple[str, ...]


@dataclass(frozen=True)
class Parameter:
    """A segment parameter."""

    name: str
    type: str
    default: object | None
    minimum: object | None
    maximum: object | None
    allowed_values: tuple[str, ...]
    iri: bool


@dataclass(frozen=True)
class Segment:
    """A metrics.json segment, on the member dataset."""

    name: str
    dataset: str
    entity: str
    parameters: dict[str, Parameter]
    presets: dict[str, dict[str, object]]


@dataclass(frozen=True)
class Metric:
    """A measure over its dataset."""

    name: str
    dataset: str
    allowed_dimensions: tuple[str, ...]
    allowed_filters: tuple[str, ...]


@dataclass(frozen=True)
class RequestCatalog:
    """The graph catalogs in validate_request's RequestCatalog shape."""

    entities: dict[str, Entity]
    datasets: dict[str, Dataset]
    relationships: tuple[Relationship, ...]
    segments: dict[str, Segment]
    metrics: dict[str, Metric]
    max_segments: int
    allow_exclusion: bool = field(default_factory=allow_exclusion)
    serves_segment_groups: bool = True  # the graph compiler serves one level of grouping
    serves_param_operators: bool = True  # and a number parameter that states its comparison (grammar.stated_body)


def called(name: str) -> str:
    """A graph field name as the validator's copy names it: dataset.field, or .field on the nameless dataset."""
    return name if "." in name else f".{name}"


def split(name: str) -> tuple[str, str]:
    """A called name's dataset and field."""
    dataset, _, column = called(name).partition(".")
    return dataset, column


def side_dataset(names: list[tuple[str, str]], side: str, default: str) -> str:
    """The dataset of the first declared name on a side (member or fact), else the default."""
    return next((split(name)[0] for name, subject in names if subject == side), default)


def declared_fields(measures: MeasureCatalog) -> dict[str, Field]:
    """Every declared field by its called name: dimensions and time fields, filterable fields, other fields."""
    found: dict[str, Field] = {}
    for item in (*measures.fields, *measures.filterable):
        found[called(item.name)] = Field(item.name, GOVERNED[item.datatype], allowed_values=item.allowed_values,
                                         filterable=item in measures.filterable)  # fmt: skip
    for name in (*(item.name for item in measures.dimensions), *(item.name for item in measures.time_fields)):
        known = found.get(called(name), Field(name, "string"))
        found[called(name)] = Field(known.name, known.datatype, True, known.filterable, known.allowed_values)
    return found


def datasets(measures: MeasureCatalog) -> dict[str, Dataset]:
    """The declared fields grouped by dataset."""
    grouped: dict[str, dict[str, Field]] = {}
    for name, item in declared_fields(measures).items():
        dataset, column = split(name)
        grouped.setdefault(dataset, {})[column] = Field(column, item.datatype, item.dimension, item.filterable,
                                                        item.allowed_values)  # fmt: skip
    return {name: Dataset(name, fields) for name, fields in grouped.items()}


def sides(measures: MeasureCatalog) -> list[tuple[str, str]]:
    """Each declared name with its subject (member or fact); a time field is on the fact."""
    fields: list[tuple[str, str]] = [(item.name, item.subject) for item in (*measures.filterable, *measures.fields)]
    dimensions: list[tuple[str, str]] = [(item.name, item.subject) for item in measures.dimensions]
    return fields + dimensions + [(item.name, "fact") for item in measures.time_fields]


def segment(metric: SegmentMetric, dataset: str, entity: str) -> Segment:
    """A metrics.json segment: an entity parameter is an IRI; a default-less parameter must be bound."""
    parameters = {
        param.name: Parameter(
            param.name,
            param.type,
            param.default if param.has_default else None,
            param.minimum,
            param.maximum,
            param.allowed_values,
            param.type == "entity",
        )  # fmt: skip
        for param in metric.parameters
    }
    presets: dict[str, dict[str, object]] = {preset.name: dict(preset.values) for preset in metric.presets}
    return Segment(metric.name, dataset, entity, parameters, presets)


def declared_joins(measures: MeasureCatalog | None, member: str) -> tuple[Relationship, ...]:
    """The catalog's dataset joins, each many-to-one; a join to the member dataset lands on its key."""
    return tuple(
        Relationship(
            item.predicate,
            item.from_dataset,
            item.to_dataset,
            (KEY,) if item.to_dataset == member else (f"{item.to_dataset}_key",),
            "many_to_one",
        )
        for item in (measures.joins if measures is not None else ())
    )


def request_catalog(catalog: Catalog, measures: MeasureCatalog | None, limit: int) -> RequestCatalog:
    """The graph catalogs in validate_request's shape (the module docstring)."""
    entity = measures.entity if measures is not None else DEFAULT_ENTITY
    named = sides(measures) if measures is not None else []
    member = side_dataset(named, "member", "")
    fact = side_dataset(named, "fact", member)
    found = datasets(measures) if measures is not None else {}
    found.setdefault(member, Dataset(member, {}))
    facts = {fact, *(item.dataset for item in (measures.measures if measures is not None else ()) if item.dataset)}
    joins = declared_joins(measures, member) or tuple(
        Relationship(f"{name}_to_member", name, member, (KEY,), "many_to_one") for name in sorted(facts - {member})
    )
    own = tuple(called(name) for name, subject in named if subject == "member")
    metrics = {
        item.name: Metric(
            item.name,
            (item.dataset or fact) if item.fact_path else member,
            tuple(called(name) for name in item.allowed_dimensions),
            tuple(called(name) for name in item.allowed_filters),
        )  # fmt: skip
        for item in (measures.measures if measures is not None else ())
        if item.name != request_validation.MEMBER_COUNT and item.refusal is None  # a refused metric is absent
    }
    return RequestCatalog(
        entities={entity: Entity(entity, member, KEY, own)},
        datasets=found,
        relationships=joins,
        segments={item.name: segment(item, member, item.entity or entity) for item in catalog.metrics},
        metrics=metrics,
        max_segments=limit,
    )


def renamed(entry: object) -> object:
    """A filter or groupBy entry as the validator's copy names it."""
    if not isinstance(entry, dict):
        return entry
    out = dict(entry)
    for key in ("dimension", "field"):
        if isinstance(out.get(key), str) and out[key]:
            name = cast(str, out[key])  # a caller's ".x" is no nameless-dataset field: it stays undeclared
            out[key] = f"{UNDECLARED}{name}" if name.startswith(".") else called(name)
    if isinstance(out.get("op"), str) and out["op"] in SEAM_SPELLINGS:
        out["op"] = cast(str, out["op"]).lower()
    return out


def shared_call(request: object, entity: str) -> object:
    """The validator's copy of a graph call: the catalog's entity when it names none, the called names."""
    if not isinstance(request, dict):
        return request
    call: dict[str, object] = {"entity": entity, **request}
    for key in ("filters", "groupBy"):
        if isinstance(call.get(key), list):
            call[key] = [renamed(item) for item in cast(list[object], call[key])]
    return call


def without(call: dict[str, object], *keys: str) -> dict[str, object]:
    """The call without some of its members."""
    return {key: value for key, value in call.items() if key not in keys}


def unparameterized(call: dict[str, object]) -> dict[str, object]:
    """The call with no segment parameters."""
    entries = call.get("segments")
    if not isinstance(entries, list):
        return call
    bare = [without(item, "params") if isinstance(item, dict) else item for item in entries]
    return {**call, "segments": bare}


def stage(refusal: filter_options.Refusal, call: dict[str, object], shared: RequestCatalog) -> str:
    """The graph stage of the step that refused (the module docstring)."""

    def still(probe: dict[str, object]) -> bool:
        return request_validation.validate_request(probe, shared) == refusal

    if not still(without(call, "filters")):  # no earlier step reads the filters
        return filter_stage(refusal)
    if refusal.code == "undeclared_dimension":  # only the groupBy step gives it
        return "query_semantics"
    if not still(unparameterized(call)):  # no earlier step, nor a segment's name or reach, reads its parameters
        return "request_shape" if refusal.code in PARAMS_SHAPE else "binding"
    return NAMED.get(refusal.code, "request_shape")


def admit(catalog: Catalog, measures: MeasureCatalog | None, request: object, limit: int) -> None:
    """Refuse a call that the shared request validator refuses, with its code, at the graph stage of its step."""
    entity = measures.entity if measures is not None else DEFAULT_ENTITY
    shared = request_catalog(catalog, measures, limit)
    call = shared_call(request, entity)
    refusal = request_validation.validate_request(call, shared)
    if refusal is not None and refusal.code == "unknown_metric" and measures is not None:
        refused_metric(measures, call)
    if refusal is not None:
        where = stage(refusal, call, shared) if isinstance(call, dict) else "request_shape"
        raise AdmissionError(where, refusal.code, refusal.detail)


def refused_metric(measures: MeasureCatalog, call: object) -> None:
    """A metric refused at load is absent from the request catalog; its own located refusal says why."""
    named = call.get("metrics") if isinstance(call, dict) else None
    for item in measures.measures:
        if item.refusal is not None and isinstance(named, list) and item.name in named:
            with located(pointer("measures", item.name, "allowedDimensions"), "measure.allowed-dimensions"):
                raise AdmissionError("definition", "bad_definition", item.refusal)


def graph_call(request: object) -> object:
    """The call the graph compiles: no entity (validated as the catalog's), a count read as member_count, segments."""
    if not isinstance(request, dict):
        return request
    out = {key: value for key, value in request.items() if key != "entity"}
    if out.get("read") == "count" and "metrics" not in out:
        del out["read"]
        out["metrics"] = ["member_count"]
    out.setdefault("segments", [])
    return out
