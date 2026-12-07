# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""No accepted statement may render a string argument back as SQL (the review's render walk).

sqlglot writes the argument of some typed function nodes back as SQL rather than
as the string literal the caller wrote: ``DYNAMIC_IDENTIFIER('ssn')`` renders as
the column ``ssn``, ``SHA2(x, 'zz')`` renders as the function ``SHAZZ(x)``, and a
time function's string unit renders as a bare keyword. A name spelled only inside
such a string is invisible to every check that reads the statement as written, and
reaches the engine as an identifier or a relation.

This walks every function name the pinned sqlglot's Trino parser registers, with
one to four arguments and the marker in each position, and fails when a render for
any engine dialect writes the marker outside a string literal. It is the guard the
input-gate rule needs: the set of such nodes changes with the sqlglot version, so a
bump that adds one fails here instead of shipping.

Keep this test in the CI unit job. If it fails after a sqlglot upgrade, add the
node type to ``coa_common.sql_safety._RENDER_WRITES_SQL_NODES`` (or to the
unit/digest groups when only a particular argument shape is unsafe) rather than
relaxing the assertion.
"""

from __future__ import annotations

import re

import pytest
import sqlglot
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError

pytestmark = pytest.mark.unit

# A plain identifier: DynamicIdentifier parses its argument, and a marker that does
# not parse makes the render raise, which would hide the case.
MARKER = "zqmarker"
# The engines a checked statement is rendered for before it is sent.
RENDER_DIALECTS = ("postgres", "redshift", "mysql", "tsql", "trino")
MAX_ARITY = 4
# A single-quoted string, with '' standing for an embedded quote.
_SINGLE_QUOTED = re.compile(r"'(?:[^']|'')*'")


def _trino_function_names() -> list[str]:
    return sorted(sqlglot.Dialect.get_or_raise("trino").parser().FUNCTIONS)


# The gate runs for each of these as a READ dialect too, not only Trino: a caller's
# statement is read in Trino, but the executors re-read their own rendered text in
# the engine's dialect. Enumerating only Trino left a dialect-specific form invisible
# -- ``date_bin``, a postgres-only node, was found by hand rather than by this walk
# (raised in review of this MR).
READ_DIALECTS = ("trino", "postgres", "redshift", "mysql", "tsql")


def _function_names(dialect: str) -> list[str]:
    return sorted(sqlglot.Dialect.get_or_raise(dialect).parser().FUNCTIONS)


_FIREWALL = SQLFirewall()


def _accepted_by_the_input_gate(sql: str, read: str = "trino") -> bool:
    """Whether the serve gate accepts ``sql`` read as Trino.

    The real gate, not just the shared shape rule: ``validate`` also runs the
    dangerous-node walk and the function allowlist, and the review's walk step is written
    against it ("where SQLFirewall.validate accepts the statement").
    """
    try:
        _FIREWALL.validate(sql, dialect=read)
    except Exception:
        return False
    return True


def _marker_is_written_as_sql(rendered: str) -> bool:
    """Whether MARKER appears in ``rendered`` outside every single-quoted string.

    Checked on the text, not on a re-parse of it. Re-parsing is unreliable here:
    sqlglot represents a quoted string as a unit ``Var`` in some argument positions
    (a Redshift ``DATEDIFF(DAY, 1, 'x')``, a postgres ``GENERATE_SERIES(1, 1, 'x')``),
    so an AST walk reports an escape for a marker that is still quoted. The exit
    criterion is about the text the engine receives, which is what this reads.

    A double-quoted marker IS an escape: ``XMLELEMENT(NAME "x")`` names an
    identifier. Only single-quoted strings are stripped.
    """
    without_strings = _SINGLE_QUOTED.sub("''", rendered)
    return MARKER in without_strings.lower()


def _statements():
    """(name, arity, position, sql) for the marker in each argument position."""
    for name in _trino_function_names():
        for arity in range(1, MAX_ARITY + 1):
            for position in range(arity):
                args = ", ".join(f"'{MARKER}'" if i == position else "1" for i in range(arity))
                yield name, arity, position, f"SELECT {name}({args}) AS v FROM zqtable"


def test_no_accepted_statement_renders_its_string_argument_as_sql() -> None:
    escapes: list[str] = []
    accepted = 0
    for name, arity, position, sql in _statements():
        if not _accepted_by_the_input_gate(sql):
            continue
        accepted += 1
        for dialect in RENDER_DIALECTS:
            try:
                rendered = sqlglot.parse_one(sql, read="trino").sql(dialect=dialect)
            except Exception:
                continue
            if _marker_is_written_as_sql(rendered):
                escapes.append(f"{name} arity={arity} pos={position} [{dialect}] -> {rendered}")

    # A sanity floor: if the gate started refusing nearly everything the walk would
    # pass for the wrong reason and stop guarding anything.
    assert accepted > 1000, f"only {accepted} statements reached a render; the walk is no longer exercising the gate"
    assert not escapes, (
        f"{len(escapes)} render(s) write a string argument back as SQL, so a name inside the string "
        "would reach the engine as an identifier. Add the node type to "
        "coa_common.sql_safety._RENDER_WRITES_SQL_NODES (or the unit/digest group). Escapes:\n"
        + "\n".join(escapes[:40])
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT DYNAMIC_IDENTIFIER('ssn') AS v FROM t",
        "SELECT SHA2(name, 'ssn') AS v FROM t",
        "SELECT S_H_A2_DIGEST(name, 'ssn') AS v FROM t",
        "SELECT DATE_ADD('ssn', 1, created_at) AS v FROM t",
        "SELECT DATE_DIFF('ssn', a, b) AS v FROM t",
        "SELECT DATE_TRUNC('ssn', created_at) AS v FROM t",
        "SELECT GAP_FILL('ssn', 1, 1) AS v FROM t",
        "SELECT XMLELEMENT('ssn') AS v FROM t",
        "SELECT NET_FUNC('ssn') AS v FROM t",
        "SELECT SAFE_FUNC('ssn') AS v FROM t",
    ],
)
def test_the_known_forms_are_refused_by_name(sql: str) -> None:
    # Each is a form the walk reported before the rule existed; pinned by name so a
    # later relaxation of the rule is visible, not just a drop in the walk's count.
    assert not _accepted_by_the_input_gate(sql), f"the input gate still accepts {sql!r}"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT date_add('day', 1, created_at) FROM orders",
        "SELECT date_diff('day', a, b) FROM orders",
        "SELECT date_trunc('month', created) AS m, SUM(amount) FROM orders GROUP BY 1",
        "SELECT date_trunc('quarter', created) FROM orders",
        "SELECT sha2(name, 256) FROM customers",
        "SELECT sha2(name, 512) FROM customers",
        "SELECT sha2(name) FROM customers",
    ],
)
def test_legitimate_unit_and_digest_arguments_still_pass(sql: str) -> None:
    assert _accepted_by_the_input_gate(sql), f"the input gate refused legitimate SQL: {sql!r}"


# Every datepart name and abbreviation SQL Server documents for DATEADD/DATEDIFF.
# Omitting the abbreviations refused 26 working shapes on a SQL Server source: a
# false refusal, found by diffing this gate's verdicts against main over every
# Trino function shape. Parametrised by unit so a regression names the unit.
TSQL_DATEPARTS = (
    "year",
    "yyyy",
    "yy",
    "quarter",
    "qq",
    "q",
    "month",
    "mm",
    "m",
    "dayofyear",
    "dy",
    "y",
    "day",
    "dd",
    "d",
    "week",
    "wk",
    "ww",
    "weekday",
    "dw",
    "w",
    "hour",
    "hh",
    "minute",
    "mi",
    "n",
    "second",
    "ss",
    "s",
    "millisecond",
    "ms",
    "microsecond",
    "mcs",
    "nanosecond",
    "ns",
)


@pytest.mark.parametrize("unit", TSQL_DATEPARTS)
@pytest.mark.parametrize("call", ["DATEADD({unit}, 1, a)", "DATEDIFF({unit}, a, b)"])
def test_every_documented_tsql_datepart_still_passes(unit: str, call: str) -> None:
    sql = f"SELECT {call.format(unit=unit)} FROM t"
    try:
        _FIREWALL.validate(sql, dialect="tsql")
    except UnsafeSQLError as exc:
        pytest.fail(f"the input gate refused a real SQL Server datepart: {sql!r} ({exc})")


# Redshift spells the same units plural or short. These pass because the redshift
# parser normalises them before the rule sees the node, NOT because they are listed
# — so this test is what fails if a sqlglot bump stops normalising, pointing at
# _TIME_UNIT_NAMES rather than at a mysterious customer-visible refusal.
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT DATEADD(months, 1, order_date) FROM orders",
        "SELECT DATEADD(mons, 1, order_date) FROM orders",
        "SELECT DATEDIFF(days, a, b) FROM orders",
        "SELECT DATEDIFF(mins, a, b) FROM t",
        "SELECT DATEDIFF(secs, a, b) FROM t",
        "SELECT DATEADD(hrs, 2, a) FROM t",
        "SELECT DATEADD(yrs, 1, a) FROM t",
    ],
)
def test_redshift_plural_and_short_units_still_pass(sql: str) -> None:
    try:
        _FIREWALL.validate(sql, dialect="redshift")
    except UnsafeSQLError as exc:
        pytest.fail(f"the input gate refused a real Redshift unit: {sql!r} ({exc})")


def test_a_non_unit_string_is_still_refused_in_every_engine_dialect() -> None:
    """The rule's whole point: a denied COLUMN name in a unit position is refused."""
    for dialect in RENDER_DIALECTS:
        for sql in (
            "SELECT DATE_TRUNC('ssn', created_at) FROM customers",
            "SELECT DATE_ADD('ssn', 1, created_at) FROM customers",
        ):
            with pytest.raises(UnsafeSQLError):
                _FIREWALL.validate(sql, dialect=dialect)


