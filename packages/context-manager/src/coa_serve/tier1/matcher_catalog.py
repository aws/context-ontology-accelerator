# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One governed catalog, SQL or graph, as the Tier 1 matcher's input.

The matcher reads definitions (``MetricDefinition`` with a ``FragmentMetric`` and its ``MemberSpace``) and a value
resolver. It uses a fragment's joins and filters only for their identity and their words: which fact a condition is
on, which field it compares, which names a question may use. This module builds those inputs from governed objects
whatever the back end:

- the member space is the entity's dataset; its dimensions are member fields (``m.<field>``);
- a segment on a fact dataset becomes a fragment with one *hop*: a join named after the fact dataset, carrying no
  join condition, and a filter on ``<hop>.<field>``. A SQL body names the dataset by its scope; a graph body by the
  relationship predicate that reaches its fact variable;
- a segment on the member's own field is not a fragment: the matcher reads that field as a dimension, and the
  view records which segment answers it (``dimension_segments``), so a call names the segment on both back ends.
  One that declares triggers ("supported by Jane") stays a condition, on the member itself (no hop);
- a graph segment whose ``entity`` parameter is bound on a node no dataset models (``?member :appAffinity ?a .
  ?a :target ?app``) is a condition with one hop named after the segment; its values are the member IRIs read from
  the source (``graph_values``), each named by its label and its IRI's local name;
- the segment's ``matching`` triggers and synonyms become the definition's triggers and synonyms, its parameters'
  allowed values and ``valueSynonyms`` the resolver's values;
- a governed metric of the entity is a condition too, with no value: the question names it by its name or its
  ``aiContext.synonyms`` ("the comedy housemate count"). The view records which metric it stands for
  (``metric_conditions``), so the call names that metric, whose own filters (``Metric.filters``) the back end applies,
  instead of counting a bare segment. A metric term a segment, a value or a dimension of the view also says is
  dropped (logged, with the other definitions that say it): the segment, value or dimension keeps it as a word;
- a term that two definitions of the entity say (a metric and a segment, two metrics, two segments that are not both
  value segments) is recorded with every definition that says it (``MemberSpace.shared_terms``): the question that
  uses it is declined, naming them, by every matcher (``matcher.shared_terms``). Silently keeping one of them, or
  reading the term's words as something else, answers a question nobody asked. Only the definitions this caller reads
  are candidates, in any registration order.

No SQL is rendered from a view. ``segments`` and ``dimension_segments`` map what the matcher returns back to the
governed segment and its parameter, with each value's stored spelling.
"""

from __future__ import annotations

import re
import string
import sys
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

import structlog
from coa_common.governed_model._values import exact_number
from coa_common.governed_model.aggregates import TABLE
from coa_common.governed_model.bodies import Param, SparqlBody, SqlBody
from coa_common.governed_model.datasets import Dataset, decode_dataset
from coa_common.governed_model.entities import Entity, RdfIriIdentity, SqlKeyIdentity, decode_entity
from coa_common.governed_model.metrics import AggMeasure, Metric, decode_metric
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.relationships import Relationship as GovernedRelationship
from coa_common.governed_model.relationships import decode_relationship
from coa_common.governed_model.segments import Parameter, Segment, decode_segment

from coa_serve.tier1.composer.sql.composer import composer_agg
from coa_serve.tier1.matcher.shared_terms import definition_terms
from coa_serve.tier1.metric_types import (
    Agg,
    Filter,
    FragmentMetric,
    Join,
    MemberSpace,
    MetricDefinition,
    MetricMeasure,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
    TermHolder,
)
from coa_serve.tier1.value_index import build_resolver
from coa_serve.tier1.values import MappingValueResolver, fold_base_forms, identifier_words, normalize_label

logger = structlog.get_logger(__name__)

MEMBER_ALIAS = "m"
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

# A segment's entity values as read from its source: segment name -> (member IRI, label or None).
EntityValues = Mapping[str, Sequence[tuple[str, str | None]]]


class GovernedObjects(Protocol):
    """What a view reads: a governed ``Catalog`` in process, or :class:`CatalogBody` from the evaluate catalog."""

    def datasets(self, namespace: str) -> list[Dataset]:
        """The datasets."""
        ...

    def entities(self, namespace: str) -> list[Entity]:
        """The entities."""
        ...

    def relationships(self, namespace: str) -> list[GovernedRelationship]:
        """The relationships."""
        ...

    def segments(self, namespace: str) -> list[Segment]:
        """The segments."""
        ...

    def metrics(self, namespace: str) -> list[Metric]:
        """The metrics."""
        ...


@dataclass(frozen=True)
class CatalogBody:
    """The evaluate catalog's documents (``GET /evaluate-metrics/catalog``), decoded; any namespace reads them.

    A document the decoder refuses is left out, so one malformed object costs only itself.
    """

    datasets_: tuple[Dataset, ...] = ()
    entities_: tuple[Entity, ...] = ()
    relationships_: tuple[GovernedRelationship, ...] = ()
    segments_: tuple[Segment, ...] = ()
    metrics_: tuple[Metric, ...] = ()

    @classmethod
    def decode(cls, body: Mapping[str, Any]) -> CatalogBody:
        """Decode the catalog body's documents."""

        def each(key: str, decode: Any) -> tuple[Any, ...]:
            out = []
            for doc in body.get(key) or []:
                try:
                    out.append(decode(doc))
                except (ModelError, KeyError, TypeError, AttributeError):  # one bad document costs only itself
                    continue
            return tuple(out)

        def entity(doc: Mapping[str, Any]) -> Entity:
            fields = {k: doc[k] for k in ("name", "identity", "dimensions", "matching") if k in doc}
            return decode_entity(fields, str(doc["entityId"]))

        def segment(doc: Mapping[str, Any]) -> Segment:
            # ``entity``: the member entity the catalog resolved from the scope, a read-side field no definition holds.
            return decode_segment(
                {k: v for k, v in doc.items() if k not in ("segmentId", "entity")}, str(doc["segmentId"])
            )

        def metric(doc: Mapping[str, Any]) -> Metric:
            # ``entities``: the entities the catalog found compatible with the metric's dataset, likewise read-side.
            return decode_metric(
                {k: v for k, v in doc.items() if k not in ("metricId", "entities")}, str(doc["metricId"])
            )

        return cls(
            each("datasets", decode_dataset),
            each("entities", entity),
            each("relationships", decode_relationship),
            each("segments", segment),
            each("metrics", metric),
        )

    def datasets(self, namespace: str) -> list[Dataset]:
        """The datasets."""
        return list(self.datasets_)

    def entities(self, namespace: str) -> list[Entity]:
        """The entities."""
        return list(self.entities_)

    def relationships(self, namespace: str) -> list[GovernedRelationship]:
        """The relationships."""
        return list(self.relationships_)

    def segments(self, namespace: str) -> list[Segment]:
        """The segments."""
        return list(self.segments_)

    def metrics(self, namespace: str) -> list[Metric]:
        """The metrics."""
        return list(self.metrics_)


