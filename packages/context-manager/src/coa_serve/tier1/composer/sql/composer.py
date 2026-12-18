# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Query composer for parameterized metrics (Part A, SQL).

Takes a parameterized metric and a resolved request and renders one top-level
``SELECT`` from the metric's typed body (joins + filters) — no raw SQL in the
definition, so the same body can render to SQL now and SPARQL later. Pure logic:
no I/O, no execution.

Values bind as sqlglot-rendered literals, never string interpolation. Expected
failures (undeclared field, out-of-bounds value, unbound parameter) return a typed
``ComposeRefusal`` rather than raising. Full-statement SQL metrics are not fragments
and never reach the composer — they run on the legacy substitution path.

Types live in ``metric_types.py``. Spec: ``adr-business-layer.md``.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

import sqlglot
import structlog
from coa_common.governed_model._shape import is_table
from coa_common.governed_model.aggregates import TABLE, Aggregate, AggregateTableError

from coa_serve.tier1.metric_types import (
    Agg,
    ComposeOk,
    ComposeRefusal,
    ComposeResult,
    Condition,
    Filter,
    FragmentMetric,
    Join,
    MetricMeasure,
    MetricParameter,
    Op,
    ParamType,
    Placeholder,
    Polarity,
    Read,
    RefusalReason,
    Relationship,
    ResolvedCall,
    segment_limits_refusal,
    segment_logic_refusal,
)

logger = structlog.get_logger(__name__)

# The composer's COUNT counts distinct members: it is the served distinct-count row (load_table checks there is one).
_MEMBER_COUNT = next(row for row in TABLE.values() if row.served and row.distinct)
_COMPOSED = frozenset(agg.value for agg in Agg)


def aggregate_of(agg: Agg) -> Aggregate:
    """The aggregate table's row for a composer aggregate."""
    return _MEMBER_COUNT if agg is Agg.COUNT else TABLE[agg.name]


def composer_agg(row: Aggregate) -> Agg | ComposeRefusal:
    """The composer aggregate a served row composes as; any count composes as the composer's member count."""
    if not row.served:
        return ComposeRefusal(RefusalReason.UNSUPPORTED_FEATURE, f"the composer does not render {row.name.lower()}")
    if row.distinct or row.counts_facts:
        return Agg.COUNT
    if row.name.lower() not in _COMPOSED:
        raise AggregateTableError(f"aggregates.tsv serves {row.name}, which the SQL composer has no aggregate for")
    return Agg(row.name.lower())


_SQL_OP: dict[Op, str] = {
    Op.EQ: "=",
    Op.NE: "<>",
    Op.GT: ">",
    Op.LT: "<",
    Op.GTE: ">=",
    Op.LTE: "<=",
}


def compose(call: ResolvedCall) -> ComposeResult:
    """Render one SELECT from a resolved request.

    Validates each condition's parameters, then builds the query from the typed
    bodies joined on the shared member. Returns a typed refusal for any expected
    failure.
    """
    # Zero conditions is a valid "all members" query (e.g. "how many customers") —
    # no filters, just the member space. The matcher only emits this when the sentence
    # names the member subject, so an empty/garbage sentence still declines upstream.
    every = call.every_condition()
    excluded = sum(1 for c in every if c.polarity is Polarity.EXCLUDE)
    limits = segment_logic_refusal(call.logic, "logic") or segment_limits_refusal(
        len(every), excluded, max_conditions=call.max_conditions
    )
    if limits is not None:  # every path that composes, the matcher's included
        return limits
    space = call.space
    if not is_table(space.source_table):
        return ComposeRefusal(RefusalReason.BAD_DEFINITION, "the member table is not a table name")

    group = _resolve_group_by(call)
    if isinstance(group, ComposeRefusal):
        return group
    group_col, group_gj = group

    measured = _measure_parts(call, group_gj)
    if isinstance(measured, ComposeRefusal):
        return measured
    measure, measure_col, measure_joins, measure_where = measured

    group_join = _render_join(group_gj, {}) if group_gj is not None else None

    projection = _projection(space.member_key, call, measure, measure_col, group_col, measure_where)
    if isinstance(projection, ComposeRefusal):
        return projection

    body = _render_conditions(call)
    if isinstance(body, ComposeRefusal):
        return body
    joins, wheres = body
    joins.extend(measure_joins)
    if group_join is not None and group_join not in joins:
        joins.append(group_join)

    return ComposeOk(_assemble(projection, space.source_table, space.alias, joins, wheres, group_col))


