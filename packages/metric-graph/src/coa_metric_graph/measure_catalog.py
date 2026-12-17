# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Admit the measure catalog and requests, and apply the static declaration checks from source policy."""

from __future__ import annotations

from decimal import Decimal, Overflow
from pathlib import Path
from typing import cast

from coa_metric_graph.admission import keys, mapping, read_json, sequence, text
from coa_metric_graph.measure_cohort import same_member
from coa_metric_graph.measure_filters import (
    NUMERIC,
    ROW_FILTER_DATATYPES,
    filterable_fields,
    hop,
    is_comparison,
    metric_filters,
    ordered,
    query_filters,
    read_query_filters,
    subject,
)
from coa_metric_graph.measure_models import (
    DUPLICATE_SENSITIVE,
    VALUE_AGGREGATES,
    Aggregate,
    Dimension,
    Filterable,
    Hop,
    Join,
    Measure,
    MeasureCatalog,
    MeasureRead,
    MeasureSpec,
    PathFilter,
    PendingDecision,
    SegmentLogic,
    TimeField,
    TimeWindow,
    known_logic,
    located,
    pointer,
)
from coa_metric_graph.measure_time import (
    as_of_predicate,
    bucketed,
    check_time_dimensions,
    metric_time,
    range_entry,
    time_dimension,
    time_fields,
    time_window,
)
from coa_metric_graph.models import AdmissionError, Catalog, Condition, Metric, PredicatePolicy, Source
from coa_metric_graph.shared_options import filter_options, request_validation
from coa_metric_graph.shared_options import segment_options as options
from coa_metric_graph.values import bind, valid_iri

XSD = "http://www.w3.org/2001/XMLSchema#"
EXACT_DATATYPES = frozenset({XSD + "decimal", XSD + "integer"})
INEXACT_DATATYPES = frozenset({XSD + "double", XSD + "float"})
AGGREGATES = ("SUM", "AVG", "MIN", "MAX", "COUNT_FACTS", "COUNT_DISTINCT", "MEMBER_COUNT")
MEMBER_COUNT = Measure(name="member_count", aggregate="MEMBER_COUNT")
MAX_SEGMENTS = 8  # the default ceiling on a call's segment conditions; a catalog may set 1..MAX_SEGMENT_CEILING
MAX_SEGMENT_CEILING = 64


def scale(raw: dict[str, object], name: str) -> int | None:
    """Admit an optional nonnegative decimal scale."""
    value = raw.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 30:
        raise AdmissionError("definition", "bad_definition", f"{name} must be an integer from 0 to 30")
    return value


MEASURE_MEMBERS = {
    *("aggregate", "dataset", "fact", "value", "key", "valueScale", "scale", "filters", "segmentFilters"),
    *("timeDimension", "timezone", "timeSemantics", "defaultTimeGrain", "allowedDimensions", "grain", "fieldOn"),
    "allowedFilters",
}


def measure_shape(at: str, value: object) -> tuple[dict[str, object], Aggregate]:
    """The measure's members and aggregate; the aggregate decides which of value and key it needs."""
    with located(at, "measure.members"):
        raw = mapping(value, "definition")
        keys(raw, {"aggregate"}, MEASURE_MEMBERS, "definition")
    aggregate = raw["aggregate"]
    with located(f"{at}/aggregate", "measure.aggregate"):
        if aggregate not in AGGREGATES:
            raise AdmissionError("definition", "bad_definition", "Unsupported measure aggregate")
    needs = {"value"} if aggregate in VALUE_AGGREGATES else {"key"} if aggregate == "COUNT_DISTINCT" else set()
    with located(f"{at}/fact", "measure.fact"):
        if "fact" not in raw and aggregate == "COUNT_FACTS":
            raise AdmissionError("definition", "bad_definition", "Counting a member dataset's rows is member_count")
        if "fact" in raw and aggregate == "MEMBER_COUNT":
            raise AdmissionError("definition", "bad_definition", "A member count counts members, not facts")
    with located(at, "measure.value-or-key"):
        if {field for field in ("value", "key") if field in raw} != needs:
            raise AdmissionError(
                "definition", "bad_definition", "The aggregate's value or key field is missing or extra"
            )
    return raw, cast(Aggregate, aggregate)


def located_iri(at: str, raw: dict[str, object], field: str) -> str | None:
    """An optional IRI member of a measure."""
    if field not in raw:
        return None
    with located(f"{at}/{field}", "measure.iri"):
        return valid_iri(raw[field])


MAX_HOPS = 8


def located_text(at: str, raw: dict[str, object], field: str) -> str | None:
    """An optional text member of a measure."""
    if field not in raw:
        return None
    with located(f"{at}/{field}", "measure.text"):
        return text(raw[field], "definition")


def field_dataset(name: str, declared: str | None = None) -> str | None:
    """A field's fact dataset: the declared one, else a dotted name's prefix ("orders.amount"); None when unscoped."""
    return declared or (name.partition(".")[0] if "." in name else None)


