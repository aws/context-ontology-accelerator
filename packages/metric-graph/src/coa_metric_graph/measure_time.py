# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Time ranges for graph measure reads, with the SQL semantics (coa_serve.tier1.measure_time).

A range is half-open, [start, end), each boundary a local midnight in the metric's IANA timezone (a DST gap resolves
to the first valid instant after it, an overlap to the earlier one). Dates compare as xsd:date, offset values as UTC
xsd:dateTime instants, offset-less values as local xsd:dateTime in the field's stored zone.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

from coa_common.time_range import local_midnight, parse_date, quarter_start, relative_dates, shift_months, zone

from coa_metric_graph.admission import keys, mapping, sequence, text
from coa_metric_graph.measure_models import (
    Dimension,
    Measure,
    MeasureCatalog,
    PendingDecision,
    TimeField,
    TimeWindow,
    located,
    pointer,
)
from coa_metric_graph.models import AdmissionError
from coa_metric_graph.values import string_literal, valid_iri

XSD = "http://www.w3.org/2001/XMLSchema#"
GRAINS = ("DAY", "WEEK", "MONTH", "QUARTER", "YEAR")
RANGE_MEMBERS = {"start", "end", "period", "basePeriod", "reference", "calendar"}
MAX_BUCKETS = 400  # the bucket table is query text: a longer one needs a narrower range


def bad(message: str) -> AdmissionError:
    """A refused measure catalog definition."""
    return AdmissionError("definition", "bad_definition", message)


def time_field(name: str, value: object) -> TimeField:
    """One declared time field: {predicate, datatype date|dateTime, grains, defaultGrain?, local?, storedTimezone?}."""
    raw = mapping(value, "definition")
    allowed = {"predicate", "datatype", "grains", "defaultGrain", "localValues", "storedTimezone", "bucketYears"}
    keys(raw, {"predicate", "datatype", "grains"}, allowed, "definition")
    grains = tuple(text(item, "definition") for item in sequence(raw["grains"], "definition"))
    default = raw.get("defaultGrain")
    if raw["datatype"] not in {"date", "dateTime"} or not set(grains) <= set(GRAINS) or default not in {None, *grains}:
        raise bad("A time field is a date or dateTime with declared grains")
    stored = raw.get("storedTimezone")
    if stored is not None and zone(stored) is None:
        raise bad("A stored timezone is an IANA zone")
    return TimeField(
        bucket_years=bucket_years(raw.get("bucketYears")),
        name=name,
        predicate=valid_iri(raw["predicate"]),
        datatype="date" if raw["datatype"] == "date" else "dateTime",
        grains=grains,
        default_grain=default,
        local_values=raw.get("localValues", False) is True,
        stored_timezone=cast(str | None, stored),
    )


def bucket_years(value: object) -> tuple[int, int] | None:
    """Optional local years [from, to) that a time grouping without a range covers; facts outside are incomplete."""
    if value is None:
        return None
    years = [year for year in sequence(value, "definition") if type(year) is int and 1 <= year <= 9998]
    if len(years) != len(sequence(value, "definition")) or len(years) != 2 or years[0] >= years[1]:
        raise bad("bucketYears is [from, to) of two years")
    return years[0], years[1]


def time_fields(raw: dict[str, object]) -> tuple[TimeField, ...]:
    """The catalog's time fields."""
    with located("/timeFields", "time-field"):
        entries = mapping(raw.get("timeFields", {}), "definition")
    found = []
    for name, value in entries.items():
        with located(pointer("timeFields", name), "time-field"):
            found.append(time_field(name, value))
    return tuple(found)


