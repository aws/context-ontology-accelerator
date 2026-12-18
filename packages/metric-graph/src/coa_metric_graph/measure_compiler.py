# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Render the registered measure shapes: G-A fact grain with FILTER EXISTS segments.

The simple form (``METRIC_GRAPH_SIMPLE_READS``, on by default) is what an engine read of AND-ed, included segments
on the member class is sent as instead: the segments inline on ``?member``, most selective first, the class (and a
measure's own value triple) last, with no ``?invalid`` cell, no FILTER EXISTS, no anchor subquery and no Neptune hint
but the query timeout. A count is ``COUNT(DISTINCT ?member)``, a MIN or MAX is the bare aggregate, a SUM or AVG is
over ``SELECT DISTINCT ?member ?v`` (a member that matches a segment twice is summed once), and a members read is
``SELECT DISTINCT ?member`` with no ordering. Measured on a large cluster these are the shapes Neptune's default
engine answers in seconds where the EXISTS, ordered and DFE forms time out, run out of memory or are many times
slower.

A SUM or AVG carries ``?bad`` (values outside the declared datatype and lexical form) and ``?members`` beside ``?n``
(a member with two values is ``fan_out_detected``); a MIN or MAX carries ``?bad``.

A grouped engine measure read (a members read keeps EXISTS) sends each segment that is not a count threshold as a
member set, the threshold "at least one match" over its body joined once on ``?member``, instead of a FILTER EXISTS
per fact row.

Known and accepted gaps of the simple shapes (the older shapes, restored by the setting off, close them):
- Members are not checked to be IRIs: a blank-node member is counted, summed and measured like any other (the older
  shapes refuse it as ``invalid_member``); a members read still refuses one it returns.
- The source's significant-digits bound on values is not checked.
- A MIN or MAX over a member with two values is not refused (its rows are not de-duplicated, so no fan-out cell).
- A members read past its bound is refused ``row_limit``; which members it saw (no ordering) is not reported.
Every other read keeps its text.
"""

from __future__ import annotations

import os
import re

from rdflib import URIRef

from coa_metric_graph.grammar import render_body, render_filter, render_term, stated_body, variables
from coa_metric_graph.measure_filters import FILTER_OPS, is_comparison, term_text
from coa_metric_graph.measure_models import (
    DUPLICATE_SENSITIVE,
    MeasureSpec,
    PathFilter,
    dimension_triples,
    filter_triples,
    path_triples,
)
from coa_metric_graph.models import Body, Comparison, Condition, Count, Parameter, Scalar, Source, Term, Triple
from coa_metric_graph.values import decimal_text, decimal_value, valid_iri

RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
DECIMAL_PATTERN = "^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)$"
DOUBLE_PATTERN = "^[+-]?(([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]+)?|INF|NaN)$"
INTEGER_PATTERN = "^[+-]?[0-9]+$"
XSD_DECIMAL = "http://www.w3.org/2001/XMLSchema#decimal"
INEXACT = ("http://www.w3.org/2001/XMLSchema#double", "http://www.w3.org/2001/XMLSchema#float")
IDENTITY_CELL = "(SUM(IF(isIRI(?member), 0, 1)) AS ?invalid)"
MEMBER_CELLS = f"(COUNT(DISTINCT ?member) AS ?count) {IDENTITY_CELL}"
TOTALS = (("t_", "allFacts", True), ("a_", "anyFacts", False))  # (rename prefix, total, keeps the dimension triple)
TOTAL_IDENTITY = {"anyFacts": "anyInvalid", "allMembers": "allInvalid"}  # identity over every qualifying member
CELL_NAME = re.compile(r" AS \?([A-Za-z]+)\)")
ANCHOR_SETTING = "METRIC_GRAPH_ANCHOR_SEGMENTS"  # read at compile time; "false", "0" or "no" turns the anchor off
ANCHOR_OFF = frozenset({"false", "0", "no"})
ANCHOR_PREFIX = "n_"  # the anchor's helper variables: distinct from the outer ones and from every EXISTS segment's
FLAT_SETTING = "METRIC_GRAPH_FLAT_READS"  # "false", "0" or "no" keeps the EXISTS form for every engine read
SIMPLE_SETTING = "METRIC_GRAPH_SIMPLE_READS"  # "false", "0" or "no" restores the flat DFE / EXISTS forms
VALUE_AGGREGATES = frozenset({"SUM", "AVG", "MIN", "MAX"})


TIME_FORMS = {
    "date": "^-?[0-9]{4,}-[0-9]{2}-[0-9]{2}$",
    "offset": "^-?[0-9]{4,}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$",
    "local": "^-?[0-9]{4,}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]+)?$",
    "utc": "^-?[0-9]{4,}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]+)?(Z|[+-]00:00)?$",
}


def iri(value: str) -> str:
    """Render a trusted IRI term."""
    return URIRef(value).n3()


def lexical_pattern(datatype: str) -> str:
    """The lexical space of one declared numeric datatype."""
    if datatype in INEXACT:
        return DOUBLE_PATTERN
    return DECIMAL_PATTERN if datatype == XSD_DECIMAL else INTEGER_PATTERN


def valid_value(spec: MeasureSpec, *, digits: bool = True) -> str:
    """Validity cell v5 with one lexical pattern per declared datatype, never isNumeric alone.

    A single declared datatype renders the reference v5 form; several render one such conjunct per datatype, joined
    by ||. ``digits`` False leaves out the source's significant-digits bound (the simple form does not check it).
    """
    conjuncts = [
        f'DATATYPE(?v) IN ({iri(item)}) && REGEX(STR(?v), "{lexical_pattern(item)}")'
        f"{precise(spec, item) if digits else ''}"
        for item in spec.datatypes
    ]
    return conjuncts[0] if len(conjuncts) == 1 else "(" + ") || (".join(conjuncts) + ")"


def precise(spec: MeasureSpec, datatype: str) -> str:
    """An exact value within the source's declared significant digits (sign, point and edge zeros not counted)."""
    if spec.significant_digits is None or datatype in INEXACT:
        return ""
    digits = 'REPLACE(REPLACE(STR(?v), "[-+.]", ""), "^0+|0+$", "")'
    return f" && STRLEN({digits}) <= {spec.significant_digits}"


def valid_key(spec: MeasureSpec) -> str:
    """The key identity cell condition (IRI or one declared datatype)."""
    return "isIRI(?k)" if spec.key_iri_valued else f"DATATYPE(?k) = {iri(str(spec.key_datatype))}"


def fact_term(spec: MeasureSpec, prefix: str = "") -> str:
    """The fact variable: ?f on a fact path, or ?member itself for a measure on the member's own dataset."""
    return f"?{prefix}f" if spec.measure.fact_path else "?member"


XSD_DATE = "http://www.w3.org/2001/XMLSchema#date"
XSD_DATETIME = "http://www.w3.org/2001/XMLSchema#dateTime"


def valid_form(form: str, variable: str) -> str:
    """A time value of the declared form: its datatype, its lexical shape, and a value.

    The cast to xsd:dateTime fails for impossible dates and times such as 2026-02-30, hour 25 or offset +99:00.
    """
    datatype = iri(XSD_DATE if form == "date" else XSD_DATETIME)
    cast_from = f'CONCAT(STR({variable}), "T00:00:00")' if form == "date" else f"STR({variable})"
    return (
        f'isLITERAL({variable}) && DATATYPE({variable}) = {datatype} && REGEX(STR({variable}), "{TIME_FORMS[form]}") '
        f"&& COALESCE(DATATYPE({iri(XSD_DATETIME)}({cast_from})) = {iri(XSD_DATETIME)}, false)"
    )


def utc_instant(variable: str) -> str:
    """A stored-UTC local value as a UTC instant: offset-less (lexical storage) and Z (Neptune) read the same."""
    return f'{iri(XSD_DATETIME)}(CONCAT(REPLACE(STR({variable}), "(Z|[+-]00:00)$", ""), "Z"))'


def valid_time(spec: MeasureSpec, variable: str) -> str:
    """A ranged read's time value of the field's declared form."""
    window = spec.time_window
    assert window is not None
    return valid_form(window.form, variable)


def is_date_key(spec: MeasureSpec) -> bool:
    """Whether the read groups a date field by DAY, the date itself being the key (no bucket table)."""
    dimension = spec.dimension
    return dimension is not None and dimension.grain is not None and not dimension.buckets


NUMERIC_DATATYPES = frozenset({XSD_DECIMAL, *INEXACT, "http://www.w3.org/2001/XMLSchema#integer"})


XSD = "http://www.w3.org/2001/XMLSchema#"
DATETIME_ANY = "^-?[0-9]{4,}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})?$"


def typed_value(datatype: str, variable: str) -> str:
    """A literal of one datatype in its lexical space; dates and dateTimes must also have a value."""
    same = f"DATATYPE({variable}) = {iri(datatype)}"
    if datatype in NUMERIC_DATATYPES:
        return f'{same} && REGEX(STR({variable}), "{lexical_pattern(datatype)}")'
    if datatype == XSD + "date":
        return valid_form("date", variable)
    if datatype == XSD + "dateTime":
        cast = f"COALESCE(DATATYPE({iri(XSD_DATETIME)}(STR({variable}))) = {iri(XSD_DATETIME)}, false)"
        return f'{same} && REGEX(STR({variable}), "{DATETIME_ANY}") && {cast}'
    if datatype == XSD + "boolean":
        return f'{same} && REGEX(STR({variable}), "^(true|false|1|0)$")'
    return same  # xsd:string


def valid_stored(entry: PathFilter, variable: str) -> str:
    """A compared filter value of a declared form, so it is never dropped or matched silently."""
    if entry.stored == "iri":
        return f"isIRI({variable})"
    types = entry.declared or ((entry.stored,) if entry.stored else ())
    if not types:  # every compared filter carries the datatype of its field or literal
        raise ValueError("A compared filter has no declared datatype")
    alternatives = " || ".join(f"({typed_value(datatype, variable)})" for datatype in types)
    return f"isLITERAL({variable}) && ({alternatives})"


def compared_filters(spec: MeasureSpec) -> list[tuple[str, PathFilter]]:
    """The compared filters' variables (main side) with their filters."""
    entries = [entry for entry in spec.path_filters if is_comparison(entry)]
    return [(f"?q{index}", entry) for index, entry in enumerate(entries)]


def filter_cell(spec: MeasureSpec) -> str:
    """The filter validity cell: facts whose compared value is not of the field's declared form."""
    compared = compared_filters(spec)
    if not compared:
        return ""
    valid = " && ".join(f"({valid_stored(entry, variable)})" for variable, entry in compared)
    return f" (SUM(IF({valid}, 0, 1)) AS ?badFilters)"


def time_cell(spec: MeasureSpec) -> str:
    """The time validity cells: of the snapshot date (as-of), the ranged time value and a DAY date key."""
    if spec.as_of_predicate is not None:
        return f" (SUM(IF({valid_form('date', '?asOf')}, 0, 1)) AS ?badTimes)"
    ranged = (
        f" (SUM(IF({valid_time(spec, '?ts')}, 0, 1)) AS ?badTimes)"
        f' (COUNT(DISTINCT CONCAT(STR({fact_term(spec)}), " ", STR(?tall))) AS ?factTimes)'
        if spec.time_window is not None
        else ""
    )  # ?factTimes > ?facts: a fact has two time values, for every aggregate
    keyed = f" (SUM(IF({valid_form('date', '?d')}, 0, 1)) AS ?badGroupTimes)" if is_date_key(spec) else ""
    return ranged + keyed


def cells(spec: MeasureSpec) -> str:
    """The pinned projection, plus the time validity cells; the simple form carries its answer cells only."""
    if spec.simple:
        return simple_cells(spec)
    return measure_cells(spec) + time_cell(spec) + filter_cell(spec)


def measure_cells(spec: MeasureSpec) -> str:
    """The pinned projection for the measure's aggregate; the validity cell refuses before any value is used."""
    aggregate = spec.measure.aggregate
    if aggregate == "MEMBER_COUNT":
        return MEMBER_CELLS
    if aggregate in DUPLICATE_SENSITIVE:
        ok = valid_value(spec)
        return (
            "(SUM(IF(isNumeric(?v), ?v, 0)) AS ?sum) (COUNT(?v) AS ?n) (COUNT(*) AS ?rows) "
            f"(COUNT(DISTINCT {fact_term(spec)}) AS ?facts) (SUM(IF({ok}, 0, 1)) AS ?nonNumeric) {IDENTITY_CELL}"
        )
    if aggregate in {"MIN", "MAX"}:
        name = aggregate.lower()
        return (
            f"({aggregate}(?v) AS ?{name}) (COUNT(*) AS ?rows) (COUNT(DISTINCT {fact_term(spec)}) AS ?facts) "
            f"(SUM(IF({valid_value(spec)}, 0, 1)) AS ?nonNumeric) {IDENTITY_CELL}"
        )
    if aggregate == "COUNT_DISTINCT":
        return (
            f"(COUNT(DISTINCT ?k) AS ?keys) (COUNT(DISTINCT {fact_term(spec)}) AS ?facts) "
            f"(SUM(IF({valid_key(spec)}, 0, 1)) AS ?badKeys) {IDENTITY_CELL}"
        )
    return f"(COUNT(*) AS ?rows) (COUNT(DISTINCT {fact_term(spec)}) AS ?facts) {IDENTITY_CELL}"


def comparison(value: str, entry: PathFilter, owner: str) -> str:
    """The compared filter; a value list compares by value, as SQL IN and NOT IN do (RDFLib's IN is term equality).

    notEquals (NE, NOT_IN) means none of the owner's values equals a listed value: an owner with any matching
    value is excluded by a NOT EXISTS over its other values, not passed through one that differs.
    """
    if entry.op == "IN":
        return "(" + " || ".join(f"{value} = {term_text(term)}" for term in entry.terms) + ")"
    if entry.op in {"NE", "NOT_IN"}:
        terms = entry.terms or (entry.term,)
        differs = " && ".join(f"{value} != {term_text(term)}" for term in terms)
        same = " || ".join(f"{value}n = {term_text(term)}" for term in terms)
        return f"({differs} && NOT EXISTS {{ {owner} {iri(entry.predicate)} {value}n . FILTER ({same}) }})"
    return f"({value} {FILTER_OPS[entry.op]} {term_text(entry.term)})"


def path_lines(spec: MeasureSpec, prefix: str = "") -> list[str]:
    """The fact-grain path: the fact, the value or key triple, the fixed filters, then the time range."""
    item = spec.measure
    fact = fact_term(spec, prefix)
    lines = [f"?{s} {iri(p)} ?{o} ." for s, p, o in path_triples(item.fact_path, prefix)]
    if spec.member_class is not None:  # every typed instance, with or without segment edges
        lines.insert(0, f"?member {iri(RDF_TYPE)} {iri(spec.member_class)} .")
    if item.value is not None:
        lines.append(f"{fact} {iri(item.value)} ?{prefix}v .")
    if item.key is not None:
        lines.append(f"{fact} {iri(item.key)} ?{prefix}k .")
    compared = 0
    for index, entry in enumerate(spec.path_filters):
        hops, holder = filter_triples(entry, "member" if entry.subject == "member" else f"{prefix}f", index, prefix)
        lines.extend(f"?{s} {iri(p)} ?{o} ." for s, p, o in hops)
        owner = f"?{holder}"
        if not is_comparison(entry):
            lines.append(f"{owner} {iri(entry.predicate)} {term_text(entry.term)} .")
            continue
        value = f"?{prefix}q{compared}"
        compared += 1
        compare = comparison(value, entry, owner)
        # An ill-formed value is kept, never dropped or matched, and counted by the filter validity cell.
        lines.append(f"{owner} {iri(entry.predicate)} {value} . FILTER (!({valid_stored(entry, value)}) || {compare})")
    window = spec.time_window
    if spec.as_of_predicate is not None:  # the as-of point is the latest snapshot before the range end
        valid = valid_form("date", "?asOf")
        bound = f" FILTER (!({valid}) || ?asOf < {window.upper})" if window is not None else ""
        lines.append(f"?f {iri(spec.as_of_predicate)} ?asOf .{bound}")
    elif window is not None:
        ts = f"?{prefix}ts"
        value_at = utc_instant(ts) if window.form == "utc" else ts
        in_range = f"({value_at} >= {window.lower} && {value_at} < {window.upper})"
        lines.append(f"?{prefix}f {iri(window.predicate)} {ts} . FILTER (!({valid_time(spec, ts)}) || {in_range})")
        # Every time value of the fact, unfiltered: a second value doubles the fact's rows (fan_out_detected).
        lines.append(f"?{prefix}f {iri(window.predicate)} ?{prefix}tall .")
    return lines


def dimension_line(spec: MeasureSpec, prefix: str = "") -> str:
    """The single declared dimension triple; a time grain binds ?d from the bucket holding the fact's time."""
    dimension = spec.dimension
    if dimension is None:
        return f"?member <> ?{prefix}d ."
    owner = "member" if dimension.subject == "member" else f"{prefix}f"
    value = f"{prefix}tg" if dimension.buckets else f"{prefix}d"
    triples = " ".join(f"?{s} {iri(p)} ?{o} ." for s, p, o in dimension_triples(dimension, owner, value, prefix))
    if not dimension.buckets:
        return triples
    tg, d, lo, hi = (f"?{prefix}{name}" for name in ("tg", "d", "lo", "hi"))
    rows = " ".join(f"({key} {lower} {upper})" for key, lower, upper in dimension.buckets)
    if dimension.stored_utc:  # a UTC instant only in the declared form, never another datatype
        within = f"{valid_form('utc', tg)} && {utc_instant(tg)} >= {lo} && {utc_instant(tg)} < {hi}"
    else:
        within = f"{tg} >= {lo} && {tg} < {hi}"
    return f"{triples} VALUES ({d} {lo} {hi}) {{ {rows} }} FILTER ({within})"


def nullable_dimension(spec: MeasureSpec) -> bool:
    """A grouping dimension that is not a time grain: a fact without its value is the NULL group, as SQL groups it."""
    dimension = spec.dimension
    return dimension is not None and dimension.grain is None and not dimension.buckets


def grouped_limit(spec: MeasureSpec) -> int:
    """A grouped read's row bound: max_groups + 2 (one past the bound, and the totals row), and the NULL group."""
    return spec.max_groups + 2 + nullable_dimension(spec)


def parameter_node(parameter: Parameter, value: Scalar) -> Term:
    """A parameter AST node with the same shared scalar checks as RDF binding serialization."""
    if parameter.type == "number":
        return Term(kind="number", value=decimal_text(decimal_value(value)))
    if parameter.type == "entity":
        return Term(kind="iri", value=valid_iri(value))
    return Term(kind="string", value=str(value))


def bound_term(term: Term, bindings: dict[str, Term]) -> Term:
    """Replace parameter variables, leaving literal contents and data variables intact."""
    return bindings.get(term.value, term) if term.kind == "variable" else term


def inline_comparison(
    item: Comparison,
    bindings: dict[str, Term],
    names: dict[str, str],
    numbers: frozenset[str],
) -> Comparison:
    """Preserve the shared numeric refusal when a nonnumeric parameter becomes a constant."""
    original = render_filter(item, names, numbers)
    # Consult only the shared renderer's leading guard, never text inside authored literals.
    if any(
        original.startswith(f"FILTER (isNumeric(?{names[name]}) && ")
        for name, term in bindings.items()
        if term.kind != "number"
    ):
        # Every governed IRI or string fails isNumeric, for every comparison operator.
        return Comparison(left=Term(kind="number", value="0"), operator="=", right=Term(kind="number", value="1"))
    return Comparison(
        left=bound_term(item.left, bindings), operator=item.operator, right=bound_term(item.right, bindings)
    )


def inline_body(condition: Condition) -> Body:
    """Substitute governed parameter nodes before the shared typed body renderer runs."""
    values = dict(condition.values)
    bindings = {
        parameter.name: parameter_node(parameter, values[parameter.name]) for parameter in condition.metric.parameters
    }

    body = stated_body(condition)
    names = {name: name for name in variables(body)}
    numbers = frozenset(parameter.name for parameter in condition.metric.parameters if parameter.type == "number")
    count = body.count
    if count is not None:
        tests = tuple(test.model_copy(update={"right": bound_term(test.right, bindings)}) for test in count.tests)
        count = count.model_copy(update={"tests": tests})
    return Body(
        triples=tuple(
            Triple(subject=triple.subject, predicate=triple.predicate, object=bound_term(triple.object, bindings))
            for triple in body.triples
        ),
        filters=tuple(inline_comparison(item, bindings, names, numbers) for item in body.filters),
        count=count,
    )


def helper_names(condition: Condition, index: int, prefix: str = "") -> dict[str, str]:
    """A segment's variables renamed apart on each query side; its member is ?member."""
    names = {
        name: f"{prefix}c{index}_v{ordinal}"
        for ordinal, name in enumerate(sorted(variables(stated_body(condition))))
        if name != condition.metric.member
    }
    names[condition.metric.member] = "member"
    return names


def segment_lines(condition: Condition, index: int, prefix: str = "") -> list[str]:
    """One segment with typed inline parameters and fresh helpers on each query side."""
    return render_body(inline_body(condition), helper_names(condition, index, prefix))


NEGATED = {">=": "<", "<=": ">", ">": "<=", "<": ">=", "=": "!=", "!=": "="}


def count_parts(condition: Condition, index: int, prefix: str = "") -> tuple[str, str]:
    """A count threshold's OPTIONAL helper and its FILTER unit, which counts a member the helper misses as 0.

    The helper is one uncorrelated subquery joined on ?member, never inside FILTER EXISTS (the guard refuses it). Two
    tests (between) are one unit, ``!(n < low || n > high)``, so the unit stays one conjunct under AND, OR and NOT.
    """
    body = inline_body(condition)
    count = body.count
    assert count is not None
    names = helper_names(condition, index, prefix)
    n = f"?{prefix}c{index}_n"
    triples = " ".join(render_body(body.model_copy(update={"count": None}), names))
    helper = (
        f"OPTIONAL {{ SELECT ?member (COUNT(DISTINCT {render_term(count.counted, names)}) AS {n}) "
        f"WHERE {{ {triples} }} GROUP BY ?member }}"
    )
    tests = [(test.operator, render_term(test.right, names)) for test in count.tests]
    if len(tests) == 1:
        return helper, f"(COALESCE({n}, 0) {tests[0][0]} {tests[0][1]})"
    outside = " || ".join(f"COALESCE({n}, 0) {NEGATED[op]} {bound}" for op, bound in tests)
    return helper, f"(!({outside}))"


def read_conditions(conditions: tuple[Condition, ...], grouped: bool, remote: bool) -> tuple[Condition, ...]:
    """The conditions a read renders: a remote engine's grouped segments as member sets (as_member_sets)."""
    return as_member_sets(conditions) if grouped and remote else conditions


def as_member_sets(conditions: tuple[Condition, ...]) -> tuple[Condition, ...]:
    """Each segment that is no count threshold as the threshold "at least one match" over its own body.

    The same members as its EXISTS: the helper joins the set once on ?member, where an engine evaluates a correlated
    EXISTS once per fact row (a grouped read has no anchor to stand in for it).
    """
    return tuple(
        condition if condition.metric.body.count is not None else at_least_one(condition) for condition in conditions
    )


def at_least_one(condition: Condition) -> Condition:
    """The condition as the count of its member's matches, at least 1."""
    member = Term(kind="variable", value=condition.metric.member)
    count = Count(counted=member, tests=(Comparison(left=member, operator=">=", right=Term(kind="number", value="1")),))
    body = condition.metric.body.model_copy(update={"count": count})
    return condition.model_copy(update={"metric": condition.metric.model_copy(update={"body": body})})


def count_indexes(conditions: tuple[Condition, ...]) -> tuple[int, ...]:
    """The conditions that are count thresholds."""
    return tuple(index for index, condition in enumerate(conditions) if condition.metric.body.count is not None)


def anchoring_enabled() -> bool:
    """Whether the anchor subquery is on: the environment setting, default on."""
    return os.environ.get(ANCHOR_SETTING, "true").strip().lower() not in ANCHOR_OFF


def is_constant(triple: Triple, parameters: frozenset[str]) -> bool:
    """A triple whose object is a constant (an IRI, a literal or a bound parameter); rdf:type narrows nothing."""
    return triple.predicate.value != RDF_TYPE and (
        triple.object.kind != "variable" or triple.object.value in parameters
    )


def parameter_names(condition: Condition) -> frozenset[str]:
    """The names of a condition's metric parameters."""
    return frozenset(parameter.name for parameter in condition.metric.parameters)


def constant_objects(condition: Condition) -> int:
    """The triples of a rendered segment body whose object is a constant."""
    parameters = parameter_names(condition)
    return sum(is_constant(triple, parameters) for triple in condition.metric.body.triples)


def inline_members(spec: MeasureSpec) -> bool:
    """A grouped member count whose segments inline on the member (member_lines): no EXISTS, so no anchor."""
    plain = not (spec.excluded or or_group(spec) or spec.segment_groups or spec.counts)
    return spec.measure.aggregate == "MEMBER_COUNT" and spec.dimension is not None and plain


def or_group(spec: MeasureSpec) -> int:
    """How many leading conditions form the caller's one OR group (0 under AND)."""
    return spec.segment_group if spec.segment_logic == "OR" and spec.segment_group > 1 else 0


def choose_anchor(spec: MeasureSpec, conditions: tuple[Condition, ...]) -> tuple[int, ...]:
    """Condition indexes to anchor on, or empty for none.

    The anchor is joined on ?member in place of the condition's correlated EXISTS (with_anchor). It is the AND-ed,
    included one with the most constant-object triples, then the most triples (the first on a tie; under OR only a
    mandatory one; a one-triple condition with no constant is cheap as EXISTS), or the caller's OR group when no
    branch is excluded, and there is no such AND-ed one or the group's weakest branch has more constants.
    """
    if not anchoring_enabled() or spec.segment_groups or inline_members(spec):
        return ()
    group = or_group(spec)
    unanchored = set(spec.excluded) | set(spec.counts)  # a count may include members it never reaches
    mandatory = [index for index in range(group, len(conditions)) if index not in unanchored]
    weighty = [index for index in mandatory if anchor_weight(conditions[index]) > (0, 1)]
    best = max(weighty, key=lambda index: anchor_weight(conditions[index]), default=None)
    branches = tuple(range(group)) if not any(index in unanchored for index in range(group)) else ()
    if best is None:
        return branches
    if branches and constant_objects(conditions[best]) < min(constant_objects(conditions[i]) for i in branches):
        return branches
    return (best,)


def anchor_weight(condition: Condition) -> tuple[int, int]:
    """What joining a condition on ?member first saves: its constant-object triples, then its triples."""
    return constant_objects(condition), len(condition.metric.body.triples)


def triple_variables(triple: Triple, parameters: frozenset[str]) -> set[str]:
    """The variables a triple pattern binds; a bound parameter renders as a constant, so it binds nothing."""
    return {
        term.value
        for term in (triple.subject, triple.object)
        if term.kind == "variable" and term.value not in parameters
    }


def walk_order(condition: Condition) -> Condition:
    """The condition's triples in join order, for Neptune's joinOrder "Ordered".

    Start at the first constant-object triple, then take connected triples, preferring one whose subject is bound
    (among those, a constant-object one).
    """
    parameters = parameter_names(condition)
    remaining = list(condition.metric.body.triples)
    start = next((triple for triple in remaining if is_constant(triple, parameters)), None)
    if start is None:
        return condition
    ordered, bound = [start], triple_variables(start, parameters)
    remaining.remove(start)
    while remaining:
        connected = [triple for triple in remaining if triple_variables(triple, parameters) & bound]
        if not connected:  # a flat body is connected (grammar), so this keeps any rest as it was
            ordered.extend(remaining)
            break
        forward = [
            triple for triple in connected if triple.subject.kind == "variable" and triple.subject.value in bound
        ]
        chosen = (
            next((triple for triple in forward if is_constant(triple, parameters)), None) or (forward or connected)[0]
        )
        ordered.append(chosen)
        bound |= triple_variables(chosen, parameters)
        remaining.remove(chosen)
    body = condition.metric.body.model_copy(update={"triples": tuple(ordered)})
    return condition.model_copy(update={"metric": condition.metric.model_copy(update={"body": body})})


def anchor_line(spec: MeasureSpec, conditions: tuple[Condition, ...], prefix: str = "") -> list[str]:
    """The anchor subquery as the first element of a side's pattern (empty without one), walked from its constants."""
    bodies = [
        " ".join(segment_lines(walk_order(conditions[index]), index, prefix + ANCHOR_PREFIX)) for index in spec.anchor
    ]
    if len(bodies) > 1:
        bodies = [f"{{ {body} }}" for body in bodies]
    return [f"{{ SELECT DISTINCT ?member WHERE {{ {' UNION '.join(bodies)} }} }}"] if bodies else []


def with_anchor(spec: MeasureSpec, conditions: tuple[Condition, ...], enabled: bool) -> MeasureSpec:
    """The spec with its anchor and the anchor text the guard binds the query to (``enabled``: a remote engine).

    An engine read of the simple form (is_simple, else the flat form, is_flat) takes no anchor: its segment text is the
    inline pattern instead.
    """
    spec = spec.model_copy(update={"counts": count_indexes(conditions)})
    if enabled and simple_reads_enabled() and is_simple(spec):
        text = " ".join(flat_pattern(spec, conditions, simple=True))
        return spec.model_copy(update={"simple": True, "anchor": (), "anchor_text": "", "segment_text": text})
    if enabled and flat_reads_enabled() and is_flat(spec):
        text = " ".join(flat_pattern(spec, conditions))
        return spec.model_copy(update={"flat": True, "anchor": (), "anchor_text": "", "segment_text": text})
    chosen = spec.model_copy(update={"anchor": choose_anchor(spec, conditions) if enabled else ()})
    text = " ".join(anchor_line(chosen, conditions))
    return chosen.model_copy(update={"anchor_text": text, "segment_text": segment_text(chosen, conditions)})


def flat_reads_enabled() -> bool:
    """Whether engine reads take the flat form where it applies: the environment setting, default on."""
    return os.environ.get(FLAT_SETTING, "true").strip().lower() not in ANCHOR_OFF


def is_flat(spec: MeasureSpec) -> bool:
    """An ungrouped member count or members read on the class whose segments are all AND-ed and included.

    Such a read is the conjunction of its segments and the class, so one group of their triples is the same set of
    members as the EXISTS form, COUNT(DISTINCT ?member) (or GROUP BY ?member) removing what a member reached twice
    adds. Neptune answers it on its DFE engine, which neither a subquery nor FILTER EXISTS lets it use. OR, an
    exclusion, groups, filters, time and every other measure keep the EXISTS form.
    """
    return (
        spec.measure.aggregate == "MEMBER_COUNT"
        and spec.dimension is None
        and spec.member_class is not None
        and spec.segments > 0
        and not (spec.excluded or or_group(spec) or spec.segment_groups or spec.path_filters or spec.counts)
        and spec.time_window is None
        and spec.as_of_predicate is None
    )


def simple_reads_enabled() -> bool:
    """Whether engine reads take the simple form where it applies: the environment setting, default on."""
    return os.environ.get(SIMPLE_SETTING, "true").strip().lower() not in ANCHOR_OFF


def is_simple(spec: MeasureSpec) -> bool:
    """An ungrouped member count, or a SUM, AVG, MIN or MAX of a member's own value, over AND-ed included segments.

    The eligibility of ``is_flat`` (no OR, exclusion, groups, filter or time) for a member count; a value measure must
    also have no fact, so ``?member <value> ?v`` is one row per member and the pattern is the conjunction of the
    segments, the class and that triple.
    """
    plain = (
        spec.dimension is None
        and spec.member_class is not None
        and not (spec.excluded or or_group(spec) or spec.segment_groups or spec.path_filters or spec.counts)
        and spec.time_window is None
        and spec.as_of_predicate is None
    )
    aggregate = spec.measure.aggregate
    if aggregate == "MEMBER_COUNT":
        return plain and spec.segments > 0
    return plain and aggregate in VALUE_AGGREGATES and not spec.measure.fact_path and spec.measure.value is not None


def is_bare(spec: MeasureSpec) -> bool:
    """A simple read whose pattern is the class (and the value triple) alone: the universe, no segment narrows it."""
    return spec.segment_text == " ".join(path_lines(spec))


def simple_cells(spec: MeasureSpec) -> str:
    """The simple form's projection: the answer cells and, for a value measure, two checks over the same rows.

    ``?bad`` counts values outside the declared datatype and lexical form (the value check of the older forms, without
    the significant-digits bound); a SUM or AVG also carries ``?n`` and ``?members``, the distinct (member, value) rows
    and the distinct members among them, so a member with two values is seen (fan-out). A MIN or MAX reads raw rows
    (a member may match a segment twice), so a member with two values is not seen there. No identity cell.
    """
    aggregate = spec.measure.aggregate
    if aggregate == "MEMBER_COUNT":
        return f"(COUNT({'' if is_bare(spec) else 'DISTINCT '}?member) AS ?count)"
    bad = f"(SUM(IF({valid_value(spec, digits=False)}, 0, 1)) AS ?bad)"
    if aggregate in {"MIN", "MAX"}:
        return f"({aggregate}(?v) AS ?{aggregate.lower()}) {bad}"
    ok = valid_value(spec, digits=False)
    return f"(SUM(IF({ok}, ?v, 0)) AS ?sum) (COUNT(?v) AS ?n) (COUNT(DISTINCT ?member) AS ?members) {bad}"


def render_simple(spec: MeasureSpec, conditions: tuple[Condition, ...], source: Source) -> str:
    """The simple count or measure read: one pattern, LIMIT 1.

    A SUM or AVG reads DISTINCT (?member, ?v) rows in a subquery, so a member that matches a segment twice is added
    once; with no segment (the bare class) each member is already one row.
    """
    graph = f"GRAPH {iri(source.graph)} {{ {spec.segment_text} }}"
    if spec.measure.aggregate in {"SUM", "AVG"} and not is_bare(spec):
        graph = f"{{ SELECT DISTINCT ?member ?v WHERE {{ {graph} }} }}"
    return f"SELECT {simple_cells(spec)} WHERE {{ {graph} }} LIMIT 1"


def render_simple_members(spec: MeasureSpec, source: Source, *, limit: int) -> str:
    """The simple members read: ``limit`` distinct members in no guaranteed order (no ORDER BY, no GROUP BY)."""
    return f"SELECT DISTINCT ?member WHERE {{ GRAPH {iri(source.graph)} {{ {spec.segment_text} }} }} LIMIT {limit}"


def flat_pattern(spec: MeasureSpec, conditions: tuple[Condition, ...], *, simple: bool = False) -> list[str]:
    """The flat pattern: every segment inline on ?member, then the class once, last.

    Under joinOrder "Ordered" the written order is the join order. With anchoring on, the segments go most constant
    objects first (the anchor's own choice leads), a segment of the class alone last, request order on a tie, and each
    is walked from its constants; helpers are named by that position, so the text does not depend on the request's
    order. With anchoring off they stay in request order as authored. A segment's own class line is dropped: the
    class is cheap last and a class-wide scan first.

    ``simple`` (the simple form) also breaks a tie of constants by the shorter segment first (a direct affinity before
    one reached through another entity), then by the segment's own text, so the same segments give the same text
    whatever order the request lists them. The value triple of a measure, like the class, comes last.
    """
    typed = path_lines(spec)  # the class line (and a measure's value triple): no path filters on a flat read
    walk = anchoring_enabled()
    order = list(range(len(conditions)))
    if walk:

        def bare(index: int) -> bool:
            return all(line in typed for line in segment_lines(conditions[index], index))

        def rank(index: int) -> tuple[object, ...]:
            found = (bare(index), -constant_objects(conditions[index]))
            if not simple:
                return found
            walked = walk_order(conditions[index])
            return (*found, len(walked.metric.body.triples), " ".join(segment_lines(walked, 0)))

        order.sort(key=rank)
    lines = [
        line
        for position, index in enumerate(order)
        for line in segment_lines(walk_order(conditions[index]) if walk else conditions[index], position)
        if line not in typed
    ]
    return list(dict.fromkeys(lines)) + typed


def exists_lines(spec: MeasureSpec, conditions: tuple[Condition, ...], prefix: str = "") -> list[str]:
    """Each segment is one EXISTS correlated only on ?member; mandatory segments stay AND-ed after an OR.

    An anchored condition (or the anchored OR group) has no EXISTS: the anchor subquery joined on ?member is the same
    set of members, and an engine answers the join once where it evaluates a correlated EXISTS per row. A count
    threshold's unit tests its helper's count instead (count_parts); the helpers lead the lines. Thresholds on the same
    count ("at least 1 return", "not 2 or more returns") test one helper: the side counts those facts once.
    """
    helpers: list[str] = []
    bodies: list[tuple[str, str]] = []  # each segment's test, and the test excluding it
    counted: dict[str, int] = {}  # a count's helper text (named apart as one index) -> the index that renders it
    for index, condition in enumerate(conditions):
        if index in spec.counts:
            shared = counted.setdefault(count_parts(condition, 0, prefix)[0], index)
            helper, unit = count_parts(condition, shared, prefix)
            if shared == index:
                helpers.append(helper)
            bodies.append((unit, f"(!{unit})"))
        else:
            body = "EXISTS { " + " ".join(segment_lines(condition, index, prefix)) + " }"
            bodies.append((body, "NOT " + body))
    if spec.segment_groups:
        return helpers + grouped_filters(spec, bodies)
    group = or_group(spec)
    either = (
        ["FILTER (" + " || ".join(b for b, _ in bodies[:group]) + ")"]
        if group and spec.anchor != tuple(range(group))
        else []
    )
    return (
        helpers
        + either
        + [
            "FILTER " + body[index in spec.excluded]
            for index, body in enumerate(bodies)
            if index >= group and index not in spec.anchor
        ]
    )


def grouped_filters(spec: MeasureSpec, bodies: list[tuple[str, str]]) -> list[str]:
    """One level of bracketed groups combined by segment_logic, then the mandatory segments, always AND-ed."""
    grouped = {index for _, members in spec.segment_groups for index in members}
    tops = [index for index in range(spec.segment_group) if index not in grouped]

    def item(index: int) -> str:
        return bodies[index][index in spec.excluded]

    def group(logic: str, members: tuple[int, ...]) -> str:
        return "(" + (" && " if logic == "AND" else " || ").join(item(index) for index in members) + ")"

    if spec.segment_logic == "AND":
        lines = ["FILTER " + item(index) for index in tops]
        lines += ["FILTER " + group(logic, members) for logic, members in spec.segment_groups]
    else:
        either = [item(index) for index in tops] + [group(logic, members) for logic, members in spec.segment_groups]
        lines = ["FILTER (" + " || ".join(either) + ")"]
    return lines + ["FILTER " + bodies[index][0] for index in range(spec.segment_group, len(bodies))]


def shared_segment_lines(conditions: tuple[Condition, ...], prefix: str = "") -> list[str]:
    """Segments inline on the shared-member pattern (member counts)."""
    return [line for index, item in enumerate(conditions) for line in segment_lines(item, index, prefix)]


def member_lines(
    spec: MeasureSpec, conditions: tuple[Condition, ...], prefix: str = "", dimension: str = ""
) -> list[str]:
    """The shared-member pattern of a grouped member count: the member class and the segments, with ``dimension``.

    Positive AND segments inline on the member. OR, excluded or count segments use correlated EXISTS (or a count
    helper), preceded by the registered anchor when one applies; ``dimension`` precedes a count helper so the helper
    joins the whole pattern. The inline form needs no anchor.
    """
    typed = [f"?member {iri(RDF_TYPE)} {iri(spec.member_class)} ."] if spec.member_class is not None else []
    given = [dimension] if dimension else []
    either = spec.segment_logic == "OR" and spec.segment_group > 1
    if spec.counts:
        return anchor_line(spec, conditions, prefix) + typed + given + exists_lines(spec, conditions, prefix)
    if either or spec.excluded or spec.segment_groups:
        return anchor_line(spec, conditions, prefix) + typed + exists_lines(spec, conditions, prefix) + given
    return typed + shared_segment_lines(conditions, prefix) + given


def register_measure_segments(spec: MeasureSpec, conditions: tuple[Condition, ...], anchor: bool) -> MeasureSpec:
    """The measure's execution shape with its anchor decision; with_anchor registers the condition text."""
    return with_anchor(spec, conditions, anchor)


def segment_text(spec: MeasureSpec, conditions: tuple[Condition, ...]) -> str:
    """The requested segments exactly as the registered shape renders them on its main side (never the anchor)."""
    if spec.measure.aggregate == "MEMBER_COUNT" and spec.dimension is not None:  # the grouped coverage form
        anchor = anchor_line(spec, conditions)
        return " ".join(line for line in member_lines(spec, conditions) if line not in anchor)
    return " ".join(exists_lines(spec, conditions))


def cell_names(spec: MeasureSpec) -> list[str]:
    """The projected cell variables, in order."""
    return CELL_NAME.findall(cells(spec))


def grouped_pattern(spec: MeasureSpec, conditions: tuple[Condition, ...], prefix: str, dimension: bool) -> str:
    """One side's pattern: the anchor, the fact path, optionally the dimension triple, then the segments."""
    lines = path_lines(spec, prefix) + ([dimension_line(spec, prefix)] if dimension else [])
    return " ".join(anchor_line(spec, conditions, prefix) + lines + exists_lines(spec, conditions, prefix))


def grouped_side(spec: MeasureSpec, conditions: tuple[Condition, ...]) -> str:
    """The grouped side's pattern: a nullable dimension is OPTIONAL, so a fact without its value groups as unbound."""
    if not nullable_dimension(spec):
        return grouped_pattern(spec, conditions, "", True)
    lines = [*path_lines(spec), f"OPTIONAL {{ {dimension_line(spec)} }}"]
    return " ".join(anchor_line(spec, conditions) + lines + exists_lines(spec, conditions))


def total_identity(total: str) -> str:
    """The identity cell carried by a total that sees members the grouped side cannot (no dimension value)."""
    name = TOTAL_IDENTITY.get(total)
    return f" (SUM(IF(isIRI(?member), 0, 1)) AS ?{name})" if name else ""


def render_grouped(spec: MeasureSpec, conditions: tuple[Condition, ...], source: Source) -> str:
    """The UNION form: the totals sides UNION the grouped side, ORDER BY ?d LIMIT max_groups + 2.

    Totals are never joined to the groups, so an empty grouped side keeps the totals row and no group variable
    can leak into a total.
    """
    graph = iri(source.graph)
    totals = " ".join(
        f"{{ SELECT (COUNT(DISTINCT {fact_term(spec, prefix)}) AS ?{name}){total_identity(name)} "
        f"WHERE {{ GRAPH {graph} {{ {grouped_pattern(spec, conditions, prefix, keep)} }} }} }}"
        for prefix, name, keep in TOTALS
    )
    group = (
        f"{{ SELECT ?d {cells(spec)} WHERE {{ GRAPH {graph} {{ {grouped_side(spec, conditions)} }} }} GROUP BY ?d }}"
    )
    names = ["d", *cell_names(spec), *(name for _, name, _ in TOTALS), TOTAL_IDENTITY["anyFacts"]]
    projection = " ".join(f"?{name}" for name in names)
    return "\n".join(
        [
            f"SELECT {projection} WHERE {{",
            f"  {{ {totals} }}",
            "  UNION",
            f"  {{ {group} }}",
            "}",
            f"ORDER BY ?d LIMIT {grouped_limit(spec)}",
        ]
    )


def side_lines(spec: MeasureSpec, conditions: tuple[Condition, ...]) -> list[str]:
    """The ungrouped pattern: the anchor, the fact path, then the segments; the flat form: the segments, the class."""
    if spec.flat:
        return flat_pattern(spec, conditions)
    return anchor_line(spec, conditions) + path_lines(spec) + exists_lines(spec, conditions)


def render_ungrouped(spec: MeasureSpec, conditions: tuple[Condition, ...], source: Source) -> str:
    """One statement, LIMIT 1, with only the optional registered anchor subquery."""
    lines = [f"SELECT {cells(spec)} WHERE {{", f"  GRAPH {iri(source.graph)} {{"]
    lines.extend("    " + line for line in side_lines(spec, conditions))
    lines.extend(["  }", "}", "LIMIT 1"])
    return "\n".join(lines)


def render_as_of(spec: MeasureSpec, conditions: tuple[Condition, ...], source: Source) -> str:
    """An as-of read: grouped by the snapshot date, newest first, LIMIT 1, so snapshots are never summed."""
    lines = [f"SELECT ?asOf {cells(spec)} WHERE {{", f"  GRAPH {iri(source.graph)} {{"]
    lines.extend("    " + line for line in side_lines(spec, conditions))
    # A group holding an ill-formed snapshot date sorts first, so the decoder sees it and refuses.
    lines.extend(["  }", "}", "GROUP BY ?asOf", "ORDER BY DESC(?badTimes) DESC(?asOf)", "LIMIT 1"])
    return "\n".join(lines)


def render_member_coverage(spec: MeasureSpec, conditions: tuple[Condition, ...], source: Source) -> str:
    """The member-coverage check in the UNION form over the shared-member segment pattern (no EXISTS)."""
    graph = iri(source.graph)

    def segments(prefix: str) -> list[str]:
        return member_lines(spec, conditions, prefix)

    renamed = " ".join(segments("t_"))
    total = (
        f"{{ SELECT (COUNT(DISTINCT ?member) AS ?allMembers){total_identity('allMembers')} "
        f"WHERE {{ GRAPH {graph} {{ {renamed} }} }} }}"
    )
    pattern = " ".join(member_lines(spec, conditions, "", dimension_line(spec)))
    group = f"{{ SELECT ?d {MEMBER_CELLS} WHERE {{ GRAPH {graph} {{ {pattern} }} }} GROUP BY ?d }}"
    # Members with at least one value: coverage needs counts == ?dimMembers == ?allMembers (single-valued), so a
    # member counted twice cannot cancel a member with no value; multi-valued reports the overlap instead.
    with_value = " ".join(member_lines(spec, conditions, "m_", dimension_line(spec, "m_")))
    total += f" {{ SELECT (COUNT(DISTINCT ?member) AS ?dimMembers) WHERE {{ GRAPH {graph} {{ {with_value} }} }} }}"
    head = "SELECT ?d ?count ?invalid ?allMembers ?allInvalid ?dimMembers"
    return "\n".join(
        [
            head + " WHERE {",
            f"  {{ {total} }}",
            "  UNION",
            f"  {{ {group} }}",
            "}",
            f"ORDER BY ?d LIMIT {spec.max_groups + 2}",
        ]
    )
