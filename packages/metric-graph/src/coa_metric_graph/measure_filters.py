# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Graph filters with the SQL semantics: metric row filters, mandatory member filters and query-time filters.

Every filter is a fixed-object triple (an RDF set holds a triple at most once, so it cannot fan out) on the fact or
the member, or, for a mandatory member filter, a declared segment applied as one more EXISTS segment. Query-time
filters are equality on a declared filterable field only; they are never dropped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, cast

from rdflib import Literal as RdfLiteral
from rdflib import URIRef

from coa_metric_graph.admission import keys, mapping, sequence, text
from coa_metric_graph.measure_models import (
    Filterable,
    FixedTerm,
    Hop,
    PathFilter,
    SegmentFilter,
    Subject,
    located,
    pointer,
)
from coa_metric_graph.models import AdmissionError
from coa_metric_graph.shared_options import filter_options
from coa_metric_graph.values import decimal_text, string_literal, unicode_string, valid_iri

XSD_STRING = "http://www.w3.org/2001/XMLSchema#string"
XSD_DECIMAL = "http://www.w3.org/2001/XMLSchema#decimal"
XSD_BOOLEAN = "http://www.w3.org/2001/XMLSchema#boolean"
SUBJECTS: tuple[Subject, ...] = ("member", "fact")
SEAM: Final = "seam"  # the engine behind the handler takes the seam spellings, explicitly
FILTER_OPS = {"EQ": "=", "NE": "!=", "GT": ">", "LT": "<", "GTE": ">=", "LTE": "<=", "IN": "IN", "NOT_IN": "NOT IN"}
SHARED_OPS = {"equals": ("EQ", "IN"), "notEquals": ("NE", "NOT_IN"), "gt": ("GT",), "gte": ("GTE",), "lt": ("LT",),
              "lte": ("LTE",)}  # the shared reading's operators as the compiler's (one value, several)  # fmt: skip
GOVERNED = {"iri": "iri", XSD_STRING: "string", XSD_STRING.replace("string", "integer"): "integer",
            XSD_STRING.replace("string", "decimal"): "decimal", XSD_STRING.replace("string", "double"): "double",
            XSD_STRING.replace("string", "float"): "double",
            XSD_BOOLEAN: "boolean",
            XSD_STRING.replace("string", "date"): "date"}  # graph datatypes as governed ones  # fmt: skip
NUMERIC = frozenset({XSD_STRING.replace("string", name) for name in ("decimal", "integer", "double", "float")})
XSD_DATE = XSD_STRING.replace("string", "date")
FIELD_DATATYPES = frozenset({"iri", XSD_STRING, XSD_BOOLEAN, XSD_DATE}) | NUMERIC
UNORDERED = frozenset({"iri", XSD_BOOLEAN})  # compared for equality or inequality only
ROW_FILTER_DATATYPES = NUMERIC | {
    XSD_STRING,
    *(XSD_STRING.replace("string", name) for name in ("date", "dateTime", "boolean")),
}
# re.ASCII: XSD digits are 0-9, and Python's \d also matches other scripts' digits, which rdflib reads as numbers.
_DOUBLE_FORM = re.compile(r"[+-]?((\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?|INF)|NaN", re.ASCII)
NUMERIC_FORMS = {  # the XSD lexical space of each numeric row-filter datatype
    XSD_DECIMAL: re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)", re.ASCII),
    XSD_STRING.replace("string", "integer"): re.compile(r"[+-]?\d+", re.ASCII),
    XSD_STRING.replace("string", "double"): _DOUBLE_FORM,
    XSD_STRING.replace("string", "float"): _DOUBLE_FORM,
}
_DATE = r"(?P<year>-?([1-9][0-9]{4,}|[0-9]{4}))-(?P<month>[0-9]{2})-(?P<day>[0-9]{2})"
_TIME = r"T(?P<hour>[0-9]{2}):(?P<minute>[0-9]{2}):(?P<second>[0-9]{2})(?P<fraction>\.[0-9]+)?"
_ZONE = r"(Z|[+-](?P<zone_hour>[0-9]{2}):(?P<zone_minute>[0-9]{2}))?"
LEXICAL_FORMS = {  # the XSD lexical space of each other checked row-filter datatype
    XSD_BOOLEAN: re.compile(r"true|false|1|0"),
    XSD_STRING.replace("string", "date"): re.compile(_DATE + _ZONE, re.ASCII),
    XSD_STRING.replace("string", "dateTime"): re.compile(_DATE + _TIME + _ZONE, re.ASCII),
}