def _resolve_group_by(call: ResolvedCall) -> tuple[str | None, Join | None] | ComposeRefusal:
    """The group-by column and, for a join-backed dimension, the join it needs."""
    if call.group_by is None:
        return None, None
    raw = call.space.dimensions.get(call.group_by)
    if raw is None:
        return ComposeRefusal(RefusalReason.UNKNOWN_DIMENSION, f"no dimension {call.group_by!r}")
    # A join-backed group-by dimension ("per studio_city", a column on the workouts
    # join) must bring its own join, or the GROUP BY references an unjoined alias.
    group_join = call.space.dimension_joins.get(call.group_by)
    if group_join is not None and any(
        j.table == group_join.table for c in call.every_condition() for j in c.metric.joins
    ):
        # The group's join is not the condition's row: a member would be counted under every
        # group of every such row, not the one the condition matched.
        return ComposeRefusal(
            RefusalReason.UNSUPPORTED_COMPOSITION, f"grouping by {call.group_by!r} on rows a condition also filters"
        )
    return raw, group_join


def _measure_parts(
    call: ResolvedCall, group_gj: Join | None
) -> tuple[MetricMeasure | None, str, list[str], str] | ComposeRefusal:
    """The requested measure's rendered parts (empty when none), refusing a fan-out risk."""
    if call.measure is None:
        return None, "", [], ""
    resolved = _resolve_measure(call)
    if isinstance(resolved, ComposeRefusal):
        return resolved
    fan = _fan_out_refusal(resolved[0], group_gj)
    if fan is not None:
        return fan
    return resolved


def _render_conditions(call: ResolvedCall) -> tuple[list[str], list[str]] | ComposeRefusal:
    """Render every condition's joins and WHERE terms in order, refusing on the first failure.

    Every condition is an existence check on the member key, with or without a measure: a
    segment only selects members and never contributes rows, so a member with two matching
    segment rows still has each of its facts aggregated once.
    """
    if call.groups:
        return _render_grouped(call)
    joins: list[str] = []
    wheres: list[str] = []
    for i, cond in enumerate(call.conditions):
        rendered = _unconsumed_refusal(cond) or _render_member_exists(cond, i, call.space)
        if isinstance(rendered, ComposeRefusal):
            return rendered
        cond_joins, cond_where = rendered
        joins.extend(cond_joins)
        if cond_where:
            wheres.append(cond_where)
    if call.logic == "OR" and len(wheres) > 1:  # one flat group of the same existence checks
        if any(c.polarity is Polarity.EXCLUDE for c in call.conditions):
            return ComposeRefusal(RefusalReason.UNSUPPORTED_FEATURE, "an excluded condition needs an AND group")
        wheres = [f"({' OR '.join(wheres)})"]
    return joins, wheres


def _render_grouped(call: ResolvedCall) -> tuple[list[str], list[str]] | ComposeRefusal:
    """The call's items, its conditions and each bracketed group, combined by its logic.

    A group is its conditions' existence checks joined by its logic, in brackets. An excluded condition is a NOT
    EXISTS conjunct of an AND level, never on an OR level, and never without a positive item beside it.
    """
    levels = [(call.logic, call.conditions, len(call.groups))] + [(g.logic, g.conditions, 0) for g in call.groups]
    for logic, conditions, groups in levels:
        refusal = _level_refusal(logic, conditions, groups)
        if refusal is not None:
            return refusal
    joins: list[str] = []
    rendered: list[list[str]] = []
    index = 0
    for conditions in [call.conditions, *(g.conditions for g in call.groups)]:
        terms: list[str] = []
        for cond in conditions:
            one = _unconsumed_refusal(cond) or _render_member_exists(cond, index, call.space)
            if isinstance(one, ComposeRefusal):
                return one
            index += 1
            joins.extend(one[0])
            if one[1]:
                terms.append(one[1])
        rendered.append(terms)
    items = rendered[0] + [f"({f' {g.logic} '.join(t)})" for g, t in zip(call.groups, rendered[1:], strict=True)]
    return joins, items if call.logic == "AND" else [f"({' OR '.join(items)})"]