_NUMERIC_DATATYPES = frozenset({"integer", "int", "long", "short", "decimal", "double", "float", "nonNegativeInteger"})
_BODY_OPS = {"EQ": Op.EQ, "NE": Op.NE, "GT": Op.GT, "LT": Op.LT, "GTE": Op.GTE, "LTE": Op.LTE}
# The value parameters a segment condition binds: through a declared field, or on a graph predicate no dataset field
# declares (``_undeclared_reach``).
_VALUE_PARAMETER_TYPES = frozenset({"entity", "enum"})


@dataclass(frozen=True)
class SegmentRef:
    """The governed segment a matched condition stands for, and the stored spelling of each of its values."""

    segment: str
    parameter: str
    stored: Mapping[str, str] = field(default_factory=dict)  # normalised value -> the value as stored
    numbers: tuple[str, ...] = ()  # the segment's number parameters (thresholds), sent as the question states them


@dataclass(frozen=True)
class MetricRef:
    """The governed metric a matched condition stands for, and its filter segments the caller's catalog lists.

    ``filter_segments`` are the metric's ``filters`` as call segment entries (segment name, bound values), kept only
    when every filter segment is one the caller reads: a call needing an included segment can name them when the
    entity declares no universe.
    """

    metric: str
    filter_segments: tuple[tuple[str, Mapping[str, object]], ...] | None = None


@dataclass(frozen=True)
class Constraint:
    """One comparison a segment makes: ``field op value`` on the member (``hop`` None) or on one fact dataset.

    The value is a literal of the body, or the segment parameter ``param`` (bound by a call, else the default).
    """

    hop: str | None
    field: str
    op: Op
    param: str | None = None
    literal: Decimal | str | bool | None = None


@dataclass(frozen=True)
class SegmentTerms:
    """What a governed segment compares, for deciding whether two conditions can hold of one member."""

    constraints: tuple[Constraint, ...] = ()
    defaults: Mapping[str, Decimal | str] = field(default_factory=dict)  # parameter -> the value the engine applies


@dataclass(frozen=True)
class MatcherView:
    """The matcher's input for one entity of one governed catalog."""

    entity: str
    backend: str  # "sql" or "graph": only the compiler cares
    data_source_id: str
    definitions: tuple[MetricDefinition, ...]
    values: MappingValueResolver
    segments: Mapping[str, SegmentRef]  # fragment name -> segment
    dimension_segments: Mapping[str, SegmentRef]  # member dimension name -> the segment comparing that field
    dimensions: Mapping[str, str]  # member dimension name -> governed "dataset.field"
    # A parameter-free segment on the member itself: every member. The call's implicit include when a question names
    # none ("customers who never bought X", "customers per country"); both routes need one included segment.
    universe: str | None = None
    measures: tuple[str, ...] = ()  # the entity's governed metrics, by name: a call's ``metrics``
    metric_conditions: Mapping[str, MetricRef] = field(default_factory=dict)  # definition name -> governed metric
    # Every segment of the entity by name, matchable or not (a fixed ``country = 'USA'`` too): what it compares.
    segment_terms: Mapping[str, SegmentTerms] = field(default_factory=dict)
    # Why a graph segment has no values to recognise (its values exceed the read cap): said with a decline.
    value_notes: tuple[str, ...] = ()
    # The segments whose entity values were not read (a read failed, ran out of time, or was not asked for).
    unread: frozenset[str] = frozenset()
    # The catalog's entities that have no view (no condition or dimension to ask by), by name, with their subjects.
    unviewed: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class _Reach:
    """Where a segment's single value parameter is compared: on the member (``hop`` None) or on one fact dataset."""

    hop: str | None
    field: str
    parameter: str  # "" for a comparison with a literal
    op: Op
    literal: Decimal | str | bool | None = None


