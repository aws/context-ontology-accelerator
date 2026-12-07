# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve a qualified column name against the relation that declares its qualifier.

PostgreSQL (and Redshift, which derives from it) reads ``a.b`` as a column when
the relation ``a`` has a column ``b`` and otherwise as the call ``b(a)``, with
the row or value of ``a`` as the argument. Written that way a call has no
argument list, so sqlglot builds a plain column node for it and no
function-call check sees the name. ``SELECT u.f FROM t, UNNEST(ARRAY['...']) AS u``
runs ``f`` on the array element, and ``SELECT c.to_json FROM customers c``
serializes every column of the row.

This module decides, before any function or grant decision, what each
qualified name ``a.b`` denotes:

* ``a`` is a relation that is not a stored table (a row generator such as
  ``UNNEST`` or ``generate_series``, a CTE, a derived table, a ``LATERAL``
  subquery or ``VALUES``). Its columns are known from the statement itself, so
  ``b`` is accepted only when the relation declares it, or, for a row generator
  with no column list, when ``b`` is the alias's own name. Everything else is
  refused (:func:`~coa_common.sql_safety.qualified_name_refusal`, which resolves
  this module's references once for both of the policy's rules).
* ``a`` is a stored table, its alias or its schema-qualified name. Its columns
  are not in the statement, so the caller checks ``b`` against the table's real
  columns (:func:`stored_column_references`).
* ``a`` names nothing in scope: refused, because the engine resolves it some
  way this check cannot see.

A CTE or derived table that projects ``*`` has no column list here; a name on
it is accepted. PostgreSQL reads such a name as a call on a record, which a
function taking text cannot accept, and a row-taking function there returns
only the columns the inner SELECT projects; the authorization check charges
that ``*`` already.

Duck-typed over sqlglot nodes (by type name) so ``coa_common`` does not depend
on sqlglot, like :mod:`coa_common.sql_safety`.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

# Dialects whose engines read ``a.b`` as a call when ``a`` has no column ``b``
# (PostgreSQL and Redshift), plus the Trino family and the unspecified dialect,
# whose statements are re-rendered for those engines. MySQL and SQL Server have
# no such reading: a stored function call there needs an argument list, and
# ``col.Prop`` on a SQL Server CLR type reads a property of that type.
_RULE_DIALECTS = frozenset({"", "postgres", "postgresql", "redshift", "trino", "athena", "presto"})

# Dialects that dereference a ROW column without a relation qualifier
# (``address.city`` over an unaliased table). PostgreSQL and Redshift need the
# parenthesized form ``(address).city`` for that, so there an unresolved
# qualifier is refused.
_FIELD_ACCESS_DIALECTS = frozenset({"trino", "athena", "presto"})

_QUERY_NODE_NAMES = frozenset({"Select", "Union", "Intersect", "Except"})
# sqlglot node types for a relation whose rows come from a value rather than storage.
# ``Explode`` and its variants are what a quoted ``"unnest"(...)`` parses as, and a
# sqlglot upgrade can add more: an unrecognised FROM-item type is refused rather
# than treated as open (see :func:`_describe`), so a new type fails closed.
ROW_GENERATOR_NODE_NAMES = frozenset(
    {
        "Unnest",
        "GenerateSeries",
        "ExplodingGenerateSeries",
        "Explode",
        "ExplodeOuter",
        "ExplodingUnnest",
        "PosexplodeOuter",
        "Posexplode",
        "Inline",
    }
)
ROW_GENERATOR_FUNCTION_NAMES = frozenset({"generate_series", "unnest", "explode", "posexplode"})

UNDECLARED_NAME_MESSAGE = (
    "Qualified name '{ref}' is not a column of its source. Select a column the source declares; "
    "when the source has no column list, declare one (for example AS {alias}(a, b))."
)
UNRESOLVED_NAME_MESSAGE = "Qualified name '{ref}' does not name a relation in scope."


def applies_to_dialect(dialect: Any) -> bool:
    """Whether the qualified-name rule runs for ``dialect`` (see ``_RULE_DIALECTS``)."""
    value = getattr(dialect, "value", dialect)
    return str(value or "").strip().lower() in _RULE_DIALECTS


def _type(node: Any) -> str:
    return type(node).__name__


def _ident_text(node: Any) -> str:
    if isinstance(node, str):
        # A derived output name this module computed itself (:func:`_default_output_name`),
        # already folded the way the engine folds it.
        return node
    return str(getattr(node, "this", "") or "") if _type(node) == "Identifier" else str(getattr(node, "name", ""))