def _level_refusal(logic: str, conditions: tuple[Condition, ...], groups: int) -> ComposeRefusal | None:
    """Exclusion beside a positive item of an AND level; a group is one positive item of its level."""
    excluded = sum(1 for c in conditions if c.polarity is Polarity.EXCLUDE)
    if not excluded:
        return None
    if logic == "OR" and len(conditions) + groups > 1:
        return ComposeRefusal(RefusalReason.UNSUPPORTED_FEATURE, "an excluded condition needs an AND group")
    if excluded == len(conditions) + groups:
        return ComposeRefusal(RefusalReason.UNSUPPORTED_FEATURE, "an exclusion needs a positive condition beside it")
    return None


def _unconsumed_refusal(cond: Condition) -> ComposeRefusal | None:
    """Refuse a supplied value that no filter of the metric reads, instead of ignoring it.

    Values for the metric's declared measure parameters (a preset may bind them) are not
    cohort filters, so they are left to the measure path.
    """
    consumed = {f.param for f in cond.metric.filters if f.param is not None}
    consumed |= {name for m in cond.metric.measures.values() for name in m.parameters}
    unconsumed = sorted(set(cond.params) - consumed)
    if not unconsumed:
        return None
    return ComposeRefusal(RefusalReason.UNDECLARED_FIELD, f"{cond.metric.name!r} does not use {unconsumed}")


def _remap(identifier: str, amap: dict[str, str]) -> str:
    """Swap the ``alias.`` prefix of a dotted identifier per the alias map (else unchanged)."""
    alias, dot, col = identifier.partition(".")
    return f"{amap[alias]}{dot}{col}" if dot and alias in amap else identifier


def _assemble(
    projection: str,
    source_table: str,
    canon_alias: str,
    joins: list[str],
    wheres: list[str],
    group_col: str | None,
) -> str:
    """Stitch the rendered pieces into one SELECT, dropping the clauses not needed."""
    clauses = [
        f"SELECT {projection}",
        f"FROM {_table_sql(source_table)} {canon_alias}",
        *joins,
        f"WHERE {' AND '.join(wheres)}" if wheres else "",
        f"GROUP BY {group_col}" if group_col else "",
    ]
    return "\n".join(c for c in clauses if c)


def _render_member_exists(cond, index: int, space) -> tuple[list[str], str] | ComposeRefusal:
    """Render a condition as "this member has a fact satisfying it": [NOT] EXISTS on the member key.

    A condition means "the member has SOME fact (row) matching it" — evaluated per member,
    independently of every other condition. The member is identified by ``member_key``,
    which need not be unique in the member table (Olist: one ``customers`` row per order,
    one ``customer_unique_id`` per person). So the check is correlated on the member key,
    never on whichever member row a join happens to start from — otherwise "bought A and
    B" would only count members who did both on the same member row (the same order).

    Two shapes, chosen by what the condition's joins are anchored on:

    - anchored on the member key itself (``p.mid = m.id``): correlate the first join
      directly on it — no self-join needed, since that column IS the member identity;
    - anchored on another member column (``o.customer_id = c.customer_id``), or no joins at
      all (a member attribute): go through the member table, keyed on the member key, so
      every row of the member counts ("customers in sao paulo" = has a row in sao paulo).

    EXCLUDE is the same check negated. NULL-safety comes for free: a NULL predicate is not
    true inside EXISTS, so it never excludes a member.
    """
    metric = cond.metric
    alias, member_col = space.alias, space.member_column
    member_ref = f"{alias}.{member_col}"
    amap = {j.alias: f"{j.alias}_{index}" for j in metric.joins}

    first = metric.joins[0] if metric.joins else None
    anchored_on_key = first is not None and any(member_ref in (o.left, o.right) for o in first.on)
    if anchored_on_key:
        # The first join's ON already ties to the member key on the OUTER alias.
        body_from = f"{first.table} {amap[first.alias]}"
        rest = metric.joins[1:]
        correlation = " AND ".join(f"{_remap(o.left, amap)} = {_remap(o.right, amap)}" for o in first.on)
    else:
        # Go through the member table so the correlation is on the member key.
        inner = f"{alias}_k{index}"
        amap[alias] = inner
        body_from = f"{_table_sql(space.source_table)} {inner}"
        rest = list(metric.joins)
        correlation = f"{inner}.{member_col} = {member_ref}"

    terms = [correlation]
    for f in metric.filters:
        if cond.polarity is Polarity.EXCLUDE and _omitted_when_negated(metric, f, cond.params):
            # The author marked this default as a cutoff for ASSERTING the fact ("uses Netflix"
            # = score above 0.5): denying it without a qualifier ("doesn't use Netflix") denies
            # it at every level — no row at all, not "no row above the default".
            continue
        rendered = _render_filter(metric, f, cond.params, amap)
        if isinstance(rendered, ComposeRefusal):
            return rendered
        terms.append(rendered)
    joins_sql = "".join(f" {_render_join(j, amap)}" for j in rest)
    exists = f"EXISTS (SELECT 1 FROM {body_from}{joins_sql} WHERE {' AND '.join(terms)})"
    return [], f"NOT {exists}" if cond.polarity is Polarity.EXCLUDE else exists