def _member_dataset(catalog: GovernedObjects, namespace: str, entity: Entity) -> Dataset | None:
    for d in catalog.datasets(namespace):
        if isinstance(entity.identity, SqlKeyIdentity) and d.name == entity.identity.dataset:
            return d
        if isinstance(entity.identity, RdfIriIdentity) and d.source.graph_class == entity.identity.class_iri:
            return d
    return None


def _reaches_member(catalog: GovernedObjects, namespace: str, dataset: str, member: str) -> bool:
    return any(r.from_dataset == dataset and r.to_dataset == member for r in catalog.relationships(namespace))


def _sql_reach(catalog: GovernedObjects, namespace: str, segment: Segment, body: SqlBody, member: str) -> list[_Reach]:
    dataset = segment.scope.dataset or member
    if dataset != member and not _reaches_member(catalog, namespace, dataset, member):
        return []
    hop = None if dataset == member else dataset
    return [
        _Reach(hop, c.field, c.value.name, _BODY_OPS.get(c.op, Op.EQ))
        if isinstance(c.value, Param)
        else _Reach(hop, c.field, "", _BODY_OPS.get(c.op, Op.EQ), c.value.value)
        for c in body.conditions
    ]


def _field_for(dataset: Dataset | None, predicate: str) -> str | None:
    if dataset is None:
        return None
    return next((f.name for f in dataset.fields if f.predicate == predicate), None)


def _graph_reach(catalog: GovernedObjects, namespace: str, body: SparqlBody, member: Dataset) -> list[_Reach]:
    """Map each triple's subject variable to a dataset: the member, or a fact reached by a relationship predicate."""
    datasets = {d.name: d for d in catalog.datasets(namespace)}
    hops = {
        str(r.graph.predicate): r.from_dataset
        for r in catalog.relationships(namespace)
        if r.graph is not None and r.to_dataset == member.name
    }
    var_dataset: dict[str, str] = {body.member_variable: member.name}
    for t in body.pattern:
        if t.s.kind == "var" and t.s.value == body.member_variable and t.o.kind == "var" and t.p in hops:
            var_dataset[t.o.value] = hops[t.p]
    reaches: list[_Reach] = []
    bound: dict[str, tuple[str, str]] = {}  # object variable -> (dataset, field) it reads
    for t in body.pattern:
        ds = var_dataset.get(t.s.value) if t.s.kind == "var" else None
        f = _field_for(datasets.get(ds or ""), t.p) if ds else None
        if ds is None or f is None:
            continue
        if t.o.kind == "param":
            reaches.append(_Reach(None if ds == member.name else ds, f, t.o.value, Op.EQ))
        elif t.o.kind in ("literal", "iri"):
            reaches.append(_Reach(None if ds == member.name else ds, f, "", Op.EQ, _graph_literal(t.o)))
        elif t.o.kind == "var":
            bound[t.o.value] = (ds, f)
    for flt in body.filters:
        if flt.var not in bound:
            continue
        ds, f = bound[flt.var]
        hop = None if ds == member.name else ds
        if flt.value.kind == "param":
            reaches.append(_Reach(hop, f, flt.value.value, _BODY_OPS[flt.op]))
        elif flt.value.kind in ("literal", "iri"):
            reaches.append(_Reach(hop, f, "", _BODY_OPS[flt.op], _graph_literal(flt.value)))
    return reaches


def _graph_literal(term: Any) -> Decimal | str:
    """A graph literal's value: a number when its datatype is numeric, else its text."""
    if term.kind == "literal" and term.datatype and term.datatype.rsplit("#", 1)[-1] in _NUMERIC_DATATYPES:
        try:
            return Decimal(term.value)
        except InvalidOperation:
            return term.value
    return term.value


def _bound_parameters(body: SparqlBody, related: frozenset[str]) -> set[str]:
    """The parameters ``body`` binds on a node no relationship models: as a triple's object, or equal to one.

    ``?m p ?state`` and ``?m p ?st . FILTER (?st = ?state)`` both bind ``state``. A node at either end of a
    relationship's predicate (``related``) is a dataset's node, read through that dataset's fields (``_graph_reach``).
    """
    ends = {v.value for t in body.pattern if t.p in related for v in (t.s, t.o) if v.kind == "var"}
    modelled = ends - {body.member_variable}
    free = [t for t in body.pattern if not (t.s.kind == "var" and t.s.value in modelled)]
    objects = {t.o.value for t in free if t.o.kind == "var"}
    equal = {f.value.value for f in body.filters if f.op == "EQ" and f.value.kind == "param" and f.var in objects}
    return equal | {t.o.value for t in free if t.o.kind == "param"}


def _undeclared_reach(
    segment: Segment, body: SparqlBody, member: Dataset, related: frozenset[str], reached: set[str]
) -> list[_Reach]:
    """The entity and enum parameters bound on a predicate no field declares: each a condition, its hop the segment.

    ``reached`` are the parameters already read through a declared field, so they are left out. A segment scoped to
    a fact dataset is read only through that dataset's fields, as ``_fixed_condition`` reads it.
    """
    if segment.scope.entity_id is None and segment.scope.dataset != member.name:
        return []
    bound = _bound_parameters(body, related) - reached
    return [
        _Reach(segment.name, p.name, p.name, Op.EQ)
        for p in segment.parameters
        if p.type in _VALUE_PARAMETER_TYPES and p.name in bound
    ]