def on_fact(item: Measure, dataset: str | None, subject: str) -> bool:
    """Whether a declared field can be read for the measure: on the member, unscoped, or from its own fact dataset."""
    return subject == "member" or item.dataset is None or dataset is None or dataset == item.dataset


def located_path(at: str, raw: dict[str, object]) -> tuple[Hop, ...]:
    """The fact path: one predicate (?member <fact> ?f), or the hops away from the member, each maybe inverse."""
    if "fact" not in raw:
        return ()
    with located(f"{at}/fact", "measure.fact"):
        value = raw["fact"]
        if isinstance(value, str):
            return (Hop(predicate=valid_iri(value)),)
        if not sequence(value, "definition"):
            raise AdmissionError("definition", "bad_definition", f"A fact path has 1 to {MAX_HOPS} hops")
    return located_hops(f"{at}/fact", value, "measure.fact")


def located_hops(at: str, value: object, rule: str) -> tuple[Hop, ...]:
    """At most MAX_HOPS hops, each refused at its own index."""
    with located(at, rule):
        hops = sequence(value, "definition")
        if len(hops) > MAX_HOPS:
            raise AdmissionError("definition", "bad_definition", f"A path has at most {MAX_HOPS} hops")
    return tuple(located_hop(f"{at}/{index}", item, rule) for index, item in enumerate(hops))


def located_hop(at: str, value: object, rule: str) -> Hop:
    """One located hop."""
    with located(at, rule):
        return hop(value)


def located_scale(at: str, raw: dict[str, object], field: str) -> int | None:
    """An optional scale member of a measure."""
    with located(f"{at}/{field}", "measure.scale"):
        return scale(raw, field)


def measure(name: str, value: object) -> Measure:
    """Admit one measure; a refusal names the offending element and the rule."""
    at = pointer("measures", name)
    raw, aggregate = measure_shape(at, value)
    return Measure(
        name=name,
        aggregate=aggregate,
        value_scale=located_scale(at, raw, "valueScale"),
        scale=located_scale(at, raw, "scale"),
        fact_path=located_path(at, raw),
        dataset=located_text(at, raw, "dataset"),
        value=located_iri(at, raw, "value"),
        key=located_iri(at, raw, "key"),
    ).model_copy(
        update={
            **metric_filters(raw, at),
            **metric_time(raw, at),
            **allowed_dimensions(raw, at),
            **grain(raw, at),
            **allowed_filters(raw, at),
        }
    )


def grain(raw: dict[str, object], at: str) -> dict[str, object]:
    """The measure's grain (FACT or MEMBER) and the side its measured field is on (fact or member)."""
    with located(f"{at}/grain", "measure.grain"):
        if raw.get("grain", "FACT") not in {"FACT", "MEMBER"}:
            raise AdmissionError("definition", "bad_definition", "A measure's grain is FACT or MEMBER")
    with located(f"{at}/fieldOn", "measure.field-on"):
        side = subject({"subject": raw.get("fieldOn", "fact")}, "fact")
    return {"grain": raw.get("grain", "FACT"), "field_on": side}


def allowed_dimensions(raw: dict[str, object], at: str) -> dict[str, object]:
    """The metric's allowedDimensions: a list of dimension names."""
    with located(f"{at}/allowedDimensions", "measure.allowed-dimensions"):
        names = sequence(raw.get("allowedDimensions", []), "definition")
        return {"allowed_dimensions": tuple(text(name, "definition") for name in names)}


def allowed_filters(raw: dict[str, object], at: str) -> dict[str, object]:
    """The metric's allowedFilters: a list of declared field names."""
    with located(f"{at}/allowedFilters", "measure.allowed-filters"):
        names = sequence(raw.get("allowedFilters", []), "definition")
        return {"allowed_filters": tuple(text(name, "definition") for name in names)}


def check_allowed_filters(catalog: MeasureCatalog) -> None:
    """A metric's allowedFilters names declared fields only."""
    declared = {item.name for item in (*catalog.fields, *catalog.filterable)}
    for item in catalog.measures:
        with located(pointer("measures", item.name, "allowedFilters"), "measure.allowed-filters"):
            if not set(item.allowed_filters) <= declared:
                raise AdmissionError("definition", "bad_definition", "allowedFilters names an undeclared field")


def check_allowed_dimensions(catalog: MeasureCatalog) -> MeasureCatalog:
    """A metric's list only narrows: every name is a declared dimension or time field.

    A metric that names another is refused alone, when it is read; the catalog and its other metrics load.
    """
    declared = {item.name for item in catalog.dimensions} | {item.name for item in catalog.time_fields}
    refusal = "allowedDimensions names an undeclared dimension"
    measures = tuple(
        item if set(item.allowed_dimensions) <= declared else item.model_copy(update={"refusal": refusal})
        for item in catalog.measures
    )
    return catalog.model_copy(update={"measures": measures})