def _quoted(node: Any) -> bool:
    return _type(node) == "Identifier" and bool(getattr(node, "args", {}).get("quoted"))


def folded_name(node: Any) -> str:
    """An identifier as PostgreSQL folds it: a quoted name exact, an unquoted one lower-cased.

    The one place the folding rule lives, so the firewall's stored-name check and
    the executors' live-column check compare names the same way.
    """
    text = _ident_text(node)
    return text if _quoted(node) else text.lower()


def _strict(node: Any) -> str:
    return folded_name(node)


def _loose(node: Any) -> str:
    """The name as Trino compares it: case-insensitively."""
    return _ident_text(node).lower()


def _alias_identifier(source: Any) -> Any:
    alias: Any = getattr(source, "args", {}).get("alias")
    if _type(alias) == "TableAlias":
        ident = alias.args.get("this")
        if _type(ident) == "Identifier":
            return ident
    return None


def _alias_columns(source: Any) -> list[Any]:
    """The column names declared on a source's alias (``AS t(a, b)``); empty when none are."""
    alias: Any = getattr(source, "args", {}).get("alias")
    if _type(alias) != "TableAlias":
        return []
    return list(alias.args.get("columns") or [])


def _alias_names(alias: Any) -> tuple[Any, ...]:
    """The names a source answers to: its alias identifier, or none."""
    return (alias,) if alias is not None else ()


def _is_row_generator(node: Any) -> bool:
    name = _type(node)
    if name in ROW_GENERATOR_NODE_NAMES:
        return True
    return name == "Anonymous" and str(getattr(node, "name", "")).lower() in ROW_GENERATOR_FUNCTION_NAMES


def _unwrap(node: Any) -> Any:
    while _type(node) in {"Subquery", "Paren"}:
        node = node.args.get("this")
    return node


def _leftmost_select(query: Any) -> Any:
    node = _unwrap(query)
    while _type(node) in {"Union", "Intersect", "Except"}:
        node = _unwrap(node.args.get("this"))
    return node if _type(node) == "Select" else None


@dataclass(frozen=True)
class _Columns:
    """What a non-stored relation declares: its column names, or ``open`` when unknown (``SELECT *``)."""

    names: tuple[Any, ...] = ()
    open: bool = False


def _is_identifier_chain(node: Any) -> bool:
    if _type(node) == "Identifier":
        return True
    args = getattr(node, "args", {})
    return (
        _type(node) == "Dot" and _is_identifier_chain(args.get("this")) and _is_identifier_chain(args.get("expression"))
    )


_CAST_NODE_NAMES = frozenset({"Cast", "TryCast", "Paren"})


def _default_output_name(projection: Any) -> str | None:
    """The output column name an engine gives an unaliased projection, lower-cased, or None.

    PostgreSQL (and Redshift) name an unaliased function call after the function
    (``COUNT(*)`` is ``count``, ``MAX(total)`` is ``max``) and an unaliased cast
    after the column it casts, so ``SELECT x.count FROM (SELECT COUNT(*) ...) x``
    is a real column read, not a call on the row. Without this, a shape that both
    engines accept would be refused. An expression PostgreSQL cannot name
    (``a + b``, which it calls ``?column?``) yields None and stays undeclared.
    """
    node = projection
    while _type(node) in _CAST_NODE_NAMES:
        node = getattr(node, "args", {}).get("this")
    kind = _type(node)
    if kind == "Column":
        inner = getattr(node, "args", {}).get("this")
        # A quoted column keeps its case through the engine's output name.
        return folded_name(inner) if _type(inner) == "Identifier" else None
    if kind == "Anonymous":
        return str(getattr(node, "name", "")).lower() or None
    # sqlglot's own SQL name for a typed function node, which is the name the
    # engine derives the output column from.
    sql_names = getattr(type(node), "sql_names", None)
    if not callable(sql_names):
        return None
    try:
        names = sql_names()
    except Exception:  # pragma: no cover - a node type without the classmethod contract
        return None
    return str(names[0]).lower() if names else None


def _query_columns(query: Any, declared: list[Any]) -> _Columns:
    """Output names of a CTE body or derived query: its alias column list, else its first SELECT's projections."""
    if declared:
        return _Columns(names=tuple(declared))
    if _type(_unwrap(query)) == "Values":
        return _Columns()
    select = _leftmost_select(query)
    if select is None:
        return _Columns()
    names: list[Any] = []
    for projection in select.args.get("expressions") or []:
        kind = _type(projection)
        if kind == "Alias":
            alias = projection.args.get("alias")
            if alias is not None:
                names.append(alias)
            continue
        if kind == "Star" or (kind == "Column" and _type(projection.args.get("this")) == "Star"):
            return _Columns(names=tuple(names), open=True)
        if kind == "Column" and _type(projection.args.get("this")) == "Identifier":
            names.append(projection.args["this"])
            continue
        derived = _default_output_name(projection)
        if derived is not None:
            names.append(derived)
    return _Columns(names=tuple(names))