def _real_date(found: re.Match[str]) -> bool:
    """The year, month and day name a day of the proleptic Gregorian calendar (XSD 1.1: year 0000 is 1 BCE)."""
    year, month, day = int(found["year"]), int(found["month"]), int(found["day"])
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    days = (31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    return 1 <= month <= 12 and 1 <= day <= days[month - 1]


def _real_time(found: re.Match[str]) -> bool:
    """A time of day, if there is one (24:00:00 with no fraction included), and a timezone offset within 14:00."""
    parts = found.groupdict()
    if parts.get("hour") is not None:
        hour, minute, second = int(parts["hour"]), int(parts["minute"]), int(parts["second"])
        midnight = (hour, minute, second) == (24, 0, 0) and not parts["fraction"]
        if not (midnight or (hour < 24 and minute < 60 and second < 60)):
            return False
    if parts["zone_hour"] is None:
        return True
    zone = (int(parts["zone_hour"]), int(parts["zone_minute"]))
    return zone[1] < 60 and (zone[0] < 14 or zone == (14, 0))


def of_datatype(literal: str, datatype: str) -> bool:
    """Whether ``literal`` is in the lexical space of ``datatype`` (a datatype with no form here is unchecked)."""
    numeric = NUMERIC_FORMS.get(datatype)
    if numeric is not None:
        return numeric.fullmatch(literal) is not None
    form = LEXICAL_FORMS.get(datatype)
    if form is None:
        return True
    found = form.fullmatch(literal)
    return found is not None and (datatype == XSD_BOOLEAN or (_real_date(found) and _real_time(found)))


def hop(value: object) -> Hop:
    """One fact-path hop: {predicate, inverse?}."""
    raw = mapping(value, "definition")
    keys(raw, {"predicate"}, {"predicate", "inverse"}, "definition")
    if not isinstance(raw.get("inverse", False), bool):
        raise AdmissionError("definition", "bad_definition", "A hop's inverse is a boolean")
    return Hop(predicate=valid_iri(raw["predicate"]), inverse=bool(raw.get("inverse", False)))


def subject(raw: dict[str, object], default: Subject) -> Subject:
    """The filter's subject: the member or the fact."""
    value = raw.get("subject", default)
    if value not in SUBJECTS:
        raise AdmissionError("definition", "bad_definition", "A filter subject is member or fact")
    return value


def fixed_term(raw: dict[str, object]) -> FixedTerm:
    """An IRI or a literal (xsd:string unless a datatype is declared)."""
    if ("iri" in raw) == ("literal" in raw):
        raise AdmissionError("definition", "bad_definition", "A filter fixes exactly one IRI or literal")
    if "iri" in raw:
        return FixedTerm(iri=valid_iri(raw["iri"]))
    datatype = valid_iri(raw.get("datatype", XSD_STRING))
    if datatype not in ROW_FILTER_DATATYPES:  # every supported datatype has a stored-value form check
        raise AdmissionError("definition", "bad_definition", "Unsupported row-filter literal datatype")
    literal = unicode_string(raw["literal"], stage="definition")
    if not of_datatype(literal, datatype):
        raise AdmissionError(
            "definition", "bad_definition", f"The row-filter literal {literal!r} is not of its datatype"
        )
    return FixedTerm(literal=literal, datatype=datatype)


def path_filter(value: object) -> PathFilter:
    """One metric row filter: {predicate, subject?, iri | literal, datatype?}; the default subject is the fact."""
    raw = mapping(value, "definition")
    keys(raw, {"predicate"}, {"predicate", "subject", "iri", "literal", "datatype"}, "definition")
    term = fixed_term(raw)
    stored = "iri" if term.iri is not None else term.datatype  # compared by its own declared datatype
    return PathFilter(subject=subject(raw, "fact"), predicate=valid_iri(raw["predicate"]), term=term, stored=stored)


def segment_filter(value: object) -> SegmentFilter:
    """One mandatory member filter: {segment, params?, preset?}."""
    raw = mapping(value, "definition")
    keys(raw, {"segment"}, {"segment", "params", "preset"}, "definition")
    params = mapping(raw.get("params", {}), "definition")
    preset = text(raw["preset"], "definition") if "preset" in raw else None
    return SegmentFilter(
        segment=text(raw["segment"], "definition"), params=tuple(sorted(params.items())), preset=preset
    )


def located_items(at: str, raw: dict[str, object], member: str) -> list[tuple[str, object]]:
    """A measure's list member as (JSON pointer, item) pairs."""
    with located(f"{at}/{member}", f"measure.{member}"):
        items = sequence(raw.get(member, []), "definition")
    return [(f"{at}/{member}/{index}", item) for index, item in enumerate(items)]


def metric_filters(raw: dict[str, object], at: str = "") -> dict[str, object]:
    """The measure fields for its row filters and mandatory member filters, each refusal located."""
    rows, members = [], []
    for path, item in located_items(at, raw, "filters"):
        with located(path, "measure.row-filter"):
            rows.append(path_filter(item))
    for path, item in located_items(at, raw, "segmentFilters"):
        with located(path, "measure.segment-filter"):
            members.append(segment_filter(item))
    return {"filters": tuple(rows), "segment_filters": tuple(members)}


def filterable(name: str, value: object, section: str = "filterable") -> Filterable:
    """A filterable (or declared) field: equality on IRIs or strings, which term matching decides exactly."""
    at = pointer(section, name)
    with located(at, section):
        raw = mapping(value, "definition")
        keys(
            raw,
            {"predicate", "subject", "datatype"},
            {"predicate", "subject", "datatype", "allowedValues", "path", "dataset"},
            "definition",
        )
        predicate, side = valid_iri(raw["predicate"]), subject(raw, "fact")
        path = tuple(hop(item) for item in sequence(raw.get("path", []), "definition"))
        dataset = text(raw["dataset"], "definition") if "dataset" in raw else None
        if path and (side != "fact" or dataset is None):
            raise AdmissionError("definition", "bad_definition", "A reached field is read from its fact dataset")
    with located(f"{at}/datatype", f"{section}.datatype"):
        datatype = text(raw["datatype"], "definition")
        if datatype not in FIELD_DATATYPES:
            raise AdmissionError(
                "definition", "bad_definition", "Graph filters compare IRIs, strings, numbers, booleans and dates only"
            )
    field = Filterable(name=name, predicate=predicate, subject=side, datatype=datatype, path=path, dataset=dataset)
    with located(f"{at}/allowedValues", f"{section}.allowed-values"):
        listed = sequence(raw.get("allowedValues", []), "definition")
        try:
            for value in listed:
                typed_term(field, value)
        except AdmissionError as error:
            raise AdmissionError("definition", "bad_definition", "An allowed value does not fit the field") from error
    return field.model_copy(update={"allowed_values": tuple(listed)})  # compared by the shared validator


def filterable_fields(raw: dict[str, object], section: str = "filterable") -> tuple[Filterable, ...]:
    """The catalog's filterable fields, or its declared fields (section fields)."""
    with located(pointer(section), section):
        entries = mapping(raw.get(section, {}), "definition")
    return tuple(filterable(name, value, section) for name, value in entries.items())


@dataclass(frozen=True)
class GovernedField:
    """A graph filterable field as the shared validator's FilterField: its name, governed datatype, allowed values."""

    name: str
    datatype: str
    filterable: bool
    allowed_values: tuple[object, ...]


def governed(fields: tuple[Filterable, ...]) -> dict[str, GovernedField]:
    """The fields a request may filter on, keyed by name, for coa_common.filter_options.validate."""
    return {item.name: GovernedField(item.name, GOVERNED[item.datatype], True, item.allowed_values) for item in fields}


def filter_stage(refusal: filter_options.Refusal) -> str:
    """Shape and operator refusals are request_shape; field, value type and allowed values query_semantics."""
    late = refusal.code in {"undeclared_filter", "invalid_type", "not_in_enum"}
    return "query_semantics" if late and not refusal.detail.startswith("operator") else "request_shape"


def read_query_filters(raw_filters: object, fields: tuple[Filterable, ...]) -> list[object]:
    """The request's filters through the shared validator, which decides every code, then its reading."""
    declared = governed(fields)
    refusal = filter_options.validate(raw_filters, declared, legacy_ops=SEAM)
    if refusal is not None:
        raise AdmissionError(filter_stage(refusal), refusal.code, refusal.detail)
    return list(filter_options.read_filters(cast(list[object], raw_filters or []), declared, legacy_ops=SEAM))


def typed_term(field: Filterable, value: object) -> FixedTerm:
    """The caller's value as an exact term of the field's type: exact numbers for numeric fields, else strings."""
    if field.datatype == "iri":
        return FixedTerm(iri=valid_iri(value, stage="query_semantics"))
    if field.datatype in NUMERIC:
        exact = isinstance(value, (int, Decimal)) and not isinstance(value, bool)
        if not exact or (isinstance(value, Decimal) and not value.is_finite()):
            raise AdmissionError("query_semantics", "invalid_type", "The filter value does not fit the numeric field")
        return FixedTerm(
            literal=decimal_text(Decimal(cast(int | Decimal, value)), stage="query_semantics"), datatype=XSD_DECIMAL
        )
    if field.datatype == XSD_BOOLEAN:
        if not isinstance(value, bool):
            raise AdmissionError("query_semantics", "invalid_type", "The filter value does not fit the boolean field")
        return FixedTerm(literal="true" if value else "false", datatype=XSD_BOOLEAN)
    literal = unicode_string(value, stage="query_semantics")
    if not of_datatype(literal, field.datatype):
        raise AdmissionError("query_semantics", "invalid_type", f"The filter value is not a {GOVERNED[field.datatype]}")
    return FixedTerm(literal=literal, datatype=field.datatype)


def filter_op(field: Filterable, op: str) -> str:
    """IRIs and booleans compare only for equality or inequality; on a boolean another operator is a type error."""
    if field.datatype in UNORDERED and op not in {"EQ", "NE", "IN", "NOT_IN"}:
        if field.datatype == XSD_BOOLEAN:
            raise AdmissionError("query_semantics", "invalid_type", f"{field.name} takes equals or notEquals only")
        raise AdmissionError("query_semantics", "unsupported_feature", "IRI fields compare with EQ or NE only")
    return op


def query_filters(fields: tuple[Filterable, ...], filters: list[object]) -> tuple[PathFilter, ...]:
    """Each validated filter (read_query_filters) as the compiler's path filter: typed terms, in canonical order."""
    declared = {item.name: item for item in fields}
    found: list[PathFilter] = []
    for item in cast(list[filter_options.Filter], filters):
        field = declared[item.dimension]
        single, *several = SHARED_OPS[item.operator]
        op = filter_op(field, several[0] if several and len(item.values) > 1 else single)
        typed = {term_text(term): term for term in (typed_term(field, exact(value)) for value in item.values)}
        terms = tuple(typed[key] for key in sorted(typed))  # canonical and distinct: the value order never matters
        if op in {"IN", "NOT_IN"} and len(terms) == 1:
            op = "EQ" if op == "IN" else "NE"
        listed = terms if op in {"IN", "NOT_IN"} else ()
        found.append(
            PathFilter(
                subject=field.subject,
                predicate=field.predicate,
                term=terms[0],
                op=op,
                stored=field.datatype,
                terms=listed,
                path=field.path,
            )  # fmt: skip
        )
    return tuple(found)


def exact(value: object) -> object:
    """A validated number as an exact decimal: the validator admits a finite float for a decimal or double field."""
    return Decimal(repr(value)) if isinstance(value, float) else value


def term_node(term: FixedTerm) -> URIRef | RdfLiteral:
    """The term as an RDFLib node, as the guard reads it from the parsed query."""
    if term.iri is not None:
        return URIRef(term.iri)
    return RdfLiteral(cast(str, term.literal), datatype=URIRef(cast(str, term.datatype)), normalize=False)


def term_text(term: FixedTerm) -> str:
    """The term as trusted query text."""
    if term.iri is not None:
        return URIRef(term.iri).n3()
    if term.datatype == XSD_STRING:
        return string_literal(cast(str, term.literal))
    return term_node(term).n3()


def ordered(filters: tuple[PathFilter, ...]) -> tuple[PathFilter, ...]:
    """A canonical order, so the compiled text does not depend on request order."""
    return tuple(
        sorted(
            set(filters),
            key=lambda item: (item.subject, repr(item.path), item.predicate, item.op, compared_text(item)),
        )
    )


def compared_text(entry: PathFilter) -> str:
    """The compared term, or the parenthesized value list of IN and NOT_IN."""
    if entry.terms:
        return "(" + ", ".join(term_text(term) for term in entry.terms) + ")"
    return term_text(entry.term)


def is_comparison(entry: PathFilter) -> bool:
    """Whether a filter compares a bound value (FILTER) instead of fixing the triple's object."""
    return entry.op != "EQ" or (entry.term.datatype is not None and entry.term.datatype != XSD_STRING)