def member_class(raw: dict[str, object]) -> str | None:
    """The entity's class IRI, located when it is refused."""
    if "memberClass" not in raw:
        return None
    with located(pointer("memberClass"), "catalog.member-class"):
        return valid_iri(raw["memberClass"])


def load_measure_catalog(path: str | Path) -> MeasureCatalog:
    """Read a strict measure catalog; member_count is a protected built-in."""
    raw = mapping(read_json(path, "import"), "definition")
    with located("", "catalog.members"):
        keys(
            raw,
            {"measures"},
            {
                "measures",
                "dimensions",
                "filterable",
                "fields",
                "timeFields",
                "relationships",
                "maxSegments",
                "memberClass",
                "entity",
            },
            "definition",
        )
        listed = mapping(raw["measures"], "definition")
    with located(pointer("measures", MEMBER_COUNT.name), "measure.builtin"):
        if MEMBER_COUNT.name in listed:
            raise AdmissionError("definition", "bad_definition", "member_count is a protected built-in")
    measures = tuple(measure(name, value) for name, value in listed.items())
    dimensions = tuple(
        dimension_entry(name, value) for name, value in mapping(raw.get("dimensions", {}), "definition").items()
    )
    catalog = MeasureCatalog(
        measures=(*measures, MEMBER_COUNT),
        dimensions=dimensions,
        filterable=filterable_fields(raw),
        fields=filterable_fields(raw, "fields"),
        time_fields=time_fields(raw),
        relationships=relationships(raw),
        joins=dataset_joins(raw),
        max_segments=max_segments(raw),
        member_class=member_class(raw),
        **({"entity": text(raw["entity"], "definition")} if "entity" in raw else {}),
    )
    check_time_dimensions(catalog)
    check_allowed_filters(catalog)
    return check_allowed_dimensions(catalog)


def dimension_entry(name: str, value: object) -> Dimension:
    """A declared dimension {predicate, subject?}: a member triple by default, or a triple on the fact."""
    at = pointer("dimensions", name)
    with located(at, "dimension"):
        raw = mapping(value, "definition")
        keys(raw, {"predicate"}, {"predicate", "subject", "through", "path", "dataset"}, "definition")
        predicate = valid_iri(raw["predicate"])
        through = valid_iri(raw["through"]) if "through" in raw else None
        path = located_hops(f"{at}/path", raw.get("path", []), "dimension.path")
        dataset = text(raw["dataset"], "definition") if "dataset" in raw else None
    with located(f"{at}/subject", "dimension.subject"):
        side = subject(raw, "member")
    return Dimension(name=name, predicate=predicate, subject=side, through=through, path=path, dataset=dataset)


RESERVED_SEGMENT_MEMBERS: frozenset[str] = frozenset()  # polarity is served
RESERVED_REQUEST_MEMBERS = frozenset({"orderBy", "limit"})


def refuse_reserved(raw: dict[str, object], reserved: frozenset[str]) -> None:
    """Reserved members are recognised and refused, never treated as unknown."""
    if reserved & raw.keys():
        raise AdmissionError("request_shape", "unsupported_feature", "A reserved request member is not supported")


def segment_entry(value: object) -> dict[str, object]:
    """The request_shape checks for one segment entry {segment, preset?, params?}."""
    raw = mapping(value, "request_shape")
    refuse_reserved(raw, RESERVED_SEGMENT_MEMBERS)
    keys(raw, {"segment"}, {"segment", "params", "preset", "polarity"}, "request_shape")
    text(raw["segment"], "request_shape")
    polarity_of(raw)
    mapping(raw.get("params", {}), "request_shape")
    return raw


def segment_reference(catalog: Catalog, measures: MeasureCatalog, raw: dict[str, object]) -> Metric:
    """Resolve a segment name and preset; a measure named in a segment slot is the wrong kind."""
    name = cast(str, raw["segment"])
    fragments = {item.name: item for item in catalog.metrics}
    if name not in fragments:
        if name in {item.name for item in measures.measures}:
            raise AdmissionError("references", "wrong_kind", "A metric is named where a segment is expected")
        raise AdmissionError("references", "unknown_metric", "The selected segment is not declared")
    fragment = fragments[name]
    if "preset" in raw and text(raw["preset"], "references") not in {preset.name for preset in fragment.presets}:
        raise AdmissionError("references", "unknown_preset", "The selected preset is not declared")
    if cast(dict[str, object], raw.get("params", {})).keys() - {item.name for item in fragment.parameters}:
        raise AdmissionError("request_shape", "undeclared_field", "A parameter is not declared by the segment")
    return fragment


def max_segments(raw: dict[str, object]) -> int:
    """The catalog's ceiling on a call's segment conditions: an integer from 1 to MAX_SEGMENT_CEILING."""
    if "maxSegments" not in raw:
        return MAX_SEGMENTS
    with located("/maxSegments", "catalog.max-segments"):
        value = raw["maxSegments"]
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_SEGMENT_CEILING:
            raise AdmissionError("definition", "bad_definition", f"maxSegments must be from 1 to {MAX_SEGMENT_CEILING}")
        return value