@dataclass(frozen=True)
class _Source:
    """A FROM/JOIN item as the rule sees it."""

    node: Any
    names: tuple[Any, ...]
    stored: tuple[Any, ...] = ()
    columns: _Columns | None = None


def _cte_binding(table: Any) -> tuple[Any, bool] | None:
    """The CTE a bare table reference binds to, and whether it binds on every engine.

    Mirrors ``table_qualifier.resolves_to_cte``: a CTE body sees only the CTEs
    declared before it (and itself under ``WITH RECURSIVE``). The first CTE
    whose name matches case-insensitively is returned; ``exact`` is False when
    only the case-insensitive comparison matches, so on PostgreSQL the reference
    may name the stored table instead.
    """
    args = getattr(table, "args", {})
    ref = args.get("this")
    if args.get("db") or args.get("catalog") or _type(ref) != "Identifier":
        return None
    child = table
    node = table.parent
    while node is not None:
        if _type(node) == "With" and _type(child) == "CTE":
            ctes = list(node.args.get("expressions") or [])
            position = next((i for i, cte in enumerate(ctes) if cte is child), None)
            recursive = bool(node.args.get("recursive"))
            visible = [] if position is None else ctes[: position + (1 if recursive else 0)]
        else:
            with_ = node.args.get("with_") or node.args.get("with")
            visible = list(with_.args.get("expressions") or []) if _type(with_) == "With" and child is not with_ else []
        for cte in visible:
            name = _alias_identifier(cte)
            if name is not None and _loose(name) == _loose(ref):
                return cte, _strict(name) == _strict(ref)
        child, node = node, node.parent
    return None


def _describe(source: Any) -> list[_Source]:
    """Describe one FROM/JOIN item, flattening a parenthesized join that carries no alias."""
    kind = _type(source)
    alias = _alias_identifier(source)
    args = getattr(source, "args", {})
    if kind == "Table":
        this = args.get("this")
        described: list[_Source] = []
        if _type(this) == "Identifier":
            names = (alias, this) if alias is not None else (this,)
            binding = _cte_binding(source)
            if binding is not None:
                cte, exact = binding
                cte_columns = _query_columns(cte.args.get("this"), _alias_columns(cte))
                described.append(
                    _Source(node=source, names=names, stored=() if exact else (source,), columns=cte_columns)
                )
            else:
                described.append(_Source(node=source, names=names, stored=(source,)))
        elif _is_row_generator(this):
            described.append(_Source(node=source, names=_alias_names(alias), columns=_generator(source)))
        elif _is_identifier_chain(this):
            # ``a.b.c.d``: a stored table named by more parts than sqlglot's Table holds.
            described.append(_Source(node=source, names=_alias_names(alias), stored=(source,)))
        else:
            # A table function, or a FROM-item type this module does not recognise
            # (a sqlglot upgrade can add one). It declares no columns here, so every
            # qualified name on it is refused: the table-source check names the
            # construct on the executor routes, but ``validate`` and the metric write
            # check run without it, so this must not fall through as open.
            described.append(_Source(node=source, names=_alias_names(alias), columns=_Columns()))
        for join in args.get("joins") or []:
            described.extend(_describe(join.args.get("this")))
        return described
    if kind == "Unnest":
        return [_Source(node=source, names=_alias_names(alias), columns=_generator(source))]
    if kind == "Lateral":
        inner = args.get("this")
        lateral_columns = (
            _query_columns(inner, _alias_columns(source)) if _type(inner) == "Subquery" else _generator(source)
        )
        return [_Source(node=source, names=_alias_names(alias), columns=lateral_columns)]
    if kind == "Values":
        declared = _alias_columns(source)
        return [_Source(node=source, names=_alias_names(alias), columns=_Columns(tuple(declared)))]
    if kind in {"Subquery", "Paren"}:
        body = _unwrap(source)
        if _type(body) in _QUERY_NODE_NAMES or _type(body) == "Values":
            return [
                _Source(
                    node=source,
                    names=_alias_names(alias),
                    columns=_query_columns(source.args.get("this"), _alias_columns(source)),
                )
            ]
        inner = _describe(body)
        if alias is None:
            return inner
        # ``(customers) AS c`` or ``(a JOIN b ON ...) AS x``: the alias names the
        # relations inside; a name on it is checked against each of them.
        stored = tuple(t for s in inner for t in s.stored)
        others = [s.columns for s in inner if s.columns is not None]
        columns = (
            _Columns(names=tuple(n for c in others for n in c.names), open=any(c.open for c in others))
            if others
            else None
        )
        return [_Source(node=source, names=(alias,), stored=stored, columns=columns)]
    # Any other relation (``TABLE(...)``, a table function under LATERAL, an
    # unrecognised node type) declares no columns: a qualified name on it is
    # refused, rather than left to the table-source check alone.
    return [_Source(node=source, names=_alias_names(alias), columns=_Columns())]