def local_name(iri: str) -> str:
    """The IRI's last ``#`` or ``/`` segment."""
    return re.split(r"[#/]", iri.rstrip("/#"))[-1]


_IRI_LIKE = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*://|urn:)\S+")  # an absolute IRI (``https://...``, ``urn:...``)


def _iri_surfaces(iri: str, label: str | None) -> set[str]:
    """The names a question may give a member IRI: its label, and its local name split at camel case.

    A local name that is only digits is an identifier (``.../genre/5``), not a name: a question's own number
    ("5 housemates", "top 10") must not select the value with that id.
    """
    if not _IRI_LIKE.fullmatch(iri):
        # A SQL column value ("Rock/Pop", "AC/DC", "iPhone") is not an address: its name is the whole value, never the
        # part after a slash and never split at camel case.
        return {s for s in (normalize_label(label or ""), normalize_label(iri)) if s}
    tail = local_name(iri)
    named = "" if tail.isdigit() else normalize_label(_CAMEL.sub(" ", tail))
    return {s for s in (normalize_label(label or ""), named) if s}


def _entity_stored(parameter: Parameter, read: Sequence[tuple[str, str | None]]) -> dict[str, str]:
    """Surface -> member IRI; a surface two IRIs share names neither (decline rather than guess).

    Every label the graph holds for a node (``rdfs:label``, ``skos:altLabel``, a ``shortLabel``) is a surface of
    that one node, beside its local name: a short form ("EDM") is read from the graph, never derived from a name.
    """
    claims: dict[str, set[str]] = {}
    for iri, label in (*((v, None) for v in parameter.allowed_values), *read):
        for surface in _iri_surfaces(iri, label):
            claims.setdefault(surface, set()).add(iri)
    out = {surface: next(iter(iris)) for surface, iris in claims.items() if len(iris) == 1}
    out |= {normalize_label(alias): iri for alias, iri in parameter.value_synonyms.items()}
    return out


def _claim(known: dict[str, str], by_class: dict[str, dict[str, str]], canonical: str, value_class: str) -> None:
    """Register ``canonical`` as a value of ``value_class``; one two classes claim is resolved only in context."""
    if canonical in by_class:
        by_class[canonical][value_class] = canonical
    elif known.get(canonical, value_class) != value_class:
        by_class[canonical] = {known.pop(canonical): canonical, value_class: canonical}
    else:
        known[canonical] = value_class


def _number_ops(body: SqlBody | SparqlBody) -> dict[str, Op]:
    """Each number parameter's comparison in the body: ``score > :minScore`` -> minScore: GT."""
    if isinstance(body, SqlBody):
        pairs = [(c.value.name, c.op) for c in body.conditions if isinstance(c.value, Param)]
    else:
        pairs = [(f.value.value, f.op) for f in body.filters if f.value.kind == "param"]
    return {name: _BODY_OPS[op] for name, op in pairs if op in _BODY_OPS}


def _thresholds(segment: Segment, alias: str) -> tuple[tuple[Filter, ...], dict[str, MetricParameter]]:
    """The segment's number parameters as fragment filters and parameters, with their comparison, bounds and default.

    The matcher binds a number only as the question states it, compared the way the segment compares it ("above 0.8"
    on ``score > :minScore``); left unstated, the segment's default applies, and a qualifier word ("any") that would
    leave it at the default declines.
    """
    ops = _number_ops(segment.body)
    filters, parameters = [], {}
    for p in segment.parameters:
        if p.type != "number" or p.name not in ops:
            continue
        filters.append(Filter(f"{alias}.{p.name}", ops[p.name], param=p.name))
        parameters[p.name] = MetricParameter(
            p.name,
            ParamType.NUMBER,
            default=p.default,
            minimum=None if p.minimum is None else float(p.minimum),
            maximum=None if p.maximum is None else float(p.maximum),
        )
    return tuple(filters), parameters


def _segment_terms(
    segment: Segment, reaches: Sequence[_Reach], body: object, member: Dataset, related: frozenset[str]
) -> SegmentTerms:
    """What ``segment`` compares: each comparison on a reachable field, and its parameters' defaults.

    A graph entity or enum parameter bound on a predicate no dataset field declares is a comparison on that node, named
    after the segment.
    """
    declared = {p.name for p in segment.parameters}
    constraints = [
        Constraint(r.hop, r.field, r.op, r.parameter or None, r.literal)
        for r in reaches
        if r.parameter in declared or (not r.parameter and r.literal is not None)
    ]
    if isinstance(body, SparqlBody):
        # Every comparison, declared and undeclared: what the segment compares, though ``matcher_view`` binds only a
        # declared value parameter when the segment has one.
        reached = {c.param for c in constraints if c.param}
        constraints += [
            Constraint(r.hop, r.field, r.op, r.parameter)
            for r in _undeclared_reach(segment, body, member, related, reached)
        ]
    defaults = {p.name: p.default for p in segment.parameters if p.default is not None}
    return SegmentTerms(tuple(constraints), defaults)