def segment_entries(raw_segments: object, limit: int = MAX_SEGMENTS) -> list[dict[str, object]]:
    """All segment entries pass their shape checks before any reference is resolved."""
    segments = sequence(raw_segments, "request_shape")
    if len(segments) > limit:
        raise AdmissionError("request_shape", "unsupported_composition", f"At most {limit} segments are supported")
    return [segment_entry(value) for value in segments]


def allow_exclusion() -> bool:
    """COA_ALLOW_EXCLUSION through the shared reading: unset or blank is on; off/false/0/no off."""
    return options.exclusion_allowed()


def polarity_of(raw: dict[str, object]) -> str:
    """INCLUDE or EXCLUDE from the case-sensitive Smithy values include and exclude; absent or null is INCLUDE."""
    try:
        return options.polarity(raw.get("polarity"), "wire")
    except options.SegmentOptionError as error:
        raise AdmissionError("request_shape", error.code, "polarity must be include or exclude") from None


def check_exclusion(entries: list[dict[str, object]], logic: SegmentLogic) -> tuple[int, ...]:
    """The excluded segments: only inside AND, beside an included segment, with the flag on."""
    excluded = tuple(index for index, entry in enumerate(entries) if polarity_of(entry) == "EXCLUDE")
    if excluded and not allow_exclusion():  # only an exclusion is refused while off; include is answered
        raise AdmissionError("request_shape", "unsupported_feature", "Exclusion is turned off")
    if excluded and (logic == "OR" or len(excluded) == len(entries)):
        raise AdmissionError(
            "request_shape", "unsupported_feature", "An exclusion needs an AND group with an included segment"
        )
    return excluded


Groups = tuple[tuple[SegmentLogic, tuple[int, ...]], ...]
Combination = tuple[list[dict[str, object]], SegmentLogic, Groups, tuple[int, ...]]


def segment_combination(raw: dict[str, object], limit: int) -> Combination:
    """The caller's segments as one list (top level, then each group's), the top logic, the groups and the exclusions.

    The shared validator already ran at admission; these checks keep the graph read typed on its own.
    """
    entries = segment_entries(raw["segments"], limit)
    logic = known_logic(segment_logic(raw))
    if "segmentGroups" not in raw:
        return entries, logic, (), check_exclusion(entries, logic)
    groups: list[tuple[SegmentLogic, tuple[int, ...]]] = []
    for value in sequence(raw["segmentGroups"], "request_shape"):
        group = mapping(value, "request_shape")
        keys(group, {"logic", "segments"}, {"logic", "segments"}, "request_shape")
        members = segment_entries(group["segments"], limit)
        group_logic = known_logic(segment_logic({"segmentLogic": group["logic"]}))
        if len(members) < 2 or group_logic == logic:
            raise AdmissionError(
                "request_shape", "unsupported_composition", "A group is two or more segments, other logic"
            )
        groups.append((group_logic, tuple(range(len(entries), len(entries) + len(members)))))
        entries = entries + members
    if not groups or len(entries) > limit:
        raise AdmissionError("request_shape", "unsupported_composition", f"At most {limit} segments are supported")
    excluded = tuple(index for index, entry in enumerate(entries) if polarity_of(entry) == "EXCLUDE")
    if excluded and not allow_exclusion():
        raise AdmissionError("request_shape", "unsupported_feature", "Exclusion is turned off")
    grouped = {index for _, indices in groups for index in indices}
    levels = [
        (logic, tuple(i for i in range(len(entries)) if i not in grouped), bool(groups)),
        *((group_logic, indices, False) for group_logic, indices in groups),
    ]
    for level_logic, indices, has_group in levels:  # each level's segments, by their indices in ``entries``
        negated = [i for i in indices if i in excluded]
        if negated and (level_logic == "OR" or (len(negated) == len(indices) and not has_group)):
            raise AdmissionError(
                "request_shape", "unsupported_feature", "An exclusion needs an AND group with an included segment"
            )
    return entries, logic, tuple(groups), excluded


def segment_logic(raw: dict[str, object]) -> SegmentLogic:
    """The flat group's logic through the shared reading, seam spelling; absent or null is AND."""
    try:
        return cast(SegmentLogic, options.segment_logic(raw.get("segmentLogic"), "seam"))
    except options.SegmentOptionError as error:
        raise AdmissionError("request_shape", error.code, "segmentLogic must be AND or OR") from None