def _generator(source: Any) -> _Columns:
    """A row generator's columns: its alias column list, else only the alias's own name."""
    declared = _alias_columns(source)
    # ``WITH ORDINALITY AS u(x, n)``: sqlglot keeps the ordinality column as ``offset``.
    for node in (source, getattr(source, "args", {}).get("this")):
        offset = getattr(node, "args", {}).get("offset") if node is not None else None
        if _type(offset) == "Identifier":
            declared.append(offset)
    if declared:
        return _Columns(names=tuple(declared))
    alias = _alias_identifier(source)
    return _Columns(names=_alias_names(alias))


def _scope_sources(select: Any) -> list[_Source]:
    args = select.args
    from_ = args.get("from_") or args.get("from")
    items = [from_.args.get("this")] if from_ is not None else []
    items += [join.args.get("this") for join in args.get("joins") or []]
    items += list(args.get("laterals") or [])
    described: list[_Source] = []
    for item in items:
        if item is not None:
            described.extend(_describe(item))
    return described


def _visible_scopes(node: Any) -> Iterator[Any]:
    """The SELECTs whose FROM items ``node`` can see, nearest first.

    A non-LATERAL derived table cannot see the FROM items beside it, so the
    SELECT that holds it is skipped; a CTE body sees no outer FROM item at all.
    """
    item: Any = None
    child: Any = node
    scope = node.parent
    while scope is not None:
        if _type(scope) == "CTE":
            return
        inside_derived_table = (
            _type(child) in {"From", "Join"} and item is child.args.get("this") and _type(item) == "Subquery"
        )
        if _type(scope) == "Select" and not inside_derived_table:
            yield scope
        item, child, scope = child, scope, scope.parent


@dataclass
class QualifiedReference:
    """How one qualified column resolved.

    ``stored`` holds the stored-table nodes the qualifier may denote (the
    caller checks ``name`` against their columns). ``error`` is set when the
    name is refused outright.
    """

    column: Any
    name: Any
    stored: list[Any] = field(default_factory=list)
    error: str | None = None
    whole_row: bool = False


def _matching(sources: list[_Source], qualifier: Any) -> tuple[list[_Source], bool]:
    found = [s for s in sources if any(n is not None and _loose(n) == _loose(qualifier) for n in s.names)]
    # Only the first name (the alias when there is one) hides the relation further out.
    exact = any(s.names and s.names[0] is not None and _strict(s.names[0]) == _strict(qualifier) for s in found)
    return found, exact


def _resolve_alias(column: Any, qualifier: Any) -> list[_Source]:
    candidates: list[_Source] = []
    for scope in _visible_scopes(column):
        found, exact = _matching(_scope_sources(scope), qualifier)
        candidates.extend(found)
        if exact:
            break
    return candidates


def _stored_by_qualified_name(column: Any, db: Any, table: Any, catalog: Any) -> list[Any]:
    """Stored tables in scope written ``[catalog.]db.table`` that match these parts."""
    matches: list[Any] = []
    for scope in _visible_scopes(column):
        for source in _scope_sources(scope):
            for stored in source.stored:
                sargs = stored.args
                if _loose(sargs.get("this")) != _loose(table):
                    continue
                if db is not None and (sargs.get("db") is None or _loose(sargs["db"]) != _loose(db)):
                    continue
                if catalog is not None and (
                    sargs.get("catalog") is None or _loose(sargs["catalog"]) != _loose(catalog)
                ):
                    continue
                matches.append(stored)
        if matches:
            break
    return matches