def test_date_bin_with_a_bare_string_origin_is_refused_and_the_cast_form_passes() -> None:
    """PostgreSQL ``date_bin``'s origin lands in sqlglot's arg named ``unit``.

    Refusing it is correct rather than over-strict, and the renders are why: sqlglot
    drops the quotes, so the "legitimate looking" bare-string form was already
    producing corrupt SQL before this rule existed, and the attack form becomes a
    column reference —

        date_bin(INTERVAL '1 hour', ts, '2024-01-01') -> DATE_BIN(INTERVAL '1 HOUR', ts, 2024-01-01)
        date_bin(INTERVAL '1 hour', ts, 'ssn')        -> DATE_BIN(INTERVAL '1 HOUR', ts, SSN)

    The form that actually works on PostgreSQL casts the origin, and that still passes.
    """
    bare = "SELECT date_bin(INTERVAL '1 hour', ts, '2024-01-01') FROM t"
    attack = "SELECT date_bin(INTERVAL '1 hour', ts, 'ssn') FROM t"
    cast = "SELECT date_bin(INTERVAL '1 hour', ts, TIMESTAMP '2024-01-01') FROM t"

    # The premise: the bare form does not survive a render, with or without this rule.
    rendered = sqlglot.parse_one(bare, read="postgres").sql(dialect="postgres")
    assert "2024-01-01" in rendered and "'2024-01-01'" not in rendered, rendered

    for sql in (bare, attack):
        with pytest.raises(UnsafeSQLError):
            _FIREWALL.validate(sql, dialect="postgres")
    _FIREWALL.validate(cast, dialect="postgres")