def _fixed_condition(segment: Segment, entity: Entity, member: Dataset) -> tuple[Segment, FragmentMetric] | None:
    """A segment that fixes its condition on the member: thresholds only, no value to bind.

    Its name is the condition.

    "Sports fans" is a condition with no value: its thresholds (a minimum age, a count of events, a sports score) take
    the segment's defaults unless the question states them. Its own name and synonyms are what the question says.
    """
    if not segment.parameters or any(p.type != "number" for p in segment.parameters):
        return None
    if segment.scope.entity_id is None and segment.scope.dataset != member.name:
        return None  # a threshold on a fact dataset is a condition with a hop: not a fixed member condition
    if segment.scope.entity_id is not None and segment.scope.entity_id != entity.entity_id:
        return None
    filters, thresholds = _thresholds(segment, MEMBER_ALIAS)
    if not thresholds:  # no threshold the body compares: nothing the definition fixes
        return None
    fragment = FragmentMetric(
        name=segment.name,
        joins=(),
        filters=filters,
        parameters=thresholds,
        presets={k: dict(v) for k, v in segment.presets.items()},
    )
    return segment, fragment


def _metric_parameter(p: Parameter, value_class: str) -> MetricParameter:
    """The matcher's form of a value parameter: bound by its value class, whatever the stored type.

    The matcher binds a resolved value to the parameter whose class it is of (the resolver's canonical form); the
    stored spelling, an enum value or a member IRI, comes back through ``SegmentRef.stored``.
    """
    return MetricParameter(p.name, ParamType.ENTITY, default=p.default, entity_class=value_class)


def _stored(parameter: Parameter) -> dict[str, str]:
    out = {normalize_label(v): v for v in parameter.allowed_values}
    out |= {normalize_label(alias): value for alias, value in parameter.value_synonyms.items()}
    return out