def _omitted_when_negated(metric: FragmentMetric, f: Filter, supplied: dict[str, object]) -> bool:
    """True when ``f`` uses an unsupplied parameter the author marked ``omit_when_negated``."""
    param = metric.parameters.get(f.param) if f.param is not None else None
    return param is not None and param.omit_when_negated and f.param not in supplied


def _render_join(j: Join, amap: dict[str, str]) -> str:
    on = " AND ".join(f"{_remap(o.left, amap)} = {_remap(o.right, amap)}" for o in j.on)
    return f"JOIN {j.table} {amap.get(j.alias, j.alias)} ON {on}"


def _render_filter(
    metric: FragmentMetric | MetricMeasure, f: Filter, supplied: dict[str, object], amap: dict[str, str]
) -> str | ComposeRefusal:
    # The composed text is read as Trino and runs as is on Athena, so its numbers are typed (ATH-1).
    return render_predicate(metric.parameters, f, supplied, amap, exact=True)


def render_predicate(
    parameters: dict[str, MetricParameter],
    f: Filter,
    supplied: dict[str, object],
    amap: dict[str, str],
    *,
    exact: bool = False,
) -> str | ComposeRefusal:
    """Render one typed filter as ``alias.column op literal``, binding and validating its parameter.

    ``amap`` swaps the column's ``alias.`` (or ``dataset.``) prefix for the alias in the query.
    ``exact`` types fractional numbers as DECIMAL(p, s) (``exact_literal``).
    """
    value = bind_filter_value(parameters, f, supplied)
    if isinstance(value, ComposeRefusal):
        return value
    if isinstance(value, Placeholder):
        return f"{_remap(f.column, amap)} {_SQL_OP[f.op]} :{value.name}"
    literal = exact_literal(value) if exact else render_literal(value)
    if isinstance(literal, ComposeRefusal):
        return literal
    return f"{_remap(f.column, amap)} {_SQL_OP[f.op]} {literal}"


def bind_filter_value(
    parameters: dict[str, MetricParameter], f: Filter, supplied: dict[str, object]
) -> object | ComposeRefusal:
    """The value one filter compares with: its bound, validated parameter, or its stored literal."""
    if f.param is not None:
        param = parameters.get(f.param)
        if param is None:
            return ComposeRefusal(RefusalReason.BAD_DEFINITION, f"filter uses undeclared {f.param!r}")
        value = supplied.get(f.param, param.default)
        if value is None:
            return ComposeRefusal(RefusalReason.UNBOUND_PARAMETER, f"{f.param!r} has no value")
        if isinstance(value, Placeholder):
            return value
        # _validate returns the value coerced to its declared type, so a number
        # supplied as the wire string "0.8" renders unquoted. Rendering is by Python
        # type, so coercion must happen here, not be assumed of the caller.
        return validate_value(param, value)
    if f.value is None:
        return ComposeRefusal(RefusalReason.BAD_DEFINITION, f"filter on {f.column!r} has neither a param nor a value")
    rendered: object = f.value
    # A stored literal arrives as a String (Smithy MetricFilter.value). For an ordering
    # comparison a numeric-looking literal is a number, not a lexical string compare —
    # render `age > 18`, not `age > '18'`. EQ/NE keep the string so a varchar category
    # (`zip = '90210'`) is not broken into an integer compare. (A typed quick fix; a
    # column-type-aware coercion would also cover EQ — tracked separately.)
    if isinstance(rendered, str) and f.op in (Op.GT, Op.LT, Op.GTE, Op.LTE):
        coerced = _coerce_number(rendered)
        if coerced is not None:
            rendered = coerced
    return rendered