def selected_measure(catalog: Catalog, measures: MeasureCatalog, raw_metrics: object) -> Measure:
    """Exactly one requested metric, which must be a declared measure; a segment there is the wrong kind."""
    metrics = sequence(raw_metrics, "request_shape")
    if len(metrics) != 1:
        raise AdmissionError("request_shape", "unsupported_composition", "Exactly one metric per request")
    name = text(metrics[0], "request_shape")
    found = [item for item in measures.measures if item.name == name]
    if found and found[0].refusal is not None:
        with located(pointer("measures", name, "allowedDimensions"), "measure.allowed-dimensions"):
            raise AdmissionError("definition", "bad_definition", found[0].refusal)
    if found:
        return found[0]
    if name in {item.name for item in catalog.metrics}:
        raise AdmissionError("references", "wrong_kind", "A segment is named where a metric is expected")
    raise AdmissionError("references", "unknown_metric", "The selected metric is not declared")


def group_entry(raw_group_by: object) -> tuple[str, str | None] | None:
    """At most one grouping entry {field, grain?} per read."""
    if raw_group_by is None:
        return None
    entries = sequence(raw_group_by, "request_shape")
    if len(entries) != 1:
        raise AdmissionError("request_shape", "unsupported_feature", "Exactly one grouping dimension is supported")
    raw = mapping(entries[0], "request_shape")
    keys(raw, {"field"}, {"field", "grain"}, "request_shape")
    grain = text(raw["grain"], "request_shape") if "grain" in raw else None
    return text(raw["field"], "request_shape"), grain


def relationships(raw: dict[str, object]) -> tuple[str, ...] | None:
    """The catalog's declared join predicates, or None when it declares none."""
    if "relationships" not in raw:
        return None
    with located("/relationships", "relationships"):
        entries = sequence(raw["relationships"], "definition")
    return tuple(relationship(item, pointer("relationships", str(index))) for index, item in enumerate(entries))


def relationship(item: object, at: str) -> str:
    """One join: a predicate IRI, or a dataset join {predicate, from, to}; either way its predicate."""
    with located(at, "relationships"):
        if not isinstance(item, dict):
            return valid_iri(item)
        keys(item, {"predicate", "from", "to"}, {"predicate", "from", "to"}, "definition")
        text(item["from"], "definition")
        text(item["to"], "definition")
        return valid_iri(item["predicate"])


def dataset_joins(raw: dict[str, object]) -> tuple[Join, ...]:
    """The relationships declared as dataset joins (already admitted by relationships)."""
    entries = raw.get("relationships", [])
    return tuple(
        Join(predicate=item["predicate"], from_dataset=item["from"], to_dataset=item["to"])
        for item in cast(list[dict[str, str]], entries)
        # relationships also holds IRI strings, so the cast is too narrow and this filter does real work (rps).
        if isinstance(item, dict)  # type: ignore[redundant-expr]
    )


def unreachable(message: str) -> AdmissionError:
    """No declared relationship path."""
    return AdmissionError("composition", "unreachable_dimension", message)


def check_reach(catalog: MeasureCatalog, item: Measure, dimension: Dimension | None) -> Dimension | None:
    """Joins come only from declared relationships: the measure's fact hop, and the dimension's hop, if any."""
    declared = catalog.relationships
    if declared is None:
        return dimension
    if any(step.predicate not in declared for step in item.fact_path):
        raise unreachable("The metric's base dataset has no declared relationship to the entity")
    hops = [dimension.through] if dimension is not None and dimension.through is not None else []
    hops += [step.predicate for step in (dimension.path if dimension is not None else ())]
    if dimension is not None and any(predicate not in declared for predicate in hops):
        return dimension.model_copy(update={"reachable": False})
    return dimension


def selected_dimension(
    catalog: MeasureCatalog, item: Measure, entry: tuple[str, str | None] | None
) -> Dimension | None:
    """A declared dimension, or a declared time field at a grain; a grain on any other field is a mismatch."""
    if entry is None:
        return None
    name, grain = entry
    times = {field.name: field for field in catalog.time_fields}
    found = [dimension for dimension in catalog.dimensions if dimension.name == name]
    if not found and name not in times:
        raise AdmissionError("query_semantics", "undeclared_dimension", "The grouping field is not a dimension")
    if item.allowed_dimensions and name not in item.allowed_dimensions:
        raise AdmissionError("query_semantics", "undeclared_dimension", "The metric does not allow this dimension")
    origin = field_dataset(name, found[0].dataset if found else None)
    if not on_fact(item, origin, found[0].subject if found else "fact"):
        raise unreachable("The grouping field is on another fact dataset than the metric's")
    if name in times:
        return time_dimension(times[name], item, grain)
    if grain is not None:
        raise AdmissionError("query_semantics", "grain_mismatch", "The grouping field is not a time field")
    return found[0]


def member_base(item: Measure, dimension: Dimension | None, filters: list[object]) -> None:
    """A measure on the member's own dataset has no fact: no fact-side dimension, filter or time."""
    if item.fact_path or item.aggregate == "MEMBER_COUNT":
        return
    facts = (dimension is not None and dimension.subject == "fact") or bool(filters) or item.time_dimension is not None
    if facts or any(entry.subject == "fact" for entry in item.filters):
        raise AdmissionError("query_semantics", "unsupported_feature", "A member-dataset measure has no fact side")