def matcher_view(
    catalog: GovernedObjects, namespace: str, entity_name: str, entity_values: EntityValues | None = None
) -> MatcherView | None:
    """The matcher's input for ``entity_name``, from its governed segments; None when it has no member dataset.

    ``entity_values`` are the member IRIs each graph segment's entity parameter takes (``graph_values``); a segment
    whose entity values are unknown is still a condition, but no question names a value of it.
    """
    entity = next((e for e in catalog.entities(namespace) if e.name == entity_name), None)
    if entity is None:
        return None
    member = _member_dataset(catalog, namespace, entity)
    if member is None:
        return None
    graph = isinstance(entity.identity, RdfIriIdentity)
    key = entity.identity.key[0] if isinstance(entity.identity, SqlKeyIdentity) else "member"
    dims = {ref.split(".", 1)[1]: ref for ref in entity.dimensions}
    known: dict[str, str] = {}
    synonyms: dict[str, str] = {}
    by_class: dict[str, dict[str, str]] = {}
    fragments: list[tuple[Segment, FragmentMetric]] = []
    segments: dict[str, SegmentRef] = {}
    dimension_segments: dict[str, SegmentRef] = {}
    universe: str | None = None
    segment_terms: dict[str, SegmentTerms] = {}
    unmatchable: dict[str, str] = {}  # segment -> why the matcher cannot bind it
    related = frozenset(str(r.graph.predicate) for r in catalog.relationships(namespace) if r.graph is not None)
    for segment in _segments_of(catalog, namespace, entity, member):
        body = segment.body
        if isinstance(body, SqlBody):
            reaches = _sql_reach(catalog, namespace, segment, body, member.name)
        elif isinstance(body, SparqlBody):
            reaches = _graph_reach(catalog, namespace, body, member)
        else:
            reaches = []
        segment_terms[segment.name] = _segment_terms(segment, reaches, body, member, related)
        if not segment.parameters:
            if universe is None and _on_member(catalog, namespace, segment, member):
                universe = segment.name
            continue
        if not isinstance(body, SqlBody | SparqlBody):
            continue
        params = {p.name: p for p in segment.parameters}
        valued = [r for r in reaches if r.parameter in params and params[r.parameter].type in _VALUE_PARAMETER_TYPES]
        if not valued and isinstance(body, SparqlBody):
            valued = _undeclared_reach(segment, body, member, related, {r.parameter for r in reaches})
        if not valued:
            fixed = _fixed_condition(segment, entity, member)
            if fixed is not None:  # a condition the definition fixes: its name is the condition, thresholds default
                fragments.append(fixed)
                segments[segment.name] = SegmentRef(segment.name, "", numbers=tuple(fixed[1].parameters))
            else:
                unmatchable[segment.name] = "no_value_parameter"
            continue
        if len(valued) != 1:  # the matcher binds one value per condition; thresholds come with presets and defaults
            unmatchable[segment.name] = "several_value_parameters"
            continue
        reach = valued[0]
        parameter = params[reach.parameter]
        if parameter.type == "entity":
            # Member IRIs: every surface is its own canonical value, the stored spelling is the IRI.
            ref = SegmentRef(
                segment.name, parameter.name, _entity_stored(parameter, (entity_values or {}).get(segment.name, ()))
            )
            value_class = (
                local_name(parameter.entity_class) if parameter.entity_class else f"{segment.name}.{parameter.name}"
            )
            for surface in ref.stored:
                _claim(known, by_class, surface, value_class)
        else:
            ref = SegmentRef(segment.name, parameter.name, _stored(parameter))
            value_class = reach.field if reach.hop is None else f"{reach.hop}.{reach.field}"
            for surface, stored in ref.stored.items():
                canonical = normalize_label(stored)
                if surface == canonical:
                    _claim(known, by_class, canonical, value_class)
                else:
                    synonyms[surface] = canonical
        if reach.hop is None and not segment.matching.triggers:
            dims.setdefault(reach.field, f"{member.name}.{reach.field}")
            dimension_segments[reach.field] = ref
            continue
        # A member-field segment with triggers ("supported by Jane") is a condition on the member itself.
        alias = MEMBER_ALIAS if reach.hop is None else f"h_{reach.hop}"
        joins = () if reach.hop is None else (Join(reach.hop, alias, (), Relationship.ONE_TO_MANY),)
        threshold_filters, thresholds = _thresholds(segment, alias)
        fragment = FragmentMetric(
            name=segment.name,
            joins=joins,
            filters=(Filter(f"{alias}.{reach.field}", reach.op, param=parameter.name), *threshold_filters),
            parameters={parameter.name: _metric_parameter(parameter, value_class), **thresholds},
            presets={k: dict(v) for k, v in segment.presets.items()},
        )
        segments[segment.name] = replace(ref, numbers=tuple(thresholds))
        fragments.append((segment, fragment))
    if entity_values is None:  # the rebuild with the values read (``entity_values``) would say it again
        for name, reason in unmatchable.items():
            logger.info("tier1_segment_not_matchable", segment=name, entity=entity.name, reason=reason)
    measures = _measures(catalog, namespace, member)
    if measures:
        fragments = [(segment, replace(fragment, measures=measures)) for segment, fragment in fragments]
    space = MemberSpace(
        source_table=member.name,
        member_key=f"{MEMBER_ALIAS}.{key}",
        dimensions={name: f"{MEMBER_ALIAS}.{ref.split('.', 1)[1]}" for name, ref in dims.items()},
        subject=tuple(entity.subject),
    )
    definitions = [
        MetricDefinition(
            metric_id=segment.segment_id,
            name=segment.name,
            description=segment.description or "",
            synonyms=list(segment.matching.synonyms),
            triggers=list(segment.matching.triggers),
            data_source_id=member.source.data_source_id,
            fragment=fragment,
            member_space=space,
        )
        for segment, fragment in fragments
    ]
    if not definitions and dimension_segments:
        # Only member-field segments (and a universe): no condition to register, but the member space and its values
        # are all the matcher needs for a count or a list ("how many people are children"). The definition carries the
        # space, the entity's nouns and its dimensions.
        definitions.append(
            MetricDefinition(
                metric_id="",
                name=entity.name,
                data_source_id=member.source.data_source_id,
                member_space=space,
            )
        )
    taken = {d.name for d in definitions} | set(dims) | {universe or ""}
    # What a value or a dimension says: a metric never takes one of its terms over.
    claimed = {_term(" ".join(identifier_words(n))) for n in (*dims, universe or "")}
    claimed |= {_term(v) for v in (*known, *synonyms, *by_class)}
    # What the question says for a segment too: a metric's term one of them says is dropped from the metric.
    spoken = claimed | {_term(" ".join(identifier_words(d.name))) for d in definitions}
    spoken |= {_term(t) for d in definitions for t in (*d.triggers, *d.synonyms)}
    spoken.discard("")
    claimed.discard("")
    metric_conditions: dict[str, MetricRef] = {}
    all_metrics = [
        m for m in _metrics_of(catalog, namespace, member) if _term(" ".join(identifier_words(m.name))) not in claimed
    ]
    candidates = [m for m in _metrics_of(catalog, namespace, member) if m.name not in taken]
    # A term two definitions of the entity say (a segment and a metric, two of either) is no definition's: what
    # is dropped from a metric below is still recorded, so a question that says it is declined, not reinterpreted.
    shared = _shared_terms(
        [
            *(_segment_holder(d) for d in definitions if d.fragment is not None),
            *(_metric_holder(m, claimed) for m in all_metrics),
        ]
    )
    space = replace(space, shared_terms=shared)
    definitions = [replace(d, member_space=space) for d in definitions]
    # A segment or a dimension of the same name keeps it; such a metric stays a call's measure.
    holders = _metric_term_holders(candidates, spoken)
    for metric in candidates:
        definition = _metric_definition(metric, member.source.data_source_id, space, measures, spoken, holders, shared)
        if definition is None:
            continue
        definitions.append(definition)
        metric_conditions[metric.name] = MetricRef(metric.name, _filter_segments(catalog, namespace, metric))
    return MatcherView(
        entity=entity.name,
        backend="graph" if graph else "sql",
        data_source_id=member.source.data_source_id,
        definitions=tuple(definitions),
        values=_with_derived_surfaces(known, synonyms, by_class),
        segments=segments,
        dimension_segments=dimension_segments,
        dimensions=dims,
        universe=universe,
        measures=tuple(measures),
        metric_conditions=metric_conditions,
        segment_terms=segment_terms,
    )


def _segment_holder(d: MetricDefinition) -> TermHolder:
    """The segment a definition stands for, with the phrases it answers to and the class of its value."""
    assert d.fragment is not None  # the caller keeps conditions only
    value_class = next(
        (p.entity_class for p in d.fragment.parameters.values() if p.type is ParamType.ENTITY and p.entity_class), ""
    )
    terms = (_term(t) for t in definition_terms(d.name, d.triggers, d.synonyms))
    return TermHolder("segment", d.name, tuple(t for t in terms if t), value_class)