_DECIMAL_TOKEN = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def render_comparison(column: str, op: Op, value: object) -> str:
    """``column op literal`` with the value rendered exactly as given (no numeric coercion)."""
    return comparison(column, op, render_literal(value))


def comparison(column: str, op: Op, literal: str) -> str:
    """``column op literal`` for an already rendered literal."""
    return f"{column} {_SQL_OP[op]} {literal}"


def finite_decimal(value: object) -> Decimal | None:
    """The value as a finite Decimal, else None (dates/words, and Decimal's nan/inf).

    A string must be one plain ASCII decimal token: Decimal() alone would also read a
    padded (" 0.6", or with a trailing newline) or underscored ("0.6_0") string as 0.6.
    """
    if isinstance(value, bool) or (isinstance(value, str) and not _DECIMAL_TOKEN.fullmatch(value)):
        return None
    try:
        num = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return num if num.is_finite() else None


def _as_number(num: Decimal) -> int | Decimal:
    """Integral values as ``int``; anything else, or a number too long for a DECIMAL, stays an exact ``Decimal``."""
    return int(num) if num == num.to_integral_value() and not too_many_digits(num) else num


def _coerce_number(token: str) -> int | Decimal | None:
    """Return a real number for a numeric string, else None (dates/words stay strings)."""
    num = finite_decimal(token)
    return None if num is None else _as_number(num)


def _fan_out_refusal(measure: MetricMeasure, group_gj: Join | None = None) -> ComposeRefusal | None:
    """Refuse an additive measure that a one-to-many join would double-count.

    SUM/AVG over the main rowset is only safe when the aggregated column sits on
    the single table a fan-out join expands — any other shape (a column on the
    un-fanned side, or two fanning joins multiplying each other) over-counts, the
    chasm/fan trap. COUNT(DISTINCT member) is always safe, so only SUM/AVG is gated.
    Conditions render as [NOT] EXISTS, so they never fan the main rowset. A one-to-many
    group-by join (``per studio_city``) fans the rowset too, so it counts.
    """
    if not aggregate_of(measure.agg).summed or not measure.column:
        return None
    fanning = [j for j in measure.joins if j.relationship is Relationship.ONE_TO_MANY]
    if group_gj is not None and group_gj.relationship is Relationship.ONE_TO_MANY:
        fanning.append(group_gj)
    if not fanning:
        return None
    col_alias = measure.column.split(".", 1)[0]
    if len(fanning) == 1 and col_alias == fanning[0].alias:
        return None  # aggregating the fanned table's own column, one fan only
    return ComposeRefusal(
        RefusalReason.FAN_OUT_RISK,
        f"measure {measure.name!r} ({measure.agg}) would double-count across a one-to-many join",
    )


def _foreign_alias(measure: MetricMeasure, member_alias: str) -> str | None:
    """The first alias the measure reads that is neither the member's nor one of its own joins.

    Segments are existence checks, so a measure column or filter on a segment's alias has
    no joined rows to aggregate.
    """
    own = {member_alias, *(j.alias for j in measure.joins)}
    column = "" if aggregate_of(measure.agg).distinct else measure.column  # a member count reads the member key
    read = [column, *(f.column for f in measure.filters)]
    return next((c.split(".", 1)[0] for c in read if "." in c and c.split(".", 1)[0] not in own), None)