def metric_time(raw: dict[str, object], at: str = "") -> dict[str, object]:
    """A metric's time declaration: a time dimension needs an IANA timezone and EVENT or AS_OF."""
    if "timeDimension" not in raw:
        with located(at, "measure.time"):
            if raw.keys() & {"timezone", "timeSemantics", "defaultTimeGrain"}:
                raise bad("Time settings need a time dimension")
        return {}
    with located(f"{at}/timezone", "measure.timezone"):
        if zone(raw.get("timezone")) is None:
            raise bad("A time-aware metric declares an IANA timezone")
    with located(f"{at}/timeSemantics", "measure.time-semantics"):
        if raw.get("timeSemantics") not in {"EVENT", "AS_OF"}:
            raise bad("A time-aware metric declares EVENT or AS_OF semantics")
    grain = raw.get("defaultTimeGrain")
    with located(f"{at}/defaultTimeGrain", "measure.default-time-grain"):
        if grain is not None and grain not in GRAINS:
            raise bad("Unknown default time grain")
    with located(f"{at}/timeDimension", "measure.time-dimension"):
        dimension = text(raw["timeDimension"], "definition")
    return {
        "time_dimension": dimension,
        "timezone": raw["timezone"],
        "time_semantics": raw["timeSemantics"],
        "default_time_grain": grain,
    }


def check_time_dimensions(catalog: MeasureCatalog) -> None:
    """Each metric's time dimension is a declared time field."""
    names = {item.name for item in catalog.time_fields}
    for item in catalog.measures:
        with located(pointer("measures", item.name, "timeDimension"), "measure.time-dimension"):
            if item.time_dimension is not None and item.time_dimension not in names:
                raise AdmissionError(
                    "definition", "schema_validation", "A metric's time dimension is not a declared time field"
                )


def range_entry(value: object) -> dict[str, str]:
    """The request_shape checks for timeRange: an object of string members."""
    raw = mapping(value, "request_shape")
    keys(raw, set(), RANGE_MEMBERS, "request_shape")
    return {name: text(item, "request_shape") for name, item in raw.items()}


def invalid(message: str) -> AdmissionError:
    """A malformed, inverted, open-ended or contradictory range."""
    return AdmissionError("query_semantics", "invalid_time_range", message)


def relative(entry: dict[str, str], tz: ZoneInfo) -> tuple[date, date]:
    """last_quarter, or same_period_last_year of last_quarter, at the reference instant in tz."""
    result = relative_dates(entry["period"], entry.get("basePeriod"), entry.get("reference"), tz)
    if result == "invalid_reference":
        raise invalid("A relative period needs a reference instant with an offset")
    if result == "unsupported_period":
        raise invalid("The period is not served")
    return result


def range_dates(entry: dict[str, str], tz: ZoneInfo) -> tuple[date, date]:
    """The range as local dates [start, end); a calendar other than the default is QD-3."""
    if "calendar" in entry:
        raise PendingDecision("query_semantics", "QD-3", "The calendar is not declared")
    absolute = entry.keys() & {"start", "end"}
    if absolute and entry.keys() & {"period", "reference", "basePeriod"}:
        raise invalid("A range is either {start, end} or {period, reference}, not both")
    if "period" in entry:
        return relative(entry, tz)
    start, end = parse_date(entry.get("start")), parse_date(entry.get("end"))
    if start is None or end is None or start >= end:
        raise invalid("A range is [start, end) of two dates, start before end")
    return start, end


def queryable_field(catalog: MeasureCatalog, item: Measure) -> TimeField:
    """The metric's time field, if it can be queried by time: else QD-2."""
    fields = {field.name: field for field in catalog.time_fields}
    field = fields.get(item.time_dimension or "")
    if field is None:
        raise PendingDecision("query_semantics", "QD-2", "The metric declares no time dimension")
    if field.local_values and field.stored_timezone is None:
        raise PendingDecision("query_semantics", "QD-2", "The time field has no UTC offset and no stored timezone")
    return field


UTC_ZONES = frozenset(  # every UTC-equivalent zone zone() accepts: UTC and tzdata's Etc/ aliases of UTC and GMT
    {"UTC", "Etc/UTC", "Etc/UCT", "Etc/Universal", "Etc/Zulu", "Etc/GMT", "Etc/GMT0", "Etc/GMT+0", "Etc/GMT-0",
     "Etc/Greenwich"}
)  # fmt: skip