def _metric_holder(metric: Metric, claimed: set[str]) -> TermHolder:
    """The governed metric with the phrases it answers to: its name and synonyms, less a value's or a dimension's."""
    terms = (
        _term(t) for t in definition_terms(metric.name, (), metric.ai_context.synonyms if metric.ai_context else ())
    )
    return TermHolder("metric", metric.name, tuple(t for t in terms if t and t not in claimed))


def _shared_terms(holders: Iterable[TermHolder]) -> dict[str, tuple[TermHolder, ...]]:
    """Each term two or more different definitions say, with every one that says it, by kind and name.

    One definition listed twice is one definition. Value segments take their value's class into the reading (a phrase
    several of them share is read with the value the question names: "follow" before a topic or before a hobby), so a
    phrase only value segments say is left to that reading; any other pair of definitions is not.
    """
    by_term: dict[str, dict[tuple[str, str], TermHolder]] = {}
    for holder in holders:
        for term in holder.terms:
            by_term.setdefault(term, {})[(holder.kind, holder.name)] = holder
    return {
        term: tuple(said[key] for key in sorted(said))
        for term, said in sorted(by_term.items())
        if len(said) > 1 and not all(h.value_class for h in said.values())
    }


def _with_derived_surfaces(
    known: dict[str, str], synonyms: dict[str, str], by_class: dict[str, dict[str, str]]
) -> MappingValueResolver:
    """The resolver for the view's values: each stored value also answers to the ways a question writes it.

    A question rarely repeats a stored value verbatim ("love songs" for Love Song, "EDM" for "Electronic Dance
    Music (EDM)", "heavy metal" for "Heavy Metal Band"). The fragment route derives those
    surfaces from the values themselves (``value_index.build_resolver``); the governed route reads the very same
    way, so the value index is built by the same code. What the catalog authors state (a value, an alias) always
    outranks a derived surface, and a derived surface two values claim binds neither.
    """
    values_by_class: dict[str, set[object]] = {}
    for canonical, value_class in known.items():
        values_by_class.setdefault(value_class, set()).add(canonical)
    for canonical, classes in by_class.items():
        for value_class in classes:
            values_by_class.setdefault(value_class, set()).add(canonical)
    derived = build_resolver(values_by_class)
    taken = {*known, *synonyms, *by_class}
    out_synonyms = dict(synonyms)
    out_by_class = {surface: dict(per_class) for surface, per_class in by_class.items()}
    for surface, canonical in derived.synonyms.items():
        if surface not in taken and canonical in known:
            out_synonyms[surface] = canonical
    for surface, per_class in derived.by_class.items():
        if surface not in taken:
            out_by_class[surface] = {c: str(v) for c, v in per_class.items()}
    return MappingValueResolver(
        known,
        out_synonyms,
        fold=fold_base_forms,
        by_class=out_by_class,
        short_by_class={s: dict(by) for s, by in derived.short_by_class.items()},
    )


_AGGS = {name: agg for name, row in TABLE.items() if isinstance(agg := composer_agg(row), Agg)}


def _metrics_of(catalog: GovernedObjects, namespace: str, member: Dataset) -> list[Metric]:
    """The entity's governed metrics, by name: on its member dataset, or on a fact dataset that reaches it."""
    out = []
    for metric in sorted(catalog.metrics(namespace), key=lambda m: m.name):
        if not isinstance(metric.measure, AggMeasure) or metric.dataset is None:
            continue
        if metric.dataset != member.name and not _reaches_member(catalog, namespace, metric.dataset, member.name):
            continue
        out.append(metric)
    return out


def _measures(catalog: GovernedObjects, namespace: str, member: Dataset) -> dict[str, MetricMeasure]:
    """The entity's governed metrics, by name, as measures.

    The matcher reads only the name and the aggregate; the call names the metric, which its back end evaluates.
    """
    out: dict[str, MetricMeasure] = {}
    for metric in _metrics_of(catalog, namespace, member):
        assert isinstance(metric.measure, AggMeasure)  # _metrics_of keeps aggregate measures only
        out[metric.name] = MetricMeasure(metric.name, _AGGS[metric.measure.agg], column=metric.measure.field)
    return out


def _strip_punct(word: str) -> str:
    """``word`` without leading/trailing punctuation, ASCII or Unicode (as the matcher strips a sentence's words)."""
    punct = [c in string.punctuation or unicodedata.category(c).startswith("P") for c in word]
    if all(punct):
        return ""
    return word[punct.index(False) : len(word) - punct[::-1].index(False)]


def _term(text: str) -> str:
    """A phrase as the matcher compares it: folded like a value label, each word without its punctuation."""
    return " ".join(w for w in map(_strip_punct, normalize_label(text).split()) if w)


def _metric_term_holders(metrics: Iterable[Metric], spoken: frozenset[str] | set[str]) -> dict[str, dict[str, bool]]:
    """Which governed metrics say each term: term -> {metric name: whether it is that metric's own name}.

    A metric whose own name is ``spoken`` by a segment, a value or a dimension is no definition (it stays a measure),
    so what it lists says nothing.
    """
    holders: dict[str, dict[str, bool]] = {}
    for metric in metrics:
        name = _term(" ".join(identifier_words(metric.name)))
        if name in spoken:
            continue
        holders.setdefault(name, {})[metric.name] = True
        for synonym in metric.ai_context.synonyms if metric.ai_context else ():
            if _term(synonym) and _term(synonym) != name:
                holders.setdefault(_term(synonym), {}).setdefault(metric.name, False)
    return holders