def _resolve_measure(call: ResolvedCall) -> tuple[MetricMeasure, str, list[str], str] | ComposeRefusal:
    """Find the requested measure and render its column, joins, and filter predicate.

    Returns ``(measure, rendered_column, rendered_joins, filter_where)``. The measure's own
    join aliases are suffixed (``o`` → ``o_m``), so they can't clash with any other join;
    its filters render into an ``agg(CASE WHEN ... THEN x END)`` scope.
    """
    for cond in call.every_condition():
        m = cond.metric.measures.get(call.measure or "")
        if m is not None:
            for name in call.measure_params:  # reject any supplied measure param that isn't declared
                if name not in m.parameters:
                    return ComposeRefusal(RefusalReason.UNDECLARED_FIELD, f"{name!r} not a measure param")
            foreign = _foreign_alias(m, call.space.alias)
            if foreign is not None:
                return ComposeRefusal(
                    RefusalReason.FAN_OUT_RISK, f"measure {m.name!r} reads {foreign!r}, a segment's rows"
                )
            amap: dict[str, str] = {}
            for j in m.joins:
                # Always suffix the measure's join aliases, even for a single condition — a
                # measure and a condition can both join `orders o`, which would otherwise
                # emit two `JOIN orders o` with the same alias.
                amap[j.alias] = f"{j.alias}_m"
            measure_col = _remap(m.column, amap) if m.column else ""
            terms: list[str] = []
            for f in m.filters:
                rendered = _render_filter(m, f, call.measure_params, amap)
                if isinstance(rendered, ComposeRefusal):
                    return rendered
                terms.append(rendered)
            return m, measure_col, [_render_join(j, amap) for j in m.joins], " AND ".join(terms)
    return ComposeRefusal(RefusalReason.UNKNOWN_MEASURE, f"no measure {call.measure!r}")


def _projection(
    member: str,
    call: ResolvedCall,
    measure: MetricMeasure | None,
    measure_col: str,
    group_col: str | None,
    measure_where: str = "",
):
    prefix = f"{group_col}, " if group_col else ""
    if measure is not None:
        row = aggregate_of(measure.agg)
        if not row.distinct and not measure.column:
            return ComposeRefusal(
                RefusalReason.BAD_DEFINITION, f"measure {measure.name!r} needs a column for {measure.agg}"
            )
        operand = member if row.distinct else measure_col
        # A measure's filters scope the aggregate to matching rows (returned orders, say).
        # CASE WHEN rather than FILTER (WHERE): aggregates skip the NULLs it yields, so it
        # is equivalent — and portable, where FILTER is not (Redshift, MySQL, BigQuery and
        # T-SQL reject it, and sqlglot rewrites it to invalid SQL for Snowflake).
        if measure_where:
            operand = f"CASE WHEN {measure_where} THEN {operand} END"
        agg_sql = f"COUNT(DISTINCT {operand})" if row.distinct else f"{row.trino.upper()}({operand})"
        return f"{prefix}{agg_sql} AS {measure.name}"
    if call.read is Read.COUNT:
        return f"{prefix}COUNT(DISTINCT {member}) AS n"
    if group_col:
        # A members read cannot also group — the member column would be neither
        # aggregated nor grouped. Ask for a count or a measure to break out by.
        return ComposeRefusal(
            RefusalReason.BAD_DEFINITION, "cannot group a members read; use a count or a measure to break out by"
        )
    return f"DISTINCT {member}"


def validate_value(param: MetricParameter, value: object) -> object | ComposeRefusal:
    """Validate a supplied value against its parameter and return it coerced to type.

    A NUMBER comes back as an ``int``/``Decimal`` (so a wire string "0.8" renders as an
    exact unquoted SQL number); ENUM and ENTITY values pass through, any other type is refused.
    """
    if param.type is ParamType.NUMBER:
        num = finite_decimal(value)
        if num is None:
            return ComposeRefusal(RefusalReason.OUT_OF_BOUNDS, f"{value!r} is not a finite number")
        if too_many_digits(num):
            return ComposeRefusal(RefusalReason.OUT_OF_BOUNDS, f"{value} has more digits than a DECIMAL holds")
        if too_many_fraction_digits(num):
            return ComposeRefusal(
                RefusalReason.UNSUPPORTED_KIND, f"a DECIMAL holds at most {MAX_DECIMAL_PRECISION} digits"
            )
        # A bound that isn't a finite number (kept as written by an OSI import, with a warning) sets no bound.
        low, high = finite_decimal(param.minimum), finite_decimal(param.maximum)
        if low is not None and num < low:
            return ComposeRefusal(RefusalReason.OUT_OF_BOUNDS, f"{value} below {param.minimum}")
        if high is not None and num > high:
            return ComposeRefusal(RefusalReason.OUT_OF_BOUNDS, f"{value} above {param.maximum}")
        return _as_number(num)
    if param.type is ParamType.ENUM and param.allowed_values and str(value) not in param.allowed_values:
        return ComposeRefusal(RefusalReason.NOT_IN_ENUM, f"{value!r} not allowed")
    if param.type not in (ParamType.ENUM, ParamType.ENTITY):
        # A type with no validation or rendering here (TIME_WINDOW) must not reach the SQL as
        # an unchecked literal: refuse, so the question declines instead.
        return ComposeRefusal(RefusalReason.BAD_DEFINITION, f"{param.type.value} parameters are not supported")
    return value