def stored_utc(field: TimeField) -> bool:
    """Whether a localValues field is stored in UTC: its wall-clock values are UTC instants."""
    return field.local_values and field.stored_timezone in UTC_ZONES


def bound(field: TimeField, day: date, instant: datetime) -> str:
    """A range boundary as the typed literal the fact's time value compares with."""
    if field.datatype == "date":
        return f'"{day.isoformat()}"^^<{XSD}date>'
    if stored_utc(field):  # compared with the value read as a UTC instant, whatever its stored form
        return f'"{instant.astimezone(UTC).replace(tzinfo=None).isoformat()}Z"^^<{XSD}dateTime>'
    if field.local_values:
        local = instant.astimezone(ZoneInfo(cast(str, field.stored_timezone))).replace(tzinfo=None)
        return f'"{local.isoformat()}"^^<{XSD}dateTime>'
    return f'"{instant.isoformat()}"^^<{XSD}dateTime>'


def time_window(catalog: MeasureCatalog, item: Measure, raw: object) -> TimeWindow | None:
    """Resolve a request's timeRange against the metric's time field and timezone, or None without one."""
    if raw is None:
        return None
    entry = range_entry(raw)
    field = queryable_field(catalog, item)
    tz = cast(ZoneInfo, zone(item.timezone))
    try:
        start, end = range_dates(entry, tz)
        lower, upper = local_midnight(start, tz), local_midnight(end, tz)
    except AdmissionError:  # a ValueError subclass: its refusals keep their codes (QD-3, invalid_time_range)
        raise
    except (OverflowError, ValueError) as error:
        raise invalid("The range falls outside the representable dates") from error
    return TimeWindow(
        predicate=field.predicate,
        datatype=XSD + field.datatype,
        lower=bound(field, start, lower),
        upper=bound(field, end, upper),
        reported=(lower.astimezone(tz).isoformat(), upper.astimezone(tz).isoformat()),
        dates=(start.isoformat(), end.isoformat()),
        form="date"
        if field.datatype == "date"
        else "utc"
        if stored_utc(field)
        else "local"
        if field.local_values
        else "offset",
    )


def as_of_predicate(catalog: MeasureCatalog, item: Measure, grouped: bool) -> str | None:
    """An as-of metric's snapshot date predicate: ungrouped reads over a date field only, as on SQL."""
    if item.time_semantics != "AS_OF":
        return None
    if grouped:
        raise AdmissionError("query_semantics", "unsupported_feature", "Grouped as-of reads are not served")
    field = {entry.name: entry for entry in catalog.time_fields}[cast(str, item.time_dimension)]
    if field.datatype != "date":
        raise AdmissionError("query_semantics", "unsupported_feature", "Graph as-of reads need a date snapshot field")
    return field.predicate


def grain_mismatch(message: str) -> AdmissionError:
    """A grain the field or the measure does not allow."""
    return AdmissionError("query_semantics", "grain_mismatch", message)


def grouping_grain(field: TimeField, item: Measure, grain: str | None) -> str:
    """The grain to truncate to: the caller's, else the metric's default for its own time field."""
    if zone(item.timezone) is None:
        raise PendingDecision("query_semantics", "QD-2", "Grouping by time needs a metric timezone")
    own = field.name == item.time_dimension
    if own and item.time_semantics == "AS_OF":
        raise grain_mismatch("An as-of metric has no per-bucket as-of rule")
    chosen = grain or (item.default_time_grain if own else None) or field.default_grain
    allowed = field.grains or ((field.default_grain,) if field.default_grain else ())
    if chosen not in allowed:
        raise grain_mismatch("The grain is not one the time field allows")
    if field.local_values and field.stored_timezone is None:
        raise PendingDecision("query_semantics", "QD-2", "The time field has no UTC offset and no stored timezone")
    return chosen