REQUEST_MEMBERS = {"segments", "segmentLogic", "segmentGroups", "metrics", "groupBy", "filters", "timeRange"}


def mandatory_conditions(catalog: Catalog, item: Measure) -> tuple[Condition, ...]:
    """The metric's mandatory member filters as bound segments; a request cannot remove them."""
    fragments = {fragment.name: fragment for fragment in catalog.metrics}
    if any(entry.segment not in fragments for entry in item.segment_filters):
        raise AdmissionError("definition", "bad_definition", "A mandatory filter names an undeclared segment")
    return tuple(bind(fragments[entry.segment], dict(entry.params), entry.preset) for entry in item.segment_filters)


def significant_digits(value: object) -> int:
    """The significant digits of a request number: sign, point and leading and trailing zeros do not count."""
    number = Decimal(str(value)) if isinstance(value, float) else Decimal(cast(int | Decimal, value))
    try:
        digits = number.normalize().as_tuple().digits if number.is_finite() else ()
    except Overflow as error:  # JSON 1e99999999999: past the decimal exponent range
        raise AdmissionError("binding", "resource_limit", "A number exceeds the decimal exponent range") from error
    return len(digits) or 1


def check_digits(source: Source | None, entries: list[dict[str, object]], filters: list[object]) -> None:
    """Segment parameters and filter values within the source's declared significant digits."""
    limit = source.significant_digits if source is not None else None
    if limit is None:
        return
    params = [
        request_validation.stated_operator(raw)[1]
        for entry in entries
        for raw in cast(dict[str, object], entry.get("params", {})).values()
    ]
    values = [item for value in params for item in (value if isinstance(value, list) else [value])]
    filtered = [value for item in filters for value in cast(filter_options.Filter, item).values]
    numbers = [item for item in values + filtered if is_number(item)]
    if any(significant_digits(item) > limit for item in numbers):
        raise AdmissionError("binding", "out_of_bounds", f"A number has more than {limit} significant digits")


def is_number(value: object) -> bool:
    """Whether a request value is a number (never a boolean)."""
    return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def check_local_times(
    source: Source | None, measures: MeasureCatalog, timed: TimeWindow | None, dimension: Dimension | None
) -> None:
    """On a source that stores dateTime as UTC instants, local wall-clock values are not queryable."""
    if source is None or source.datetime_storage != "utc":
        return
    local = {field.name for field in measures.time_fields if field.local_values}  # grains: every local field
    grouped = dimension is not None and dimension.grain is not None and dimension.name in local
    if (timed is not None and timed.form == "local") or grouped:  # a range in UTC is read as instants
        raise PendingDecision("query_semantics", "QD-2", "The source stores dateTime as UTC: local times are lost")


def resolve_request(
    catalog: Catalog, measures: MeasureCatalog, request: object, source: Source | None = None
) -> MeasureRead:
    """Validate a strict measure request {segments, metrics, groupBy?, filters?, timeRange?}."""
    raw = mapping(request, "request_shape")
    refuse_reserved(raw, RESERVED_REQUEST_MEMBERS)
    keys(raw, {"segments", "metrics"}, REQUEST_MEMBERS, "request_shape")
    entries, logic, groups, excluded = segment_combination(raw, measures.max_segments)  # typed past admission
    window = range_entry(raw["timeRange"]) if "timeRange" in raw else None
    chosen = selected_measure(catalog, measures, raw["metrics"])
    if chosen.grain == "MEMBER":
        raise AdmissionError("request_shape", "unsupported_feature", "Member-grain measures are not served")
    fragments = [segment_reference(catalog, measures, entry) for entry in entries]
    dimension = check_reach(measures, chosen, selected_dimension(measures, chosen, group_entry(raw.get("groupBy"))))
    if dimension is not None and dimension.subject == "fact" and chosen.aggregate == "MEMBER_COUNT":
        raise AdmissionError("query_semantics", "unsupported_feature", "Member counts group by member dimensions")
    if source is not None and dimension is not None:  # the dimension's fan-out before filters and time, as on SQL
        dimension_is_multi_valued(source, chosen, dimension)
    listed = set(chosen.allowed_filters)  # the metric's list only narrows the filterable fields
    admitted = tuple(
        item
        for item in measures.filterable
        if (not listed or item.name in listed) and on_fact(chosen, field_dataset(item.name, item.dataset), item.subject)
    )
    filters = read_query_filters(raw.get("filters"), admitted)  # the one shared validator
    path = ordered(chosen.filters + query_filters(admitted, filters))
    check_filter_paths(measures, source, path)
    member_base(chosen, dimension, filters)
    as_of = as_of_predicate(measures, chosen, dimension is not None)
    timed = time_window(measures, chosen, window)
    if dimension is not None and dimension.grain is not None:
        times = {field.name: field for field in measures.time_fields}
        dimension = bucketed(dimension, times[dimension.name], chosen, timed)
    check_local_times(source, measures, timed, dimension)
    conditions = tuple(
        bind(fragment, cast(dict[str, object], entry.get("params", {})), cast(str | None, entry.get("preset")))
        for fragment, entry in zip(fragments, entries, strict=True)
    )
    if conditions:  # one member identity on every read, as on counts and members, of the read's entity
        same_member(conditions, measures.entity)
    check_digits(source, entries, filters)
    return MeasureRead(
        measure=chosen,
        dimension=dimension,
        conditions=conditions + mandatory_conditions(catalog, chosen),
        filters=path,
        time_window=timed,
        as_of_predicate=as_of,
        segment_logic=logic,
        segment_group=len(conditions),
        excluded=excluded,
        segment_groups=groups,
        member_class=measures.member_class,
    )