# An EXPRESSION in a unit slot. Found in review of this MR: the rule read only a
# string literal, Var or Identifier, so any other node left ``unit=None`` and the
# statement was ACCEPTED -- while the render emitted that slot as SQL. The reviewer's
# repro and the variants around it:
#
#   date_add(trim('day, 1, created_at) FROM orders --'), 1, created_at)
#     -> DATEADD(day, 1, created_at) FROM orders --...   (the comment truncates it)
#
# The first fix allowed Cast in any unit slot, for date_bin's origin, and that
# reopened the same hole through CAST(...). The exemption is now scoped to date_bin.
UNIT_SLOT_EXPRESSIONS = [
    (
        "trim-comment-truncation",
        "trino",
        "SELECT date_add(trim('day, 1, created_at) FROM orders --'), 1, created_at) FROM orders",
    ),
    ("lower", "trino", "SELECT date_add(lower('day'), 1, ts) FROM t"),
    ("concat", "trino", "SELECT date_add(concat('d','ay'), 1, ts) FROM t"),
    ("cast-on-date-add", "trino", "SELECT date_add(cast('day, x) FROM t --' AS VARCHAR), 1, ts) FROM t"),
    ("cast-on-date-diff", "trino", "SELECT date_diff(cast('x' AS VARCHAR), a, b) FROM t"),
    ("cast-on-date-trunc", "postgres", "SELECT date_trunc(cast('month' AS TEXT), ts) FROM t"),
]


