# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The SQL measure-shape check: admit only the compiler's registered shapes.

The SQL firewall decides statement type and access; this decides aggregate shape, which
nothing else checks. A final statement passes only if it is exactly:

- one SELECT, FROM one catalog table, with LEFT JOINs that each follow a declared
  relationship from an already-joined dataset (the many->one paths ``measure_sql`` renders);
- a WHERE conjunction of ``column op literal`` terms and ``EXISTS (SELECT 1 FROM t s WHERE
  s.k = <fact>.k AND s.col op literal ...)`` semi-joins, each correlated once, on the fact
  alias and never nested (registry shape 1); the caller's segments may instead form
  one parenthesised OR group of 2 to max_segments such EXISTS, and an AND conjunction
  may negate one as NOT EXISTS beside a positive EXISTS, never beside an OR group. Where the
  catalog serves segmentGroups (one level), an AND conjunction may hold several OR groups and a
  NOT EXISTS beside them, and the WHERE may instead be one OR of EXISTS and parenthesised AND groups of
  EXISTS / NOT EXISTS (each with a positive EXISTS); a NOT EXISTS never sits directly in an OR;
- pinned aggregate cells over the fact alias: SUM, COUNT of a column, COUNT(*),
  COUNT(DISTINCT column), MIN and MAX, never SUM or AVG of DISTINCT values, and
  the value count over the same column as the SUM;
- ungrouped, or ``GROUP BY GROUPING SETS ((key), ())`` with ``GROUPING(key)`` and the key
  projected, ordered by them, and a LIMIT (registry shape 2).