def _judge(ref: QualifiedReference, sources: list[_Source], qualifier: Any, label: str) -> None:
    for source in sources:
        ref.stored.extend(source.stored)
        columns = source.columns
        if columns is None or columns.open:
            continue
        if not any(_strict(declared) == _strict(ref.name) for declared in columns.names):
            ref.error = UNDECLARED_NAME_MESSAGE.format(ref=label, alias=_ident_text(qualifier))
            return


def _inside_table_function(node: Any) -> bool:
    """Whether ``node`` is an argument of a table function, which the table-source check refuses by name."""
    parent = node.parent
    while parent is not None:
        kind = _type(parent)
        if kind == "TableFromRows":
            return True
        if kind in {"Table", "Lateral"}:
            this = parent.args.get("this")
            if not (_is_identifier_chain(this) or _is_row_generator(this) or _type(this) == "Subquery"):
                return True
        parent = parent.parent
    return False


def _in_scope_stored_tables(column: Any) -> list[Any]:
    """Every stored table a column can see, nearest scope first."""
    tables: list[Any] = []
    for scope in _visible_scopes(column):
        for source in _scope_sources(scope):
            tables.extend(source.stored)
    return tables


def resolve_qualified_columns(parsed: Any, dialect: Any = None) -> list[QualifiedReference]:
    """Resolve every qualified, non-star column of ``parsed`` (see the module docstring)."""
    field_access_dialect = str(getattr(dialect, "value", dialect) or "").strip().lower() in _FIELD_ACCESS_DIALECTS
    resolved: list[QualifiedReference] = []
    for node in parsed.walk():
        if _type(node) != "Column" or _inside_table_function(node):
            continue
        args = node.args
        qualifier = args.get("table")
        this = args.get("this")
        if qualifier is None or _type(this) == "Star" or not _ident_text(qualifier):
            continue
        db = args.get("db")
        catalog = args.get("catalog")
        label = node.sql() if callable(getattr(node, "sql", None)) else _ident_text(this)
        if db is None:
            ref = QualifiedReference(column=node, name=this)
            sources = _resolve_alias(node, qualifier)
            if sources:
                _judge(ref, sources, qualifier, label)
            else:
                # ``public.customers`` as a value: a schema-qualified whole-row reference.
                rows = _stored_by_qualified_name(node, qualifier, this, None) or _stored_by_qualified_name(
                    node, None, this, None
                )
                stored_in_scope = [] if rows else _in_scope_stored_tables(node)
                if rows:
                    ref.stored.extend(rows)
                    ref.whole_row = True
                elif field_access_dialect and stored_in_scope:
                    # Trino reads ``address.city`` over an unaliased table as the field
                    # ``city`` of the ROW column ``address`` — ordinary Athena SQL and
                    # NL-to-SQL output. The reference is to ``address``, so that is what
                    # the caller checks against the table's real columns; a qualifier
                    # that is not a column is denied there. The PG-family render of the
                    # same statement is checked again in its own dialect.
                    ref = QualifiedReference(column=node, name=qualifier)
                    ref.stored.extend(stored_in_scope)
                else:
                    ref.error = UNRESOLVED_NAME_MESSAGE.format(ref=label)
            resolved.append(ref)
            continue
        # ``a.b.c`` (or ``w.a.b.c``): a column of a schema-qualified table, or a field
        # of column ``b`` of the relation ``a``. Both readings must pass.
        ref = QualifiedReference(column=node, name=this)
        ref.stored.extend(_stored_by_qualified_name(node, db, qualifier, catalog))
        alias, field_column = (catalog, db) if catalog is not None else (db, qualifier)
        alias_sources = _resolve_alias(node, alias)
        if alias_sources:
            alias_ref = QualifiedReference(column=node, name=field_column)
            _judge(alias_ref, alias_sources, alias, label)
            if alias_ref.error is not None:
                ref.error = alias_ref.error
            elif alias_ref.stored:
                resolved.append(alias_ref)
        if not ref.stored and not alias_sources and catalog is None:
            # ``db.crm.customers`` as a value: a catalog-qualified whole-row reference.
            rows = _stored_by_qualified_name(node, qualifier, this, db)
            if rows:
                ref.stored.extend(rows)
                ref.whole_row = True
        if not ref.stored and not alias_sources:
            ref.error = UNRESOLVED_NAME_MESSAGE.format(ref=label)
        if ref.stored or ref.error is not None:
            resolved.append(ref)
    return resolved


def stored_column_references(parsed: Any, dialect: Any = None) -> list[QualifiedReference]:
    """Qualified names whose qualifier may denote a stored table, for a check against its real columns."""
    return [ref for ref in resolve_qualified_columns(parsed, dialect) if ref.error is None and ref.stored]