@pytest.mark.parametrize(("case", "dialect", "sql"), UNIT_SLOT_EXPRESSIONS, ids=[c[0] for c in UNIT_SLOT_EXPRESSIONS])
def test_an_expression_in_a_unit_slot_is_refused(case: str, dialect: str, sql: str) -> None:
    with pytest.raises(UnsafeSQLError):
        _FIREWALL.validate(sql, dialect=dialect)


# The unit forms that must keep working, per engine. date_bin's third argument is an
# ORIGIN rather than a unit, and the form that works on PostgreSQL casts it, so that
# one node keeps a narrow exemption.
LEGITIMATE_UNIT_FORMS = [
    ("trino", "SELECT date_add('day', 1, ts) FROM t"),
    ("trino", "SELECT date_diff('second', a, b) FROM t"),
    ("trino", "SELECT date_trunc('month', ts) FROM t"),
    ("trino", "SELECT date_trunc('week', '2024-01-01') FROM t"),
    ("postgres", "SELECT date_trunc('month', ts) FROM t"),
    ("postgres", "SELECT date_bin(INTERVAL '1 hour', ts, TIMESTAMP '2024-01-01') FROM t"),
    ("mysql", "SELECT DATE_ADD(ts, INTERVAL 1 DAY) FROM t"),
    ("mysql", "SELECT DATE_SUB(ts, INTERVAL 7 DAY) FROM t"),
    ("tsql", "SELECT DATEADD(month, 1, ts) FROM t"),
    ("tsql", "SELECT DATEDIFF(ms, a, b) FROM t"),
    ("redshift", "SELECT DATEADD(months, 1, ts) FROM t"),
]


@pytest.mark.parametrize(("dialect", "sql"), LEGITIMATE_UNIT_FORMS)
def test_a_real_unit_is_still_accepted_after_failing_closed(dialect: str, sql: str) -> None:
    try:
        _FIREWALL.validate(sql, dialect=dialect)
    except UnsafeSQLError as exc:
        pytest.fail(f"failing closed on unresolvable units refused real SQL: [{dialect}] {sql!r} ({exc})")


@pytest.mark.parametrize("read", READ_DIALECTS)
def test_no_accepted_statement_renders_its_string_argument_as_sql_per_read_dialect(read: str) -> None:
    """The step-6 walk, once per READ dialect rather than Trino only.

    The executors re-read their own rendered text in the engine's dialect, so the
    gate runs with each of these as the read dialect. Enumerating only Trino left a
    dialect-specific node invisible: ``date_bin`` exists in postgres and its origin
    slot was a real escape that this walk could not see.

    A render that RAISES is reported rather than skipped. The Trino-only walk skipped
    those, which hides a node whose render cannot be inspected — if the gate accepted
    the statement and the render then fails, the executor would have sent nothing, but
    the pair "accepted and unrenderable" is still something to look at deliberately.
    """
    escapes: list[str] = []
    unrenderable: list[str] = []
    for name in _function_names(read):
        for arity in range(1, MAX_ARITY + 1):
            for position in range(arity):
                args = ", ".join(f"'{MARKER}'" if i == position else "1" for i in range(arity))
                sql = f"SELECT {name}({args}) AS v FROM zqtable"
                try:
                    parsed = sqlglot.parse_one(sql, read=read)
                except Exception:  # noqa: BLE001
                    # Not only SqlglotError: a generated call with an arity the node
                    # does not expect makes sqlglot raise IndexError / AttributeError /
                    # ValueError from inside its own builders. That is this generator
                    # producing nonsense, not a product finding, so it is skipped --
                    # the gate never sees a statement that cannot be parsed either.
                    continue
                if not _accepted_by_the_input_gate(sql, read=read):
                    continue
                for write in RENDER_DIALECTS:
                    try:
                        rendered = parsed.sql(dialect=write)
                    except Exception:  # noqa: BLE001 - reported below, not swallowed
                        unrenderable.append(f"{name}/{arity}/{position} {read}->{write}")
                        continue
                    if _marker_is_written_as_sql(rendered):
                        escapes.append(f"{name}/{arity}/{position} {read}->{write}: {rendered}")
    assert escapes == [], (
        f"[read={read}] statements the gate accepts whose render writes the marker as SQL:\n  "
        + "\n  ".join(sorted(escapes)[:25])
    )
    # Kept as a separate, visible list: an accepted statement whose render raises is
    # not an escape, but a node that behaves this way is worth knowing about.
    assert len(unrenderable) < 400, (
        f"[read={read}] unexpectedly many accepted statements fail to render "
        f"({len(unrenderable)}); the first few: {sorted(unrenderable)[:5]}"
    )