def _metric_definition(
    metric: Metric,
    data_source_id: str,
    space: MemberSpace,
    measures: Mapping[str, MetricMeasure],
    spoken: frozenset[str] | set[str] = frozenset(),
    holders: Mapping[str, Mapping[str, bool]] | None = None,
    shared: Mapping[str, Sequence[TermHolder]] | None = None,
) -> MetricDefinition | None:
    """A governed metric as a condition with no value, named by its name and its ``aiContext.synonyms``.

    It carries the entity's measures like every condition, so a matcher that also names the metric as the measure
    ("measure": the metric) grounds; the composer refuses any other measure beside it.

    A term of the metric that is also ``spoken`` for a segment (a trigger or synonym), a value (a label or synonym) or
    a dimension of the view is dropped with a warning, so "what is the jazz" stays the segment's value. A metric whose
    own name is such a term (the matcher always reads a definition's name) is no definition: it stays a measure.

    A term another governed metric says too (``holders``) is dropped the same way, so a synonym never shapes the wrong
    metric; a metric's own name is the exception, it always beats another metric's synonym. Two metrics of one name
    leave both as measures.

    What is dropped is not forgotten: ``shared`` (``MemberSpace.shared_terms``) holds every term two definitions say,
    and the warning names the others that say it.
    """
    name = " ".join(identifier_words(metric.name))

    def also_said_by(term: str) -> list[str]:
        return [
            f"{h.kind} {h.name}"
            for h in (shared or {}).get(_term(term), ())
            if (h.kind, h.name) != ("metric", metric.name)
        ]

    def rivals(term: str) -> dict[str, bool]:
        return {m: is_name for m, is_name in (holders or {}).get(term, {}).items() if m != metric.name}

    if _term(name) in spoken or any(rivals(_term(name)).values()):
        logger.warning(
            "governed_metric_term_dropped",
            metric=metric.name,
            term=name,
            matcher_definition=False,
            candidates=also_said_by(name),
        )
        return None
    synonyms = []
    for s in dict.fromkeys((*(metric.ai_context.synonyms if metric.ai_context else ()), name)):
        if s and (_term(s) in spoken or (_term(s) != _term(name) and rivals(_term(s)))):
            logger.warning(
                "governed_metric_term_dropped",
                metric=metric.name,
                term=s,
                matcher_definition=True,
                candidates=also_said_by(s),
            )
        elif s:
            synonyms.append(s)
    return MetricDefinition(
        metric_id=metric.metric_id,
        name=metric.name,
        description=metric.description or "",
        synonyms=synonyms,
        data_source_id=data_source_id,
        fragment=FragmentMetric(name=metric.name, joins=(), filters=(), parameters={}, measures=dict(measures)),
        member_space=space,
    )


def _filter_value(parameter: Parameter | None, value: Decimal | str) -> object:
    """Restore a numeric binding for the wire. Unrepresentable text receives the route's typed refusal."""
    if parameter is None or parameter.type != "number":
        return value
    try:
        number = exact_number(value, parameter.name)
    except ModelError:
        return str(value)
    if number == number.to_integral_value():
        limit = sys.get_int_max_str_digits()
        return str(value) if limit and number.adjusted() >= limit else int(number)
    encoded = float(number)
    return encoded if Decimal(str(encoded)) == number else str(value)


def _filter_segments(
    catalog: GovernedObjects, namespace: str, metric: Metric
) -> tuple[tuple[str, Mapping[str, object]], ...] | None:
    """The metric's filters as call segments (name, values); None when it has none or one the caller cannot read."""
    if not metric.filters:
        return None
    listed = catalog.segments(namespace)
    by_id = {s.segment_id: s for s in listed}
    out = []
    for f in metric.filters:
        segment = by_id.get(f.segment_id)
        if segment is None:
            matches = [s for s in listed if s.name == f.segment_id]
            if len(matches) != 1:
                return None
            segment = matches[0]
        parameters = {p.name: p for p in segment.parameters}
        out.append((segment.name, {k: _filter_value(parameters.get(k), v) for k, v in f.values.items()}))
    return tuple(out)


def _on_member(catalog: GovernedObjects, namespace: str, segment: Segment, member: Dataset) -> bool:
    """Whether every condition of ``segment`` is on the member itself (no fact)."""
    body = segment.body
    if isinstance(body, SqlBody):
        return (segment.scope.dataset or member.name) == member.name
    if isinstance(body, SparqlBody):
        return all(t.s.kind == "var" and t.s.value == body.member_variable for t in body.pattern)
    return False


def _segments_of(catalog: GovernedObjects, namespace: str, entity: Entity, member: Dataset) -> Iterable[Segment]:
    """The entity's segments: scoped to it, to its member dataset, or to a dataset that reaches it."""
    # By name: the matcher is order-sensitive, and stored ids are minted in import order, so two catalogs with the same
    # segments must hand them over in the same order.
    for segment in sorted(catalog.segments(namespace), key=lambda s: s.name):
        scope = segment.scope
        if scope.entity_id is not None:
            if scope.entity_id == entity.entity_id:
                yield segment
        elif scope.dataset == member.name or _reaches_member(catalog, namespace, scope.dataset or "", member.name):
            yield segment