def render_literal(value: object) -> str:
    """Render a value as a SQL literal via sqlglot, so a value cannot inject SQL."""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, Decimal):
        # Fixed-point, never exponent form: Trino types `1E-7` as DOUBLE, `0.0000001` as DECIMAL.
        # Built directly because Literal.number re-renders a negative value via str(abs(...));
        # copy_abs, unlike abs, does not round to the 28-digit default context.
        literal = sqlglot.exp.Literal(this=format(value.copy_abs(), "f"), is_string=False)
        return (sqlglot.exp.Neg(this=literal) if value < 0 else literal).sql()
    if isinstance(value, (int, float)):
        return sqlglot.exp.Literal.number(value).sql()
    return sqlglot.exp.Literal.string(str(value)).sql()


_BIGINT = range(-(2**63), 2**63)
MAX_DECIMAL_PRECISION = 38  # Trino and Athena DECIMAL


def exact_literal(value: object) -> str | ComposeRefusal:
    """A number typed exactly: a fractional Decimal, or an int beyond BIGINT, as CAST('<digits>' AS DECIMAL(p, s)).

    Athena engine v3 reads an untyped decimal literal as DOUBLE, which rounds 0.8000000000000000001
    to 0.8 (ATH-1); precision and scale are the value's own, so the cast never rounds.
    """
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        return render_literal(value)
    if too_many_digits(value):  # refused before anything expands it
        return ComposeRefusal(RefusalReason.UNSUPPORTED_KIND, f"a DECIMAL holds at most {MAX_DECIMAL_PRECISION} digits")
    number = Decimal(value)
    exponent = number.as_tuple().exponent
    if not number.is_finite() or (isinstance(exponent, int) and exponent >= 0 and int(number) in _BIGINT):
        return render_literal(value)
    digits = format(number.copy_abs(), "f")
    whole, _, fraction = digits.partition(".")
    precision = max(len(whole.lstrip("0")) + len(fraction), 1)
    if precision > MAX_DECIMAL_PRECISION:  # no DECIMAL holds it, so it is refused, never rounded (F5-3)
        return ComposeRefusal(
            RefusalReason.UNSUPPORTED_KIND, f"a DECIMAL holds at most {MAX_DECIMAL_PRECISION} digits, not {precision}"
        )
    text = sqlglot.exp.Literal.string(("-" if number < 0 else "") + digits).sql()
    return f"CAST({text} AS DECIMAL({precision}, {len(fraction)}))"


def _table_sql(name: str) -> str:
    """A ``table``, ``schema.table`` or ``catalog.schema.table`` name as sqlglot renders it."""
    *qualifiers, table = name.split(".")
    catalog, db = [None, None, *qualifiers][-2:]
    return sqlglot.exp.table_(table, db=db, catalog=catalog).sql()


def too_many_digits(number: int | Decimal) -> bool:
    """More whole digits than any DECIMAL holds, read without expanding the number (1E+1000000 is as cheap as 1)."""
    if isinstance(number, bool):
        return False
    if isinstance(number, int):
        return abs(number) >= 10**MAX_DECIMAL_PRECISION  # an int comparison, never a conversion to digits
    return number.is_finite() and number.adjusted() >= MAX_DECIMAL_PRECISION


def too_many_fraction_digits(number: object) -> bool:
    """More digits after the point than any DECIMAL holds, read without writing the number out (1E-1000000)."""
    if not isinstance(number, Decimal) or not number.is_finite():
        return False
    exponent = number.as_tuple().exponent
    return isinstance(exponent, int) and -exponent > MAX_DECIMAL_PRECISION