# SQL_FUNCTION_POLICY=log is the documented trial step, so anything accepted under it
# is accepted on a stack an operator is trialling. An earlier version of the split made
# the whole unit/digest/step groups log-able, which re-opened the injection under the
# very trial the upgrade note tells operators to run (raised in review of this MR).
# Only ONE judgment is log-able: an identifier-shaped word that is not a known unit, or
# a numeric digest size that is not a supported one. Structural cases refuse in both.
ALWAYS_REFUSED_IN_BOTH_MODES = [
    (
        "trim-injection",
        "trino",
        "SELECT date_add(trim('day, 1, created_at) FROM orders --'), 1, created_at) FROM orders",
    ),
    ("nested-call-in-unit", "trino", "SELECT date_add('ts_stat(''select 1'')', 1, ts) FROM t"),
    ("cast-in-unit", "trino", "SELECT date_add(cast('day, x) FROM t --' AS VARCHAR), 1, ts) FROM t"),
    ("digest-length-expression", "trino", "SELECT sha2(x, 256 + ssn) FROM t"),
    ("digest-length-string", "trino", "SELECT sha2(x, 'ssn') FROM t"),
    ("interval-step-identifier", "postgres", "SELECT generate_series(1, 1, 'ssn') FROM t"),
    ("identifier-builder", "trino", "SELECT DYNAMIC_IDENTIFIER('ssn') FROM t"),
]

LOGGABLE_ONLY = [
    # An identifier-shaped word that is not a known unit: the shape an engine's
    # datepart abbreviation takes, which is why it is the one log-able judgment.
    ("unit-word-not-listed", "trino", "SELECT date_trunc('ssn', ts) FROM t"),
    ("digest-size-not-supported", "trino", "SELECT sha2(x, 999) FROM t"),
]


@pytest.mark.parametrize("policy", ["enforce", "log"])
@pytest.mark.parametrize(
    ("case", "dialect", "sql"), ALWAYS_REFUSED_IN_BOTH_MODES, ids=[c[0] for c in ALWAYS_REFUSED_IN_BOTH_MODES]
)
def test_a_structural_render_escape_is_refused_in_log_mode_too(case, dialect, sql, policy, monkeypatch) -> None:
    monkeypatch.setenv("SQL_FUNCTION_POLICY", policy)
    with pytest.raises(UnsafeSQLError):
        _FIREWALL.validate(sql, dialect=dialect)


@pytest.mark.parametrize(("case", "dialect", "sql"), LOGGABLE_ONLY, ids=[c[0] for c in LOGGABLE_ONLY])
def test_the_content_judgment_is_refused_when_enforcing_and_allowed_in_log_mode(
    case, dialect, sql, monkeypatch
) -> None:
    monkeypatch.setenv("SQL_FUNCTION_POLICY", "enforce")
    with pytest.raises(UnsafeSQLError):
        _FIREWALL.validate(sql, dialect=dialect)
    monkeypatch.setenv("SQL_FUNCTION_POLICY", "log")
    _FIREWALL.validate(sql, dialect=dialect)