No HAVING, CTE, window, set operation or other subquery is admitted.
"""

from __future__ import annotations

import dataclasses
import re
from datetime import date, datetime

import sqlglot
from coa_common.filter_options import MAX_VALUES
from coa_common.governed_model.aggregates import TABLE
from sqlglot import TokenType, exp

from coa_serve.tier1.composer.sql.composer import MAX_DECIMAL_PRECISION
from coa_serve.tier1.measure_dialect import DIALECTS, NUMERIC_DATATYPES, SqlDialect, reserved_identifier
from coa_serve.tier1.measure_sql import DERIVED_KEY, value_cell
from coa_serve.tier1.metric_types import DatasetField, MeasureCatalog, Relationship

_CMP = (exp.EQ, exp.NEQ, exp.GT, exp.LT, exp.GTE, exp.LTE)
_MANY_TO_ONE = (Relationship.MANY_TO_ONE, Relationship.ONE_TO_ONE)
# A single-valued cell per served aggregate that reads one value as itself (not a count, a distinct count or a ratio).
_VALUE_CELLS = {
    row.trino: {value_cell(row)}
    for row in TABLE.values()
    if row.served and not (row.counts_facts or row.distinct or row.ratio)
}
# The decoder reads cells by name, so each pinned aggregate carries only its own names.
_CELL_NAMES = {
    "count": {"value_count"},
    "count_star": {"row_count"},
    "count_distinct": {"fact_count", "distinct_count", "member_count"},
    **_VALUE_CELLS,
}
_COMMON_FUNCTIONS = frozenset({"CAST", "COUNT", "GROUPING", *(name.upper() for name in _VALUE_CELLS)})
_CLAUSES = frozenset({"expressions", "from_", "joins", "where", "group", "order", "limit"})
_EXISTS_CLAUSES = frozenset({"expressions", "from_", "where"})
_MEMBERS_CLAUSES = frozenset({"expressions", "from_", "joins", "where", "distinct"})


class _Shape(Exception):
    """The statement is not a registered shape."""


def _parsed_formats(dialect: SqlDialect) -> frozenset[str]:
    """The grain formats as sqlglot reads them back in ``dialect`` (it normalises format strings)."""
    keys = [dialect.grain_key("x", grain) for grain in dialect.grain_formats]
    return frozenset(sqlglot.parse_one(str(key), read=dialect.sqlglot).args["format"].this for key in keys)


_FORMATS = {name: _parsed_formats(d) for name, d in DIALECTS.items()}


_FIXED_POINT = re.compile(r"-?([0-9]+)(?:\.([0-9]+))?")


def _conjuncts(node: exp.Expression | None) -> list[exp.Expression]:
    if node is None:
        return []
    return (
        [term for term in node.flatten() if isinstance(term, exp.Expression)] if isinstance(node, exp.And) else [node]
    )


_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ISO_INSTANT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?([+-][0-9]{2}:[0-9]{2})?"
)


def _time_literal(node: exp.Expression) -> str | None:
    """The field type a fixed ISO DATE, TIMESTAMP or TIMESTAMPTZ cast bounds; None for anything else, such as now."""
    if not (isinstance(node, exp.Cast) and isinstance(node.this, exp.Literal) and node.this.is_string):
        return None
    text = node.this.this
    if not (_ISO_DATE.fullmatch(text) or _ISO_INSTANT.fullmatch(text)):  # only the compiler's forms
        return None
    try:
        if node.to.this == exp.DataType.Type.DATE:
            date.fromisoformat(node.this.this)
            return "date"
        offset = datetime.fromisoformat(node.this.this).tzinfo is not None
    except ValueError:
        return None
    if node.to.this == exp.DataType.Type.TIMESTAMPTZ and offset:
        return "dateTimeStamp"
    return "dateTime" if node.to.this == exp.DataType.Type.TIMESTAMP and not offset else None


def _decimal_literal(node: exp.Expression) -> bool:
    """CAST('<fixed-point digits>' AS DECIMAL(p, s)) whose digits fit p and s without rounding (ATH-1)."""
    if not (isinstance(node, exp.Cast) and isinstance(node.this, exp.Literal) and node.this.is_string):
        return False
    sizes = [e.this for e in node.to.expressions if isinstance(e, exp.DataTypeParam)]
    match = _FIXED_POINT.fullmatch(node.this.this)
    if node.to.this is not exp.DataType.Type.DECIMAL or match is None or len(sizes) != 2:
        return False
    precision, scale = (int(x.this) for x in sizes)
    whole, fraction = match.group(1).lstrip("0"), match.group(2) or ""
    fits = len(fraction) <= scale and len(whole) <= precision - scale
    return fits and precision <= MAX_DECIMAL_PRECISION  # no engine DECIMAL is wider


def _literal(node: exp.Expression) -> bool:
    if isinstance(node, exp.Neg):  # only a number is negated
        node = node.this
        return (isinstance(node, exp.Literal) and not node.is_string) or _decimal_literal(node)
    return isinstance(node, (exp.Literal, exp.Boolean)) or _decimal_literal(node)


def _zoned(node: exp.Expression) -> exp.Expression | None:
    """The value under one zone step (AT TIME ZONE, or Trino's WITH_TIMEZONE) with a literal zone."""
    if isinstance(node, exp.AtTimeZone):
        value, zone = node.this, node.args.get("zone")
    elif isinstance(node, exp.Anonymous) and node.name.upper() == "WITH_TIMEZONE" and len(node.expressions) == 2:
        value, zone = node.expressions
    else:
        return None
    return value if isinstance(zone, exp.Literal) and zone.is_string else None


def _instant_column(node: exp.Expression) -> exp.Column | None:
    """The column under a time value: the column itself, or it read in a literal zone."""
    while not isinstance(node, exp.Column):
        inner = node.this if isinstance(node, exp.Paren) else _zoned(node)
        if inner is None:
            return None
        node = inner
    return node


def _key_column(node: exp.Expression) -> exp.Column | None:
    """The column under a group key: a column, or TO_CHAR of a time value with a literal format."""
    if isinstance(node, exp.TimeToStr) and isinstance(node.args.get("format"), exp.Literal):
        return _instant_column(node.this)
    return node if isinstance(node, exp.Column) else None


def _table(node: exp.Expression, catalog: MeasureCatalog) -> tuple[str, str]:
    """(alias, dataset) of a catalog table reference."""
    if not isinstance(node, exp.Table) or not node.alias:
        raise _Shape("every source must be an aliased catalog table")
    name = f"{node.db}.{node.name}" if node.db else node.name
    dataset = next((d.name for d in catalog.datasets.values() if d.table == name), None)
    if dataset is None:
        raise _Shape(f"{name!r} is not a catalog table")
    return node.alias, dataset


def _clauses(select: exp.Expression, allowed: frozenset[str]) -> None:
    extra = sorted(k for k, v in select.args.items() if v and k not in allowed)
    if extra:
        raise _Shape(f"clauses not in the registry: {extra}")


def _join(join: exp.Join, catalog: MeasureCatalog, bound: dict[str, str]) -> bool:
    """Bind one LEFT JOIN; True when it follows a relationship reversed (a child of the fact table)."""
    if join.args.get("side") != "LEFT" or join.args.get("kind"):
        raise _Shape("joins must be LEFT JOINs along declared relationships")
    alias, dataset = _table(join.this, catalog)
    pairs = []
    for term in _conjuncts(join.args.get("on")):
        if not isinstance(term, exp.EQ) or not all(isinstance(s, exp.Column) for s in (term.this, term.expression)):
            raise _Shape("a join condition must equate columns")
        near, far = (term.expression, term.this) if term.this.table == alias else (term.this, term.expression)
        if far.table != alias or near.table not in bound:
            raise _Shape("a join must link the new table to one already joined")
        pairs.append((bound[near.table], near.name, far.name))
    declared = [
        {(r.from_dataset, f, t) for f, t in zip(r.from_columns, r.to_columns, strict=True)}
        for r in catalog.relationships
        if r.to_dataset == dataset and r.cardinality in _MANY_TO_ONE
    ]
    reversed_ = [
        {(r.to_dataset, t, f) for f, t in zip(r.from_columns, r.to_columns, strict=True)}
        for r in catalog.relationships
        if r.from_dataset == dataset and r.cardinality in _MANY_TO_ONE
    ]
    if len(pairs) != len(set(pairs)) or set(pairs) not in declared + reversed_:
        raise _Shape(f"the join to {dataset!r} follows no declared many->one relationship in full")
    bound[alias] = dataset
    return set(pairs) not in declared


def _literal_fits(term: exp.Expression, declared: DatasetField | None) -> None:
    """On an engine that coerces no varchar, a plain literal has its column's type."""
    literal = term.expression.this if isinstance(term.expression, exp.Neg) else term.expression
    datatype = declared.datatype if declared is not None else None
    if isinstance(literal, exp.Boolean):
        fits = datatype == "boolean"
    elif _decimal_literal(literal):
        fits = datatype in NUMERIC_DATATYPES
    elif literal.is_string:
        fits = datatype in ("string", "iri")
    elif not literal.this.lstrip("-").isdigit():  # Athena v3 reads an untyped fraction as DOUBLE (ATH-1, F5-4)
        raise _Shape(f"{term.sql()!r} compares with an untyped fractional literal, which Athena reads as DOUBLE")
    else:
        fits = datatype in NUMERIC_DATATYPES
    if not fits:
        raise _Shape(f"{term.sql()!r} does not compare its {datatype} field with a literal of that type")


def _comparison(term: exp.Expression, bound: dict[str, str], catalog: MeasureCatalog, typed: bool = False) -> None:
    """``column op literal``; a time bound (AT TIME ZONE, a DATE/TIMESTAMPTZ value) only on a time field.

    ``typed``: the engine coerces no varchar, so every literal must have its column's type.
    """
    if not isinstance(term, _CMP):
        raise _Shape(f"{term.sql()!r} is not a column-to-literal comparison")
    column = _instant_column(term.this)
    timed = _time_literal(term.expression)
    if not (column is not None and column.table in bound and (timed or _literal(term.expression))):
        raise _Shape(f"{term.sql()!r} is not a column-to-literal comparison")
    declared = catalog.datasets[bound[column.table]].fields.get(column.name)
    zoned = column is not term.this
    if not (timed or zoned):
        if typed:
            _literal_fits(term, declared)
        return
    # A typed engine may compare any date or timestamp field with a literal of its own type.
    if declared is None or not (declared.is_time or (typed and not zoned)):
        raise _Shape(f"{term.sql()!r} applies a time bound to a field that is not time")
    # A value read in a zone is an instant; a bare column is bounded by its own type.
    bounds = "dateTimeStamp" if zoned else declared.datatype
    if timed is not None and timed != bounds:
        raise _Shape(f"{term.sql()!r} bounds a {bounds} value with a {timed} literal")


def _in_list(term: exp.Expression, bound: dict[str, str], catalog: MeasureCatalog, typed: bool) -> None:
    """``column [NOT] IN (literal, ...)``: a caller's multi-value filter, 2 to MAX_VALUES literals."""
    node = term.this if isinstance(term, exp.Not) else term
    column, members = node.this, node.expressions
    shaped = not any(node.args.get(k) for k in ("query", "unnest", "field"))
    if not (shaped and isinstance(column, exp.Column) and column.table in bound):
        raise _Shape(f"{term.sql()!r} is not a column IN a list of literals")
    declared = catalog.datasets[bound[column.table]].fields.get(column.name)
    if declared is None:
        raise _Shape(f"{column.sql()!r} is not a declared field")
    if not 2 <= len(members) <= MAX_VALUES:
        raise _Shape(f"{term.sql()!r} must list 2 to {MAX_VALUES} literals")
    for member in members:
        _list_member(column, member, declared, typed)
        if not typed and _untyped_kind(member) != _untyped_kind_of(declared):
            raise _Shape(f"{member.sql()!r} is not a literal of the {declared.datatype} field {column.sql()!r}")


def _untyped_kind(member: exp.Expression) -> str:
    """How an untyped engine reads one literal: a string, a boolean or a number."""
    if isinstance(member, exp.Boolean):
        return "boolean"
    return "string" if isinstance(member, exp.Literal) and member.is_string else "number"


def _untyped_kind_of(declared: DatasetField) -> str:
    if declared.datatype == "boolean":
        return "boolean"
    return "number" if declared.datatype in NUMERIC_DATATYPES else "string"


def _list_member(column: exp.Column, member: exp.Expression, declared: DatasetField, typed: bool) -> None:
    """One IN-list literal: of the column's type on a typed engine, a time cast only of the field's own time type."""
    timed = _time_literal(member) if typed else None
    if timed is not None:
        if timed != declared.datatype:
            raise _Shape(f"{member.sql()!r} is not a {declared.datatype} literal")
        return
    if not _literal(member):
        raise _Shape(f"{member.sql()!r} is not a literal")
    if typed:
        _literal_fits(exp.EQ(this=column, expression=member), declared)


def _members(select: exp.Select, catalog: MeasureCatalog, fact: tuple[str, str], child_join: bool) -> None:
    """``SELECT DISTINCT f.<entity key> AS member``: a members read, the cohort of its member count."""
    keys = {e.key for e in catalog.entities.values() if e.dataset == fact[1]}
    items = select.expressions
    item = items[0] if len(items) == 1 else None
    column = item.this if isinstance(item, exp.Alias) and item.alias == "member" else None
    if select.args["distinct"].args.get("on") is not None or child_join:
        raise _Shape("a members read selects DISTINCT keys along many->one joins only")
    if select.args.get("where") is None:  # the binder always names a cohort (a segment or an entity filter)
        raise _Shape("a members read selects a member set: it has a WHERE")
    if not (isinstance(column, exp.Column) and column.table == fact[0] and column.name in keys):
        raise _Shape("a members read selects only its entity's key, as member")


def _key_columns(catalog: MeasureCatalog, dataset: str) -> dict[str, str]:
    """For each entity, the column of ``dataset`` holding its key (the key itself, or one declared FK)."""
    out: dict[str, str] = {}
    for entity in catalog.entities.values():
        if entity.dataset == dataset:
            out[entity.name] = entity.key
            continue
        fks = [
            r.from_columns[0]
            for r in catalog.relationships
            if r.from_dataset == dataset and r.to_dataset == entity.dataset and r.to_columns == (entity.key,)
        ]
        if len(fks) == 1:
            out[entity.name] = fks[0]
    return out


def _exists(node: exp.Exists, catalog: MeasureCatalog, fact: tuple[str, str], typed: bool) -> None:
    inner = node.this
    if not isinstance(inner, exp.Select):
        raise _Shape("EXISTS must hold one SELECT")
    _clauses(inner, _EXISTS_CLAUSES)
    if [e.sql() for e in inner.expressions] != ["1"]:
        raise _Shape("EXISTS must select 1")
    alias, dataset = _table(inner.args["from_"].this, catalog)
    terms = _conjuncts(inner.args.get("where") and inner.args["where"].this)
    if not terms or not _correlation(terms[0], (alias, dataset), fact, catalog):
        raise _Shape("EXISTS must first correlate its table with the fact on one entity's key")
    for term in terms[1:]:
        if isinstance(term, exp.In) or (isinstance(term, exp.Not) and isinstance(term.this, exp.In)):
            _in_list(term, {alias: dataset}, catalog, typed)
        else:
            _comparison(term, {alias: dataset}, catalog, typed)


def _correlation(term: exp.Expression, inner: tuple[str, str], fact: tuple[str, str], catalog: MeasureCatalog) -> bool:
    """``inner.k = fact.k`` where both columns hold the same entity's key along declared relationships."""
    sides = (term.this, term.expression) if isinstance(term, exp.EQ) else ()
    if not all(isinstance(s, exp.Column) for s in sides) or {s.table for s in sides} != {inner[0], fact[0]}:
        return False
    by_alias = {s.table: s.name for s in sides}
    inner_keys, fact_keys = _key_columns(catalog, inner[1]), _key_columns(catalog, fact[1])
    return any(inner_keys[e] == by_alias[inner[0]] and fact_keys.get(e) == by_alias[fact[0]] for e in inner_keys)


def _where(
    select: exp.Select, catalog: MeasureCatalog, bound: dict[str, str], fact: tuple[str, str], typed: bool
) -> int:
    """Check the WHERE conjunction; return how many EXISTS it holds."""
    exists, groups, negated = 0, 0, 0
    where = select.args.get("where")
    for term in _conjuncts(where.this if where else None):
        if isinstance(term, exp.Exists):
            _exists(term, catalog, fact, typed)
            exists += 1
        elif isinstance(term, exp.Not) and isinstance(term.this, exp.Exists):
            if not catalog.allow_exclusion:
                raise _Shape("NOT EXISTS is not served: segment exclusion is turned off")
            _exists(term.this, catalog, fact, typed)
            exists, negated = exists + 1, negated + 1
        elif isinstance(term, exp.In) or (isinstance(term, exp.Not) and isinstance(term.this, exp.In)):
            _in_list(term, bound, catalog, typed)
        elif isinstance(term, exp.Or) or (isinstance(term, exp.Paren) and isinstance(term.this, exp.Or)):
            # AND-flattening unwraps the group's parentheses; a top-level a AND b OR c is an Or of non-EXISTS.
            groups += 1
            exists += _any_of(term if isinstance(term, exp.Or) else term.this, catalog, fact, typed, first=groups == 1)
        else:
            _comparison(term, bound, catalog, typed)
    if negated and exists == negated:  # an exclusion narrows a positive segment, never stands alone
        raise _Shape("NOT EXISTS stands only beside a positive segment EXISTS")
    if negated and groups and not catalog.serves_segment_groups:  # a bracketed group is a positive item
        raise _Shape("NOT EXISTS is not served beside an OR group")
    return exists


def _any_of(group: exp.Or, catalog: MeasureCatalog, fact: tuple[str, str], typed: bool, *, first: bool) -> int:
    """The one flat OR group of segment EXISTS, 2 to max_segments of them; return its size."""
    flat = [m for m in group.flatten(unnest=False) if isinstance(m, exp.Expression)]  # a nested group stays one
    grouped = catalog.serves_segment_groups
    members = [m for m in flat if isinstance(m, exp.Exists) or (grouped and _is_all_of(m))]
    if (not first and not grouped) or len(members) != len(flat):
        raise _Shape("a WHERE takes at most one OR group, and only of segment EXISTS terms")
    if not 2 <= len(members) <= catalog.max_segments:
        raise _Shape(f"an OR group holds 2 to {catalog.max_segments} segments, not {len(members)}")
    held = 0
    for member in members:
        if isinstance(member, exp.Exists):
            _exists(member, catalog, fact, typed)
            held += 1
        else:
            held += _all_of(member.this, catalog, fact, typed)
    return held


def _is_all_of(node: exp.Expression) -> bool:
    return isinstance(node, exp.Paren) and isinstance(node.this, exp.And)


def _all_of(group: exp.And, catalog: MeasureCatalog, fact: tuple[str, str], typed: bool) -> int:
    """A bracketed AND group inside an OR: EXISTS terms, a NOT EXISTS beside a positive one; its size."""
    terms = _conjuncts(group)
    positive = [t for t in terms if isinstance(t, exp.Exists)]
    negated = [t.this for t in terms if isinstance(t, exp.Not) and isinstance(t.this, exp.Exists)]
    if len(positive) + len(negated) != len(terms) or len(terms) < 2:
        raise _Shape("an AND group in an OR holds only segment EXISTS terms, at least two")
    if not positive:
        raise _Shape("NOT EXISTS stands only beside a positive segment EXISTS")
    if negated and not catalog.allow_exclusion:
        raise _Shape("NOT EXISTS is not served: segment exclusion is turned off")
    for term in [*positive, *negated]:
        _exists(term, catalog, fact, typed)
    return len(terms)


def _grouping_column(node: exp.Grouping) -> exp.Expression | None:
    args = node.expressions or [node.this]
    return args[0] if len(args) == 1 and _key_column(args[0]) is not None else None


def _cell(node: exp.Expression, fact: str) -> tuple[str, str]:
    """(kind, column) of one pinned aggregate cell over the fact alias."""
    arg = node.this
    if isinstance(node, exp.Count) and isinstance(arg, exp.Star):
        return "count_star", "*"
    distinct = isinstance(arg, exp.Distinct)
    column = arg.expressions[0] if distinct and len(arg.expressions) == 1 else arg
    if not isinstance(column, exp.Column) or column.table != fact:
        raise _Shape(f"{node.sql()!r} must aggregate one fact column")
    if not distinct:
        kind = node.key
    elif isinstance(node, exp.Count):
        kind = "count_distinct"
    else:
        raise _Shape(f"{node.sql()!r} is not a pinned aggregate")
    if not isinstance(node, exp.AggFunc) or kind not in _CELL_NAMES or isinstance(node, exp.Window):
        raise _Shape(f"{node.sql()!r} is not a pinned aggregate")
    return kind, column.sql()


def _counted_column(alias: str, column: str, catalog: MeasureCatalog, fact: tuple[str, str]) -> None:
    """fact_count counts the FROM table's key; member_count counts an entity's key on that table."""
    base = catalog.datasets[fact[1]]
    pinned = {
        # A part of a composite key would under-count facts; only a single-column key is a fact count.
        "fact_count": {f"{fact[0]}.{base.primary_key[0]}"} if len(base.primary_key) == 1 else set(),
        "member_count": {f"{fact[0]}.{e.key}" for e in catalog.entities.values() if e.dataset == base.name},
    }
    if alias in pinned and column not in pinned[alias]:
        raise _Shape(f"{alias} must count the key of {base.name!r}, not {column}")


def _projection(select: exp.Select, fact: str) -> dict[str, exp.Expression]:
    """Check the cells; return the group-by projections (GROUPING() and the key) by kind."""
    grouping: dict[str, exp.Expression] = {}
    cells: list[tuple[str, str]] = []
    for item in select.expressions:
        node = item.this if isinstance(item, exp.Alias) else item
        if isinstance(node, exp.Grouping) and _grouping_column(node) is not None and item.alias == "is_total":
            grouping["grouping"] = item
        elif _key_column(node) is not None and item.alias == "group_key":
            grouping["key"] = item
        elif (_key_column(node) or _instant_column(node)) is not None and item.alias == "as_of":
            grouping["as_of"] = item
        else:
            cell = _cell(node, fact)
            if item.alias not in _CELL_NAMES[cell[0]]:
                raise _Shape(f"{item.sql()!r} is not named as its registered cell")
            cells.append(cell)
    sums = {c for k, c in cells if k == "sum"}
    counts = {c for k, c in cells if k == "count"}
    if not cells or counts - sums or (sums and not counts):
        raise _Shape("the value count must be over the summed column")
    return grouping


def _limit(select: exp.Select) -> int | None:
    limit = select.args.get("limit")
    if limit is None:
        return None
    value = limit.expression
    if not isinstance(value, exp.Literal) or value.is_string or not value.this.isdigit():
        raise _Shape("LIMIT must be an integer literal")
    return int(value.this)


def _group_items(group: exp.Group | None) -> list[exp.Expression] | None:
    """Every item of the GROUP BY, or None for a GROUP BY ALL or WITH TOTALS (and for no GROUP BY).

    sqlglot 30.8 keeps GROUPING SETS, ROLLUP and CUBE in arguments of their own and later releases list them with the
    plain keys, so reading only ``expressions`` would miss items on one release or the other.
    """
    if group is None or group.args.get("all") or group.args.get("totals"):
        return None
    sets = [item for kind in ("grouping_sets", "rollup", "cube") for item in group.args.get(kind) or []]
    return [*group.expressions, *sets]


def _as_of(select: exp.Select, as_of: exp.Expression) -> None:
    """The AS_OF shape: GROUP BY the snapshot time, ORDER BY as_of DESC, LIMIT 1."""
    items = _group_items(select.args.get("group"))
    order = select.args["order"].expressions if select.args.get("order") else []
    if items is None or len(items) != 1 or items[0].sql() != as_of.this.sql():
        raise _Shape("an as-of read groups by its snapshot time only")
    if len(order) != 1 or order[0].this.sql() not in {"as_of", as_of.this.sql()} or not order[0].args.get("desc"):
        raise _Shape("an as-of read orders by the snapshot time, newest first")
    if order[0].args.get("nulls_first"):
        raise _Shape("an as-of read sorts snapshots without a date last")
    if _limit(select) != 1:
        raise _Shape("an as-of read is limited to its one latest snapshot")


def _grouped(select: exp.Select, grouping: dict[str, exp.Expression], max_groups: int) -> None:
    if "as_of" in grouping:
        if len(grouping) != 1:
            raise _Shape("an as-of read projects no group key")
        _as_of(select, grouping["as_of"])
        return
    group = select.args.get("group")
    if group is None:
        if grouping or select.args.get("order") or _limit(select) not in (None, 1):
            raise _Shape("an ungrouped read projects no group key, has no ORDER BY, and at most LIMIT 1")
        return
    if _limit(select) != max_groups + 2:
        raise _Shape(f"a grouped read is limited to maxGroups + 2 = {max_groups + 2} rows")
    sets = _group_items(group)
    if sets is None or len(sets) != 1 or not isinstance(sets[0], exp.GroupingSets) or len(grouping) != 2:
        raise _Shape("a grouped read is GROUP BY GROUPING SETS ((key), ()) with GROUPING(key) and the key")
    key = grouping["key"].this if isinstance(grouping["key"], exp.Alias) else grouping["key"]
    expected = f"GROUPING SETS (({key.sql()}), ())"
    marked = _grouping_column(grouping["grouping"].this)
    if sets[0].sql() != expected or marked is None or marked.sql() != key.sql():
        raise _Shape(f"the grouping sets must be {expected}")
    order = select.args["order"].expressions if select.args.get("order") else []
    names = [{item.alias, item.this.sql()} for item in (grouping["grouping"], grouping["key"])]
    spelled = len(order) == 2 and all(o.this.sql() in n for o, n in zip(order, names, strict=True))
    if not spelled or not order[0].args.get("desc") or order[1].args.get("desc") or not select.args.get("limit"):
        raise _Shape("a grouped read orders by the total marker (descending) then the key, and is limited")
    if order[1].args.get("nulls_first"):
        # A NULL key sorted first could push a keyed group past the LIMIT, hiding an overflow.
        raise _Shape("the group key must sort NULLs last")


def _declared_dimension(
    key: exp.Expression, bound: dict[str, str], catalog: MeasureCatalog, *, time: bool = False
) -> None:
    """GROUP BY only on a declared dimension; time functions, and any as-of key, only on time fields."""
    column = _key_column(key) or _instant_column(key)
    dataset = bound.get(column.table) if column is not None else None
    declared = catalog.datasets[dataset].fields.get(column.name) if column is not None and dataset else None
    needs_time = time or key is not column
    if declared is None or not declared.dimension or (needs_time and not declared.is_time):
        raise _Shape(f"{key.sql()!r} is not a declared dimension")


def _functions(select: exp.Select, dialect: SqlDialect) -> None:
    """Time keys use a registered grain format."""
    for node in select.find_all(exp.TimeToStr):
        fmt = node.args.get("format")
        if not isinstance(fmt, exp.Literal) or fmt.this not in _FORMATS[dialect.name]:
            raise _Shape(f"{node.sql()!r} is not a registered {dialect.name} time key")


def _called(sql: str, dialect: SqlDialect) -> None:
    """Only functions the compiler renders in ``dialect``, and no identifier the engine reserves.

    sqlglot maps TO_CHAR onto Trino too, and parses reserved words after a dot.
    """
    tokens = sqlglot.tokenize(sql, read=dialect.sqlglot)
    for token, after in zip(tokens, tokens[1:], strict=False):
        called = token.token_type is TokenType.VAR and after.token_type is TokenType.L_PAREN
        if called and token.text.upper() not in _COMMON_FUNCTIONS | dialect.functions:
            raise _Shape(f"{token.text!r} is not a {dialect.name} function the compiler renders")
    reserved = reserved_identifier(sql, dialect)
    if reserved is not None:
        raise _Shape(f"{dialect.name} reserves {reserved!r} as an identifier")


def _derived(node: exp.Subquery) -> tuple[exp.Table, exp.Expression]:
    """(table, key) of ``(SELECT a.*, <key> AS coa_time_key FROM table a) a``, the only derived table admitted."""
    inner, alias = node.this, node.alias
    if not isinstance(inner, exp.Select):
        raise _Shape("a derived table must be one SELECT")
    _clauses(inner, frozenset({"expressions", "from_"}))
    table = inner.args["from_"].this
    items = inner.expressions
    star = len(items) == 2 and isinstance(items[0], exp.Column) and isinstance(items[0].this, exp.Star)
    if not (star and items[0].table == alias and isinstance(table, exp.Table) and table.alias == alias):
        raise _Shape("a derived table projects its own table's columns under the same alias")
    if not (isinstance(items[1], exp.Alias) and items[1].alias == DERIVED_KEY):
        raise _Shape(f"a derived table adds only the {DERIVED_KEY} column")
    return table, items[1].this


def _inline_derived_key(select: exp.Select) -> None:
    """Read a derived time key back as the expression it projects, so the shapes below check it as usual.

    Only for engines whose GROUPING() takes columns, and at most one derived table.
    """
    holders = [select.args["from_"], *(select.args.get("joins") or [])]
    derived = [h.this for h in holders if isinstance(h.this, exp.Subquery)]
    if len(derived) > 1:
        raise _Shape("at most one derived table projects a time key")
    for node in derived:
        alias = node.alias
        table, key = _derived(node)
        node.replace(table)
        for column in list(select.find_all(exp.Column)):
            if column.table == alias and column.name == DERIVED_KEY:
                column.replace(key.copy())


def _check(sql: str, catalog: MeasureCatalog, dialect: SqlDialect) -> None:
    _called(sql, dialect)
    trees = sqlglot.parse(sql, read=dialect.sqlglot)
    if len(trees) != 1 or not isinstance(trees[0], exp.Select):
        raise _Shape("the final query must be one SELECT")
    select = trees[0]
    if not dialect.grouping_by_expression:
        if any(not isinstance(a, exp.Column) for g in select.find_all(exp.Grouping) for a in g.expressions or [g.this]):
            raise _Shape(f"{dialect.name} takes only column references inside GROUPING()")
        _inline_derived_key(select)
    _functions(select, dialect)
    # Only the datasets of this dialect's sources are tables the statement may read.
    catalog = dataclasses.replace(
        catalog, datasets={k: d for k, d in catalog.datasets.items() if d.dialect == dialect.name}
    )
    members = select.args.get("distinct") is not None
    _clauses(select, _MEMBERS_CLAUSES if members else _CLAUSES)
    fact, base = _table(select.args["from_"].this, catalog)
    bound = {fact: base}
    children = [_join(join, catalog, bound) for join in select.args.get("joins") or []]
    exists = _where(select, catalog, bound, (fact, base), dialect.typed_literals)
    if sum(1 for _ in select.find_all(exp.Select)) != 1 + exists:
        raise _Shape("no subquery other than the EXISTS semi-joins is admitted")
    if members:
        _members(select, catalog, (fact, base), any(children))
    else:
        _aggregates(select, catalog, bound, (fact, base), any(children))


def _aggregates(
    select: exp.Select, catalog: MeasureCatalog, bound: dict[str, str], fact: tuple[str, str], child_join: bool
) -> None:
    """The cells of an aggregate read: counted columns, the pinned cells, and the group-by projections."""
    for item in select.expressions:
        if (
            isinstance(item, exp.Alias)
            and isinstance(item.this, exp.Count)
            and isinstance(item.this.this, exp.Distinct)
        ):
            _counted_column(item.alias, item.this.this.expressions[0].sql(), catalog, fact)
    grouping = _projection(select, fact[0])
    for kind in ("key", "as_of"):
        if kind in grouping:
            _declared_dimension(grouping[kind].this, bound, catalog, time=kind == "as_of")
    _grouped(select, grouping, catalog.max_groups)
    if child_join and {i.alias for i in select.expressions} != {"is_total", "group_key", "member_count"}:
        raise _Shape("a join to a child of the fact table is admitted only for a grouped member count")


def measure_shape_error(sql: str, catalog: MeasureCatalog, *, dialect: str = "POSTGRESQL") -> str | None:
    """Why ``sql``, read in ``dialect``, is not one of the compiler's registered shapes, or None when it is."""
    spec = DIALECTS.get(dialect)
    if spec is None:
        return f"SQL dialect {dialect!r} is not rendered"
    try:
        _check(sql, catalog, spec)
    except _Shape as err:
        return str(err)
    except (sqlglot.errors.SqlglotError, KeyError, AttributeError, IndexError) as err:
        return f"not a registered shape ({type(err).__name__})"
    return None