def declaration(source: Source, predicate: str) -> PredicatePolicy:
    """The source's declaration for a predicate; an undeclared predicate has no cardinality."""
    found = [item for item in source.predicate_policy if item.predicate == predicate]
    return found[0] if found else PredicatePolicy(predicate=predicate)


def fan_out(message: str) -> AdmissionError:
    """Refuse a read whose path could fan out under the declared cardinality."""
    return AdmissionError("composition", "fan_out_refused", message)


def value_datatypes(source: Source, item: Measure) -> tuple[str, ...]:
    """A value aggregate needs a functional, numerically typed value; SUM/AVG need an exact type."""
    policy = declaration(source, cast(str, item.value))
    if not policy.functional:
        raise fan_out("The measured value predicate is not declared functional")
    datatypes = policy.datatypes
    if not datatypes or not set(datatypes) <= EXACT_DATATYPES | INEXACT_DATATYPES:
        raise PendingDecision("composition", "QD-1", "The measured value has no declared numeric datatype")
    if item.aggregate in DUPLICATE_SENSITIVE and set(datatypes) & INEXACT_DATATYPES:
        raise AdmissionError("composition", "inexact_measure_type", "SUM and AVG over inexact types are refused")
    return datatypes


def key_identity(source: Source, item: Measure) -> tuple[bool, str | None]:
    """COUNT DISTINCT of a key needs IRI identity or exactly one declared datatype."""
    policy = declaration(source, cast(str, item.key))
    if policy.iri_valued:
        return True, None
    if len(policy.datatypes) == 1:
        return False, policy.datatypes[0]
    raise PendingDecision("composition", "QD-1", "The counted key has no declared identity rule")


def dimension_is_multi_valued(source: Source, item: Measure, dimension: Dimension) -> bool:
    """A grouping dimension is functional, or declared multi-valued for member counts only.

    A non-functional hop is one-to-many; member counts over a hop (overlap on SQL) are not rendered by this profile.
    """
    if not dimension.reachable:
        raise unreachable("The dimension has no declared relationship path")
    if dimension.through is not None:
        if item.aggregate != "MEMBER_COUNT" and not declaration(source, dimension.through).functional:
            raise fan_out("The dimension is reached through a one-to-many hop")
        raise AdmissionError("composition", "unsupported_feature", "Dimensions through a join are not rendered")
    if dimension.path and item.aggregate == "MEMBER_COUNT":
        raise AdmissionError("composition", "unsupported_feature", "Member counts group by the member's own fields")
    if not all(one_value(source, step) for step in dimension.path):
        raise fan_out("The dimension is reached through a hop that can reach two nodes")
    policy = declaration(source, dimension.predicate)
    if policy.functional:
        return False
    if policy.multi_valued and item.aggregate == "MEMBER_COUNT":
        return True
    raise fan_out("The grouping dimension is not declared single-valued")


DATE_TYPES = frozenset({XSD + "date", XSD + "dateTime"})


def read_predicates(read: MeasureRead) -> frozenset[str]:
    """The predicates a resolved read uses: its filters, time value, snapshot date and dimension."""
    used = {entry.predicate for entry in read.filters}
    used |= {read.time_window.predicate} if read.time_window is not None else set()
    used |= {read.as_of_predicate} if read.as_of_predicate is not None else set()
    return frozenset(used | ({read.dimension.predicate} if read.dimension is not None else set()))