def time_dimension(field: TimeField, item: Measure, grain: str | None) -> Dimension:
    """A time field as a fact dimension at its grain; the bucket table is added once the range is known."""
    chosen = grouping_grain(field, item, grain)
    return Dimension(name=field.name, predicate=field.predicate, subject="fact", grain=chosen)


def period_start(day: date, grain: str) -> date:
    """The first day of the grain's period containing day."""
    if grain == "DAY":
        return day
    if grain == "WEEK":
        return day - timedelta(days=day.weekday())
    if grain == "MONTH":
        return day.replace(day=1)
    return quarter_start(day) if grain == "QUARTER" else date(day.year, 1, 1)


def next_start(start: date, grain: str) -> date:
    """The first day of the next period."""
    if grain in {"DAY", "WEEK"}:
        return start + timedelta(days=1 if grain == "DAY" else 7)
    return shift_months(start, {"MONTH": 1, "QUARTER": 3, "YEAR": 12}[grain])


def bucket_key(start: date, grain: str) -> str:
    """The SQL key format: YYYY-MM-DD, IYYY-"W"IW, YYYY-MM, YYYY-"Q"Q or YYYY."""
    if grain == "WEEK":
        year, week, _ = start.isocalendar()
        return f"{year:04d}-W{week:02d}"
    if grain == "QUARTER":
        return f"{start.year:04d}-Q{(start.month - 1) // 3 + 1}"
    return {"DAY": start.isoformat(), "MONTH": start.isoformat()[:7], "YEAR": start.isoformat()[:4]}[grain]


def period_starts(first: date, end: date, grain: str) -> list[date]:
    """The period starts covering [first, end), refusing more than MAX_BUCKETS."""
    starts, start = [], period_start(first, grain)
    while start < end:
        starts.append(start)
        if len(starts) > MAX_BUCKETS:
            raise AdmissionError("query_semantics", "unsupported_feature", "The time grouping needs a narrower range")
        start = next_start(start, grain)
    return starts


def bucket_window(field: TimeField, window: TimeWindow | None) -> tuple[date, date]:
    """The local dates the bucket table covers: the range, else the field's declared bucket years."""
    if window is not None:
        return date.fromisoformat(window.dates[0]), date.fromisoformat(window.dates[1])
    if field.bucket_years is None:
        raise AdmissionError("query_semantics", "unsupported_feature", "A time grouping needs a range or bucketYears")
    return date(field.bucket_years[0], 1, 1), date(field.bucket_years[1], 1, 1)


def bucketed(dimension: Dimension, field: TimeField, item: Measure, window: TimeWindow | None) -> Dimension:
    """The dimension with its bucket table of local period bounds; a date field by DAY needs none."""
    grain = dimension.grain
    if grain is None or (field.datatype == "date" and grain == "DAY"):
        return dimension
    tz = cast(ZoneInfo, zone(item.timezone))
    own = field.name == item.time_dimension  # the range bounds the metric's own time only
    first, end = bucket_window(field, window if own else None)
    try:
        buckets = bucket_table(field, tz, period_starts(first, end, grain), grain)
    except AdmissionError:  # a ValueError subclass: its refusals keep their codes
        raise
    except (OverflowError, ValueError) as error:  # a last bucket ending after 9999-12-31
        raise invalid("The time grouping's buckets run past the representable dates") from error
    return dimension.model_copy(update={"buckets": buckets, "stored_utc": stored_utc(field)})


def bucket_table(field: TimeField, tz: ZoneInfo, starts: list[date], grain: str) -> tuple[tuple[str, str, str], ...]:
    """Each period's key and its local lower and upper bounds, as the fact's terms."""
    buckets = []
    for start in starts:
        following = next_start(start, grain)
        lower = bound(field, start, local_midnight(start, tz))
        buckets.append(
            (string_literal(bucket_key(start, grain)), lower, bound(field, following, local_midnight(following, tz)))
        )
    return tuple(buckets)