def check_date_declarations(catalog: MeasureCatalog, source: Source, used: frozenset[str] | None = None) -> None:
    """A date field's source policy names one type: a stored dateTime never equals a date, so it would never match.

    With ``used`` (a read's predicates, when no registration checked the whole policy) only those fields are checked.
    A metric's own row-filter predicate is a field too, named by its predicate. Segment bodies are not covered.
    """
    fixed = {entry.predicate for item in catalog.measures for entry in item.filters}
    entries: tuple[Filterable | TimeField | Dimension, ...] = (
        *catalog.filterable,
        *catalog.fields,
        *catalog.time_fields,
        *catalog.dimensions,
    )
    fields = [(item.name, getattr(item, "dataset", None), item.predicate) for item in entries]
    named = {predicate for _, _, predicate in fields}
    fields += [(predicate, None, predicate) for predicate in sorted(fixed - named)]
    for name, dataset, predicate in fields:
        if used is not None and predicate not in used:
            continue
        if set(declaration(source, predicate).datatypes) >= DATE_TYPES:
            where = f" of dataset {dataset!r}" if dataset else ""
            message = (
                f"Field {name!r}{where} (predicate {predicate}): source {source.id!r} declares both "
                "xsd:date and xsd:dateTime for it. Declare one type; use xsd:dateTime if values carry a time."
            )
            with located(pointer("predicate_policy", predicate), "source-policy.date-types"):
                raise AdmissionError("definition", "bad_definition", message)


def declared_filters(source: Source, filters: tuple[PathFilter, ...]) -> tuple[PathFilter, ...]:
    """Each filter checked against its predicate's declared datatypes from the source policy."""
    return tuple(declared_filter(declaration(source, entry.predicate).datatypes, entry) for entry in filters)


def declared_filter(declared: tuple[str, ...], entry: PathFilter) -> PathFilter:
    """A literal must be able to equal a declared value; a compared filter checks stored values by those datatypes."""
    if entry.term.iri is not None or entry.stored == "iri" or not declared:
        return entry
    literal = entry.term.datatype
    if literal not in declared and not (literal in NUMERIC and NUMERIC & set(declared)):
        raise AdmissionError("composition", "invalid_type", "A row-filter literal is outside its field's datatypes")
    if not is_comparison(entry):
        return entry
    if not set(declared) <= ROW_FILTER_DATATYPES:  # every declared form needs a stored-value check
        raise AdmissionError("composition", "unsupported_feature", "A compared field declares an unchecked datatype")
    return entry.model_copy(update={"declared": declared})


def check_path_declarations(source: Source, read: MeasureRead) -> None:
    """A compared filter field and the time value must be declared functional (one instant per fact)."""
    for entry in read.filters:
        if not declaration(source, entry.predicate).functional and is_comparison(entry):
            raise fan_out("A compared filter field must be declared functional")
    window = read.time_window
    if window is not None and not declaration(source, window.predicate).functional:
        raise fan_out("The time predicate is not declared functional")


def check_filter_paths(catalog: MeasureCatalog, source: Source | None, filters: tuple[PathFilter, ...]) -> None:
    """A reached field's hops are declared relationships, each reaching one node, so a filter never fans out.

    The relationship check runs when the catalog declares relationships; the one-node check when a source is given.
    """
    hops = [step for entry in filters for step in entry.path]
    if catalog.relationships is not None and any(step.predicate not in catalog.relationships for step in hops):
        raise unreachable("The filter's field has no declared relationship path")
    if source is not None and not all(one_value(source, step) for step in hops):
        raise fan_out("The filter's field is reached through a hop that can reach two nodes")


def one_value(source: Source, step: Hop) -> bool:
    """Whether a hop reaches at most one node from each node: functional forward, inverse-functional inverse."""
    policy = declaration(source, step.predicate)
    return policy.inverse_functional if step.inverse else policy.functional


def one_member(source: Source, step: Hop) -> bool:
    """Whether each node a hop reaches has one node before it: inverse-functional forward, functional inverse."""
    policy = declaration(source, step.predicate)
    return policy.functional if step.inverse else policy.inverse_functional


def measure_spec(source: Source, item: Measure, dimension: Dimension | None, segments: int = 0) -> MeasureSpec:
    """Static fan-out and declaration checks: fail closed on any undeclared cardinality."""
    if not all(one_member(source, step) for step in item.fact_path):
        raise fan_out("A fact path hop could reach a fact from two members under its declared cardinality")
    identity = source.fact_identity
    if identity is not None and any(step.predicate not in identity for step in item.fact_path):
        raise PendingDecision("composition", "QD-1", "The source records no one IRI per fact for the measure's facts")
    if item.field_on == "member":
        raise fan_out("The measured field is on the member: summing it over the facts fans out")
    if dimension is not None and dimension.subject == "fact" and item.aggregate == "MEMBER_COUNT":
        raise AdmissionError("query_semantics", "unsupported_feature", "Member counts group by member dimensions")
    multi = dimension is not None and dimension_is_multi_valued(source, item, dimension)
    datatypes = value_datatypes(source, item) if item.aggregate in VALUE_AGGREGATES else ()
    iri_key, key_type = key_identity(source, item) if item.aggregate == "COUNT_DISTINCT" else (False, None)
    return MeasureSpec(
        measure=item,
        dimension=dimension,
        datatypes=datatypes,
        key_iri_valued=iri_key,
        key_datatype=key_type,
        max_groups=source.max_groups,
        significant_digits=source.significant_digits,
        segments=segments,
        multi_valued_dimension=multi,
    )
