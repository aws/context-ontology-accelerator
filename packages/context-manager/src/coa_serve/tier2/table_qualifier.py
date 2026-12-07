# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Catalog qualification for cross-source SQL.

A query whose tables live in more than one Athena catalog (or more than one
database of the SAME catalog) cannot execute with bare table names: Athena's
``QueryExecutionContext`` pins exactly ONE ``(Catalog, Database)`` pair, and it
only supplies the default for *unqualified* names. A bare ``t_b`` in a context
pinned to ``db_a`` resolves as ``awsdatacatalog.db_a.t_b`` and fails with
``TABLE_NOT_FOUND``, even when ``t_b`` exists in ``db_b`` right next door.

Measured on Athena (us-east-1), two Glue databases, identical join:

    bare names,       context pinned to db_a  -> TABLE_NOT_FOUND
    catalog.db.table, any context (or none)   -> SUCCEEDED

Qualified names are wholly context-independent — Athena does not even validate
the context ``Database`` when every reference carries its own catalog. So the
fix is to rewrite each table reference to ``catalog.schema.table`` and let the
context become irrelevant, rather than to keep guessing at one catalog.

The routing metadata needed for the rewrite already exists per table: the
inducer stamps every R2RML TriplesMap with ``coa:datasourceId`` +
``coa:sourceSchema`` (``inducer/strategies/base.py:_annotate_triples_map``), the
VKG translation layer parses them at startup, and every translate response
returns the per-table subset as ``datasourceRouting``. Only the Athena catalog
NAME has to be fetched, once per distinct datasource, from the sources registry.

Two rewrites live here, and they are deliberately separate because they apply to
different populations:

1. :func:`restore_source_schemas` — replaces a *logical* schema with the real
   one. Applies to EVERY statement, single-source included, and needs no I/O.
   The inducer may mint a synthetic schema token (``public__1a2b3c4d``) to keep
   two datasources' same-named tables distinguishable in the mapping and in the
   H2 validation schema; that token names nothing in the real database, so it
   has to be undone before execution whether or not the query spans sources.
2. :func:`qualify_cross_source_sql` — adds the catalog. Applies only when the
   statement genuinely spans datasources, and needs one registry read per
   referenced datasource.

:func:`prepare_execution_sql` runs both in the right order and is the ONLY entry
point strategies should call, so the two Tier-2 strategies cannot drift in how
they order the passes or react to a failure.

Ordering constraint — all of this MUST run downstream of the SQL firewall. The
``tableAllowlist`` / ``columnDenylist`` checks match a bare entry on a table's
last component and a ``database.table`` entry on the database the reference
names, and Cedar receives the references the statement makes, so rewriting
BEFORE authorization (adding a schema or catalog the writer did not name) would
change what those checks see. Rewriting after authorization changes no
authorization input.
``tests/unit/test_tier2_vkg_translator.py`` and
``tests/unit/test_nl_to_sql_strategy.py`` each assert the firewall's actual
argument, so this constraint is executable rather than advisory.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import sqlglot
import sqlglot.errors
import sqlglot.expressions as exp
import structlog
from coa_common.constants import is_source_leaving, split_sql_ident_path

logger = structlog.get_logger(__name__)

# Athena's built-in Glue catalog. Used when a source record carries no explicit
# federated catalog name — i.e. the Glue-native path, whose tables live in
# AwsDataCatalog. Athena accepts this quoted or unquoted, in any case.
_DEFAULT_GLUE_CATALOG = "awsdatacatalog"

# Catalog / schema names are interpolated into SQL as identifiers, so they are
# validated first. sqlglot's ``quoted=True`` already neutralises an embedded
# quote, so this is not the injection barrier: it makes a malformed name fail as
# a skipped rewrite rather than as a quoted identifier that addresses nothing.
_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")

# Routing-entry key the VKG translator uses to publish a reference that more than
# one table answers to; the value names the candidates. Must match
# ``packages/vkg/translate-server.py:AMBIGUOUS_KEY`` — the routing map crosses
# that process boundary as JSON, so the two spellings are one contract.
AMBIGUOUS_KEY = "ambiguousWith"

# The ``table_sources`` value (bare table -> data_source_id) for a name that more
# than one class or database claims. ``sql_table_routing`` turns it into an
# ``AMBIGUOUS_KEY`` entry, so a query touching that name is refused.
AMBIGUOUS_SOURCE = "__ambiguous__"


class QualificationError(Exception):
    """Raised when cross-source SQL cannot be safely qualified.

    Carries a message naming the offending table(s) — the caller surfaces it as
    a query error rather than executing SQL that would silently read the wrong
    physical table.
    """


class SourceLookup(Protocol):
    """The slice of ``SourcesRegistry`` this module needs.

    The parameter names match ``SourcesRegistry.get_source`` exactly: a Protocol
    method is matched by keyword as well as position, so a rename here would
    silently stop the real registry from satisfying it.
    """

    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        """Return the source record for ``data_source_id``, or a falsy value."""
        ...


@dataclass(frozen=True)
class PreparedSQL:
    """The statement to execute, or the reason it must not be executed.

    ``error`` is an operator-facing message. When it is set the SQL must NOT be
    submitted: the only way to reach it is a reference that cannot be attributed
    to one physical table, and executing such a statement risks silently reading
    a different table than the one that was authorized.
    """

    sql: str
    error: str | None = None


@runtime_checkable
class MetricSourceLookup(Protocol):
    """Strong source reads for governed metric continuation admission."""

    async def admission_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        """Strongly read a source in the requested namespace."""
        ...


@dataclass(frozen=True)
class MetricTableRoute:
    """A logical grant identity bound to its physical source table."""

    logical_catalog: str
    logical_schema: str
    table: str
    source_id: str
    catalog: str
    schema: str


@dataclass(frozen=True)
class MetricTablePlan:
    """Qualified input SQL and the fully pinned alternative for Athena."""

    sql: str
    athena_sql: str
    data_source_id: str
    tables: tuple[MetricTableRoute, ...]


@dataclass(frozen=True)
class _SourceSnapshot:
    records: dict[str, dict[str, Any]]

    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        return self.records[data_source_id]


def ambiguous_reference(
    sql: str,
    table_routing: dict[str, dict[str, str]],
    *,
    dialect: str = "trino",
) -> str | None:
    """Return a diagnostic for the first ambiguously-routed table in ``sql``, else ``None``.

    The VKG translator publishes an ``AMBIGUOUS_KEY`` entry — candidates named,
    no ``datasourceId`` — for a reference that more than one table answers to.
    Such an entry contributes no datasource id, so :func:`distinct_datasources`
    sees fewer sources than the query spans and the cross-source qualifier never
    runs. This is therefore checked independently of cross-source-ness. The dict
    scan comes first so the common (unambiguous) path never pays for a parse.

    Returns a message naming the reference and its candidates, or ``None``.
    """
    flagged = {ref.lower(): entry[AMBIGUOUS_KEY] for ref, entry in table_routing.items() if AMBIGUOUS_KEY in entry}
    if not flagged:
        return None
    try:
        parsed = sqlglot.parse_one(sql, read=dialect)
    except Exception as exc:  # noqa: BLE001 - unparseable SQL cannot be cleared
        return f"could not parse the SQL to check ambiguous table references ({type(exc).__name__})"
    known = {ref.lower() for ref in table_routing}
    try:
        tables = qualifier_tables(parsed)
    except QualificationError as exc:
        return str(exc)
    for table in tables:
        # Qualified form first, exactly as :func:`_match_routing` resolves: only a
        # BARE reference is ambiguous, and a marker is published under the bare
        # key beside the real entries for each qualified candidate. Testing both
        # forms unconditionally would condemn ``public.claims`` — which names one
        # physical table — for the ambiguity of bare ``claims``.
        qualified = f"{table.db}.{table.name}".lower().lstrip(".")
        ref = qualified if qualified in known else table.name.lower()
        if ref in flagged:
            return f"table reference {ref!r} is ambiguous: it could be any of {flagged[ref]}"
    return None


def distinct_datasources(table_routing: dict[str, dict[str, str]]) -> set[str]:
    """Return the distinct, non-empty ``datasourceId`` values in ``table_routing``.

    More than one means the query spans sources, which is the signal to
    qualify.
    """
    return {v.get("datasourceId", "") for v in table_routing.values()} - {""}


def distinct_source_targets(table_routing: dict[str, dict[str, str]]) -> set[tuple[str, str]]:
    """Return the distinct ``(datasourceId, sourceSchema)`` pairs in ``table_routing``.

    A single Athena ``QueryExecutionContext`` names ONE ``(catalog, database)``
    pair and supplies it to unqualified names only, so a query needs qualifying
    whenever it spans more than one such pair. That is one pair per distinct
    ``(datasourceId, sourceSchema)`` here: the catalog is a function of the
    datasource (:func:`catalog_for_source`) and the database is the schema.

    A superset of :func:`distinct_datasources` as the qualification trigger — it
    additionally catches a SINGLE source whose tables span two schemas, the
    adjacent limitation: ``athena.py`` pins ``discoveredSchemas[0]`` as
    the context Database, so a table in the second schema is ``TABLE_NOT_FOUND``.
    Entries with no ``datasourceId`` (an ambiguity marker) are excluded, exactly
    as :func:`distinct_datasources` excludes them.

    Entries with no ``sourceSchema`` (the NL->SQL path, whose retrieval hits carry
    no schema) collapse to one pair per datasource, so that path keeps its
    datasource-count trigger and never qualifies a genuinely single-source query.
    """
    targets: set[tuple[str, str]] = set()
    for v in table_routing.values():
        ds_id = v.get("datasourceId", "")
        if not ds_id:
            continue
        targets.add((ds_id, v.get("sourceSchema", "")))
    return targets


def bare_names_shared_across_datasources(table_routing: dict[str, dict[str, str]]) -> set[str]:
    """Bare table names that more than one DATASOURCE in the routing map answers to.

    A name shared across datasources cannot be resolved by the query context's
    single ``(catalog, database)`` default — even a statement that references only
    ONE of the same-named tables must name that table's CATALOG explicitly, or a
    caller pinned to the other source's context would silently read the wrong
    physical table. So this is the set of bare names for which a reference has to
    carry its catalog even when the statement is otherwise single-source.

    Measured on the DATASOURCE id, not the ``(datasource, schema)`` pair: two
    schemas of ONE source colliding on a bare name are separated by the schema (a
    two-part ``schema.table`` is enough), so they are NOT included here. Only a
    name owned by two different datasources needs the catalog. Entries with no
    ``datasourceId`` (an ambiguity marker) contribute no owner.

    The bare name is taken from the routing KEY's last path segment, so a
    schema-qualified key (``"schema"."table"``) and a bare key (``table``) both
    fold onto the same bare name.
    """
    owners: dict[str, set[str]] = {}
    for ref, entry in table_routing.items():
        ds_id = entry.get("datasourceId", "")
        if not ds_id:
            continue
        bare = split_sql_ident_path(ref.lower())[-1]
        owners.setdefault(bare, set()).add(ds_id)
    return {bare for bare, ds_ids in owners.items() if len(ds_ids) > 1}


def catalog_for_source(source: dict[str, Any]) -> str:
    """Return the Athena catalog a source's tables live in.

    Federated JDBC sources get their own nested catalog at onboarding
    (``athenaDataCatalogName``); Glue-native sources live in the account's Glue
    catalog. Mirrors the catalog half of ``athena.py``'s
    ``_resolve_catalog_and_database`` so the two cannot disagree about where a
    source's tables are.
    """
    return source.get("athenaDataCatalogName") or source.get("athenaCatalog") or _DEFAULT_GLUE_CATALOG


def schema_for_source(source: dict[str, Any]) -> str:
    """Return the best per-SOURCE schema/database, for callers with no per-table one.

    The per-table ``coa:sourceSchema`` is always preferable (it is exact, and it
    lets a single source span several schemas). This is the fallback for the
    NL->SQL path, whose retrieval hits carry ``data_source_id`` but no schema.

    Branches exactly as ``athena.py``'s ``_resolve_catalog_and_database`` does —
    federated sources take the first discovered schema (defaulting to
    ``public``), Glue-native sources take the database name.

    A source exposing more than one schema is a genuine limitation of this
    fallback: there is nothing in a bare retrieval hit to say which schema the
    table came from, so the first is used and the choice is logged. Callers with
    per-table ``sourceSchema`` (the VKG path) never reach it.

    A federated source with NO ``discoveredSchemas`` returns ``""`` (not an
    invented ``public``), because ``sql_namespace_scope`` authorizes only
    discovered schemas; the caller then refuses the statement through its
    ``qualification_incomplete_no_schema`` path.
    """
    if source.get("athenaDataCatalogName"):
        discovered = [str(s) for s in source.get("discoveredSchemas") or []]
        if len(discovered) > 1:
            logger.warning(
                "qualification_schema_ambiguous_for_source",
                source_id=str(source.get("sourceId") or source.get("id") or ""),
                schema_count=len(discovered),
                chosen=discovered[0],
            )
        return discovered[0] if discovered else ""
    return str(source.get("athenaDatabase") or source.get("glueDatabaseName") or "")


def resolves_to_cte(table: exp.Table, *, on_any_engine: bool = False) -> bool:
    """Whether ``table`` names a CTE in scope rather than a stored table.

    The CTE-resolution rule for every Tier-2 *table* reference. Column qualifiers
    in the firewall's denylist check are bound by the firewall itself, in the
    column's own scope. It follows SQL name binding instead of matching a name
    against every ``WITH`` alias in the statement:

    - A schema- or catalog-qualified reference (``crm.customers``) always names a
      stored table; a CTE is only ever referenced by its bare name.
    - A bare reference binds to a CTE only when an enclosing ``WITH`` declares
      that name. A ``WITH`` inside a subquery does not cover the outer query.
    - Inside a CTE's own body only the CTEs declared before it are bound; in
      ``WITH customers AS (SELECT * FROM customers)`` the inner reference reads
      the stored table. Under ``WITH RECURSIVE`` it also sees itself; a later
      sibling is checked as a stored table because Trino forbids forward
      references and MySQL resolves them to the stored table.

    Anything this does not recognise as a CTE is treated as a stored table, so an
    unexpected shape over-checks rather than escaping. Names are compared the
    strictest way any engine does (:func:`_names_bind_everywhere`).

    ``on_any_engine=True`` asks the opposite question: whether ``table`` binds to
    a CTE on at least one engine, comparing names case-insensitively the way
    Trino/Athena do and, under ``WITH RECURSIVE``, seeing later siblings the way
    Postgres does. The table qualifier uses it to refuse a reference the readings
    disagree on (see :func:`qualifier_tables`), and the firewall's no-table
    refusal uses it so a CTE reference never counts as reading stored data.
    """
    binds = _names_bind_somewhere if on_any_engine else _names_bind_everywhere
    if table.db or table.catalog or not table.name or not isinstance(table.this, exp.Identifier):
        return False
    ref = table.this
    child: exp.Expression = table
    node = table.parent
    while node is not None:
        if isinstance(node, exp.With) and isinstance(child, exp.CTE):
            # ``child`` is one CTE of this WITH: its body sees only earlier siblings.
            ctes = list(node.expressions)
            position = next((i for i, cte in enumerate(ctes) if cte is child), None)
            recursive = bool(node.args.get("recursive"))
            if position is None:
                visible = []
            elif recursive and on_any_engine:
                visible = ctes  # Postgres binds any sibling under WITH RECURSIVE
            else:
                visible = ctes[: position + (1 if recursive else 0)]
            if any(binds(cte, ref) for cte in visible):
                return True
        else:
            # ``child`` is in the body a WITH on ``node`` covers: every CTE is visible.
            # sqlglot renamed this arg from ``with`` to ``with_``; read both so an
            # older sqlglot does not silently turn every CTE into a stored table.
            with_ = node.args.get("with_") or node.args.get("with")
            if isinstance(with_, exp.With) and child is not with_ and any(binds(cte, ref) for cte in with_.expressions):
                return True
        child, node = node, node.parent
    return False


def _names_bind_everywhere(cte: exp.CTE, ref: exp.Identifier) -> bool:
    """Whether bare reference ``ref`` names ``cte`` on every engine the SQL can run on.

    Engines fold identifiers differently: Trino/Athena ignore case entirely;
    Postgres (and Redshift with case-sensitive identifiers) fold unquoted names
    to lower case and keep quoted ones exact, so ``WITH "Customers"`` does not
    cover ``FROM customers``; MySQL and SQL Server can compare table names
    case-sensitively. A reference binds to the CTE only when it does so on all
    of them: same spelling, and, if exactly one side is quoted, a spelling that
    is already lower case. Anything else is checked as the stored table.
    """
    alias = cte.args.get("alias")
    name = alias.this if isinstance(alias, exp.TableAlias) else None
    return isinstance(name, exp.Identifier) and identifiers_bind_everywhere(name, ref)


def identifiers_bind_everywhere(name: exp.Identifier, ref: exp.Identifier) -> bool:
    """Whether reference ``ref`` names the relation declared as ``name`` on every engine.

    The rule of :func:`_names_bind_everywhere`, for any declared relation name.
    """
    if name.this != ref.this:
        return False
    return bool(name.quoted) == bool(ref.quoted) or ref.this == ref.this.lower()


def real_tables(parsed: exp.Expr) -> list[exp.Table]:
    """Return the table nodes in ``parsed`` that name real tables, not CTEs."""
    return [t for t in parsed.find_all(exp.Table) if t.name and not resolves_to_cte(t)]


def _names_bind_somewhere(cte: exp.CTE, ref: exp.Identifier) -> bool:
    """Whether bare reference ``ref`` names ``cte`` on Trino/Athena, which ignore case."""
    alias = cte.args.get("alias")
    name = alias.this if isinstance(alias, exp.TableAlias) else None
    return isinstance(name, exp.Identifier) and name.this.lower() == ref.this.lower()


def qualifier_tables(parsed: exp.Expr) -> list[exp.Table]:
    """:func:`real_tables` for the table qualifier, refusing a reference it would misread.

    The firewall's CTE rule is strict on purpose: a bare reference whose spelling
    or quoting differs from the CTE's (``WITH Orders ... FROM ORDERS``) is checked
    as the stored table, because some engine reads it that way. Athena does not:
    it ignores case and binds that reference to the CTE. Qualifying it as a
    stored table would turn ``FROM ORDERS`` into ``"catalog"."schema".ORDERS``,
    dropping the CTE and its filter, and a CTE whose name has no routing entry
    would be refused as unrouted. Neither reading is safe to pick, so such a
    statement is refused rather than rewritten.

    Raises:
        QualificationError: if a bare reference binds to a CTE on some engine
            but not on every engine (case or quoting, or a forward reference
            under ``WITH RECURSIVE``).
    """
    tables = real_tables(parsed)
    for table in tables:
        if resolves_to_cte(table, on_any_engine=True):
            raise QualificationError(
                f"table reference {table.name!r} differs from a common table expression of the same "
                "name only in case or quoting, or names a later WITH RECURSIVE sibling; spell it exactly "
                "as the WITH clause does and declare it before use"
            )
    return tables


def is_fully_catalog_qualified_ast(parsed: exp.Expression) -> bool:
    """AST form of :func:`is_fully_catalog_qualified`, for callers that already parsed.

    Athena's executor parses the statement anyway to inject a LIMIT; re-parsing
    the identical text purely to answer this question costs ~1.7 ms per KB of
    SQL, synchronously, on every Tier-2 query.
    """
    tables = real_tables(parsed)
    return bool(tables) and all(t.catalog for t in tables)


def is_fully_catalog_qualified(sql: str, dialect: str = "trino") -> bool:
    """True when every real table reference in ``sql`` carries a catalog component.

    Such SQL is context-independent (verified against Athena), so the executor
    can skip catalog resolution and the single-schema federation rewrite
    entirely. Returns False on a parse failure or when there are no table
    references at all — i.e. it never claims qualification it cannot prove.
    """
    try:
        parsed = sqlglot.parse_one(sql, dialect=dialect)
    except sqlglot.errors.SqlglotError:
        return False
    return is_fully_catalog_qualified_ast(parsed)


def restore_source_schemas(
    sql: str,
    table_routing: dict[str, dict[str, str]],
    *,
    dialect: str = "trino",
) -> str:
    """Replace a logical schema qualifier in ``sql`` with the real source schema.

    Runs for EVERY statement, single-source included, and performs no I/O.

    When two datasources expose the same ``schema.table``, the inducer mints a
    synthetic schema token (``public__1a2b3c4d``) for the ``rr:tableName`` literal
    and the matching H2 validation schema. That token keeps the two logical
    tables distinct, but it names no schema in the real database, so Ontop's SQL
    arrives here addressing something that does not exist. This runs for every
    statement, single-source included; the real schema travels beside the
    synthetic one in the routing entry's ``coa:sourceSchema``.

    Returns ``sql`` unchanged when there is nothing to restore, and is
    idempotent: a reference already carrying its real schema is left alone.
    """
    if not table_routing:
        return sql
    try:
        parsed = sqlglot.parse_one(sql, dialect=dialect)
    except sqlglot.errors.SqlglotError as exc:
        # Type only, never the message: sqlglot embeds a window of the statement
        # (literals included) in its error text.
        logger.warning("schema_restore_parse_failed", error=type(exc).__name__, sql_len=len(sql))
        return sql

    lookup, ambiguous_bare = _routing_index(table_routing)
    restored: list[tuple[exp.Table, str]] = []
    for table in real_tables(parsed):
        if not table.db:
            continue
        # A synthetic token whose BARE name is claimed by more than one target must
        # not be restored here: that would collapse the two references to one
        # ``real.table``. qualify_cross_source_sql matches on the synthetic key and
        # restores the schema and catalog together.
        if table.name.lower() in ambiguous_bare:
            continue
        # Only the QUALIFIED key can carry a logical schema: a bare reference has
        # no schema to correct.
        entry = lookup.get(f"{table.db.lower()}.{table.name.lower()}")
        if entry is None:
            continue
        real = entry.get("sourceSchema", "")
        if not real or real.lower() == table.db.lower():
            continue
        if not _IDENTIFIER_PATTERN.match(real):
            logger.warning("schema_restore_invalid_identifier", table=table.name)
            continue
        restored.append((table, real))

    if not restored:
        return sql
    for table, real in restored:
        table.set("db", exp.to_identifier(real, quoted=True))
    logger.info("logical_schema_restored", tables_restored=len(restored))
    return parsed.sql(dialect=dialect)


async def prepare_execution_sql(
    sql: str,
    table_routing: dict[str, dict[str, str]],
    sources: SourceLookup | None,
    *,
    namespace: str,
    dialect: str = "trino",
) -> PreparedSQL:
    """Make ``sql`` executable: restore real schemas, then qualify if cross-source.

    The single entry point for both Tier-2 strategies' post-authorization rewrite.

    Refuses only the genuinely UNRESOLVABLE case: a BARE reference that more than
    one ``(datasource, schema)`` answers to sets ``error`` and must not be
    executed, because guessing which physical table is meant can return a wrong
    answer as success. :func:`ambiguous_reference` runs first, before either
    rewrite.

    Every OTHER incompleteness in a statement that requires cross-source
    qualification — an unattributed reference, a missing registry/source/schema,
    a malformed identifier, or an unprovable render round-trip — becomes a
    ``PreparedSQL.error``. Returning bare SQL for those cases is unsafe because
    Athena's default context can resolve a same-named table and return a wrong
    successful result. Single-target statements and already fully catalog-qualified
    statements remain unchanged.

    A rewritten statement must reference the same bare tables and columns as the
    authorized input, or it is refused: the rewrites run after the firewall, so a
    reference they added or dropped would never be authorized.
    """
    ambiguous = ambiguous_reference(sql, table_routing, dialect=dialect)
    if ambiguous:
        return PreparedSQL(sql=sql, error=ambiguous)
    restored = restore_source_schemas(sql, table_routing, dialect=dialect)
    try:
        qualified = await qualify_cross_source_sql(
            restored, table_routing, sources, namespace=namespace, dialect=dialect
        )
    except QualificationError as exc:
        return PreparedSQL(sql=restored, error=str(exc))
    if qualified != sql:
        before = _reference_signature(sql, dialect)
        after = _reference_signature(qualified, dialect)
        if before is None or after is None or before != after:
            # Log identifier differences only; when one side failed to parse the
            # set difference is the whole statement, so log counts instead.
            b_tables, b_cols = before or (frozenset(), frozenset())
            a_tables, a_cols = after or (frozenset(), frozenset())
            unparseable = before is None or after is None
            logger.warning(
                "prepared_sql_reference_drift",
                namespace=namespace,
                unparseable=unparseable,
                **(
                    {"tables": len(b_tables | a_tables), "columns": len(b_cols | a_cols)}
                    if unparseable
                    else {
                        "added_tables": sorted(a_tables - b_tables),
                        "dropped_tables": sorted(b_tables - a_tables),
                        "added_columns": sorted(a_cols - b_cols),
                        "dropped_columns": sorted(b_cols - a_cols),
                    }
                ),
            )
            return PreparedSQL(sql=sql, error=_REFERENCE_DRIFT_ERROR)
    return PreparedSQL(sql=qualified)


async def prepare_metric_tables(
    sql: str,
    routing: dict[str, dict[str, str]],
    sources: MetricSourceLookup | None,
    *,
    namespace: str,
    explicit_source: str,
) -> MetricTablePlan:
    """Prove routed metric tables and prepare the existing qualification and Athena routes."""
    ambiguity = ambiguous_reference(sql, routing)
    if ambiguity:
        raise QualificationError(ambiguity)
    parsed = sqlglot.parse_one(sql, read="trino")
    tables = qualifier_tables(parsed)
    if not tables:
        return MetricTablePlan(sql, sql, "" if explicit_source == "default" else explicit_source, ())
    lookup, ambiguous_bare = _routing_index(routing)
    entries = [_match_routing(table, lookup, ambiguous_bare) or {} for table in tables]
    source_ids = {entry.get("datasourceId", "") for entry in entries}
    if "" in source_ids:
        raise QualificationError("Metric SQL has a table without datasource routing metadata")
    if explicit_source not in ("", "default") and source_ids != {explicit_source}:
        raise QualificationError("Explicit source does not equal the sole routed metric source")
    records = await _metric_source_snapshot(sources, namespace, source_ids)
    routes = tuple(
        _metric_table_route(table, entry, records[entry["datasourceId"]], namespace)
        for table, entry in zip(tables, entries, strict=True)
    )
    prepared = await prepare_execution_sql(sql, routing, _SourceSnapshot(records), namespace=namespace)
    if prepared.error:
        raise QualificationError(prepared.error)
    # Athena must carry the source identity in the statement itself so an
    # execution-context lookup cannot change which physical tables it reads.
    for table, route in zip(tables, routes, strict=True):
        table.set("db", exp.to_identifier(route.schema, quoted=True))
        table.set("catalog", exp.to_identifier(route.catalog, quoted=True))
    athena_sql = parsed.sql(dialect="trino")
    original_refs = _reference_signature(sql, "trino")
    if original_refs is None or original_refs != _reference_signature(athena_sql, "trino"):
        raise QualificationError(_REFERENCE_DRIFT_ERROR)
    source_id = next(iter(source_ids)) if len(source_ids) == 1 else ""
    return MetricTablePlan(prepared.sql, athena_sql, source_id, routes)


async def revalidate_metric_tables(
    routes: tuple[MetricTableRoute, ...], sources: MetricSourceLookup | None, *, namespace: str
) -> None:
    """Re-prove the exact source identities after policy evaluation."""
    if not routes:
        return
    records = await _metric_source_snapshot(sources, namespace, {route.source_id for route in routes})
    for route in routes:
        catalog, schema = _metric_source_identity(records[route.source_id], route.source_id, namespace, route.schema)
        if (catalog, schema) != (route.catalog, route.schema):
            raise QualificationError("Metric datasource changed catalog or schema before submission")


def metric_authorization_sql(
    sql: str, dialect: str, routes: tuple[MetricTableRoute, ...], *, require_catalog: bool
) -> str:
    """Project the final AST back to the grant identities proved by its sources."""
    parsed = sqlglot.parse_one(sql, read=dialect)
    tables = qualifier_tables(parsed)
    if len(tables) != len(routes):
        raise QualificationError("Final metric SQL did not preserve every routed table")
    for table, route in zip(tables, routes, strict=True):
        _validate_final_metric_table(table, route, require_catalog)
        table.set("catalog", exp.to_identifier(route.logical_catalog, quoted=True) if route.logical_catalog else None)
        table.set("db", exp.to_identifier(route.logical_schema, quoted=True) if route.logical_schema else None)
    return parsed.sql(dialect=dialect) if routes else sql


def _validate_final_metric_table(table: exp.Table, route: MetricTableRoute, require_catalog: bool) -> None:
    catalog_matches = table.catalog.lower() == route.catalog.lower()
    if (
        table.name.lower() != route.table
        or table.db.lower() != route.schema.lower()
        or ((require_catalog or table.catalog) and not catalog_matches)
    ):
        raise QualificationError("Final metric SQL changed a routed table identity")


async def _metric_source_snapshot(
    sources: MetricSourceLookup | None, namespace: str, source_ids: set[str]
) -> dict[str, dict[str, Any]]:
    if sources is None:
        raise QualificationError("The metric sources registry is unavailable")
    ordered_ids = sorted(source_ids)
    rows = await asyncio.gather(*(sources.admission_source(namespace, source_id) for source_id in ordered_ids))
    return dict(zip(ordered_ids, rows, strict=True))


def _metric_table_route(
    table: exp.Table, entry: dict[str, str], source: dict[str, Any], namespace: str
) -> MetricTableRoute:
    source_id = entry["datasourceId"]
    schema_hint = entry.get("sourceSchema") or table.db
    catalog, schema = _metric_source_identity(source, source_id, namespace, schema_hint)
    if table.catalog and table.catalog.lower() != catalog.lower():
        raise QualificationError("Metric SQL names a different catalog than its routed source")
    return MetricTableRoute(table.catalog, table.db, table.name.lower(), source_id, catalog, schema)


def _metric_source_identity(
    source: dict[str, Any], source_id: str, namespace: str, schema_hint: str
) -> tuple[str, str]:
    record_id = str(source.get("sourceId") or str(source.get("SK") or "").removeprefix("SRC#"))
    recorded_namespace = str(source.get("namespace") or source.get("namespaceName") or namespace)
    if record_id != source_id or recorded_namespace != namespace:
        raise QualificationError("Metric datasource did not resolve in the requested namespace")
    if source.get("queryable") is not True or is_source_leaving(source):
        raise QualificationError("Metric datasource is not queryable")
    catalog = catalog_for_source(source)
    schemas = {str(schema).lower(): str(schema) for schema in source.get("discoveredSchemas") or []}
    fallback = schema_for_source(source)
    if fallback and (not schema_hint or not schemas):
        schemas.setdefault(fallback.lower(), fallback)
    schema = schemas.get(schema_hint.lower(), "") if schema_hint else _sole_metric_schema(schemas)
    if not _IDENTIFIER_PATTERN.fullmatch(catalog) or not _IDENTIFIER_PATTERN.fullmatch(schema):
        raise QualificationError("Metric datasource does not prove the routed catalog and schema")
    return catalog, schema


def _sole_metric_schema(schemas: dict[str, str]) -> str:
    return next(iter(schemas.values())) if len(schemas) == 1 else ""


_REFERENCE_DRIFT_ERROR = "the rewritten SQL no longer references the same tables and columns that were authorized"


def _reference_signature(sql: str, dialect: str) -> tuple[frozenset[str], frozenset[str]] | None:
    """Bare real-table names and column names ``sql`` references, lowercased.

    Qualifiers are deliberately ignored: they are exactly what the post-authorization
    rewrites are allowed to change. ``None`` when ``sql`` does not parse or is nested
    too deeply to walk, which never equals the signature of a statement that does.
    """
    try:
        parsed = sqlglot.parse_one(sql, read=dialect)
        tables = frozenset(t.name.lower() for t in real_tables(parsed))
        columns = frozenset(c.name.lower() for c in parsed.find_all(exp.Column) if c.name)
    except (sqlglot.errors.SqlglotError, RecursionError):
        return None
    return tables, columns


async def qualify_cross_source_sql(
    sql: str,
    table_routing: dict[str, dict[str, str]],
    sources: SourceLookup | None,
    *,
    namespace: str,
    dialect: str = "trino",
) -> str:
    """Qualify table refs so one ``QueryExecutionContext`` no longer has to serve them all.

    Two output forms, by how many DATASOURCES the statement references:

    - spans ONE datasource but two of its schemas → ``"schema"."table"``
      (two-part). The single catalog is supplied by the context (Athena) or the
      connection (direct JDBC), so naming it would only break the direct-JDBC
      route, whose dialect cannot resolve an Athena DataCatalog name.
    - spans TWO OR MORE datasources → ``"catalog"."schema"."table"`` (three-part),
      the only form that can name two catalogs at once.

    Returns ``sql`` unchanged only when qualification is unnecessary or already
    complete:

    - fewer than two distinct ``(datasource, schema)`` targets and no table name
      shared across datasources, so one execution context can serve the statement;
    - every real table reference already carries its catalog;
    - a known non-queryable source, whose downstream Lake Formation denial remains
      authoritative.

    Once qualification is required, missing or malformed routing/source metadata
    raises ``QualificationError``. A partial rewrite is never produced, and the
    caller converts the error into ``PreparedSQL.error`` so the SQL is not executed.

    Registry reads happen after attribution and concurrently, so an unrouted-table
    rejection costs no I/O and complete requests add one round trip rather than one
    per datasource.

    Raises:
        QualificationError: if a required cross-source rewrite cannot safely and
            completely attribute, resolve, validate, or render every real table
            reference.
    """
    if is_fully_catalog_qualified(sql, dialect):
        return sql

    targets = distinct_source_targets(table_routing)
    # A bare name owned by two datasources also triggers qualification.
    cross_source_shared = bare_names_shared_across_datasources(table_routing)
    if len(targets) < 2 and not cross_source_shared:
        return sql
    try:
        parsed = sqlglot.parse_one(sql, dialect=dialect)
    except sqlglot.errors.SqlglotError as exc:
        # Type only, never str(exc): sqlglot's message embeds a window of the
        # statement, so logging it would write user-influenced filter values
        # (names, account numbers) into CloudWatch.
        logger.warning("qualification_parse_failed", error=type(exc).__name__, sql_len=len(sql))
        raise QualificationError(
            f"cross-source SQL could not be parsed for qualification ({type(exc).__name__})"
        ) from exc

    lookup, ambiguous_bare = _routing_index(table_routing)

    # Pass 1 — attribute every reference. No I/O, so both abandon paths below
    # are free, and a namespace with an incomplete routing map costs nothing.
    plan: list[tuple[exp.Table, str, str]] = []
    for table in qualifier_tables(parsed):
        entry = _match_routing(table, lookup, ambiguous_bare)
        if entry is None:
            # Unattributable reference — abandon the whole rewrite (see docstring).
            logger.warning(
                "qualification_incomplete_unrouted_table",
                table=table.name,
                routed_tables=sorted(lookup),
            )
            raise QualificationError(f"cross-source table {table.name!r} has no datasource routing metadata")
        schema = entry.get("sourceSchema", "") or (table.db or "")
        plan.append((table, entry.get("datasourceId", ""), schema))

    if not plan:
        # No real table references (e.g. an all-CTE statement): nothing to
        # qualify, and claiming a rewrite that did not happen would let the
        # executor skip catalog resolution on SQL that still needs it.
        logger.warning("qualification_no_table_references", target_count=len(targets))
        return sql

    if sources is None:
        logger.warning("qualification_failed_no_registry", target_count=len(targets))
        raise QualificationError("cross-source SQL cannot be qualified because the sources registry is unavailable")

    # Pass 2 — one registry read per datasource the statement ACTUALLY
    # references, issued concurrently so the tail is one round trip, not N.
    referenced = sorted({ds_id for _, ds_id, _ in plan})
    records = await asyncio.gather(*(sources.get_source(namespace, ds_id) for ds_id in referenced))
    catalogs: dict[str, str] = {}
    source_schemas: dict[str, str] = {}
    for ds_id, source in zip(referenced, records, strict=True):
        if not source:
            logger.warning("qualification_source_not_found", namespace=namespace, datasource_id=ds_id)
            raise QualificationError(f"cross-source datasource {ds_id!r} was not found")
        if source.get("queryable") is False:
            # Leave the SQL unqualified for a non-queryable source: Athena + Lake
            # Formation make the access decision at execution, and asserting a
            # catalog the LF grant may not permit would turn a clean denial into a
            # malformed reference.
            logger.warning("qualification_source_not_queryable", namespace=namespace, datasource_id=ds_id)
            return sql
        catalogs[ds_id] = catalog_for_source(source)
        source_schemas[ds_id] = schema_for_source(source)

    # Pass 3 — resolve and validate everything BEFORE mutating any node, so a
    # late failure cannot leave a half-rewritten statement.
    resolved: list[tuple[exp.Table, str, str]] = []
    for table, ds_id, schema in plan:
        schema = schema or source_schemas.get(ds_id, "")
        if not schema:
            logger.warning("qualification_incomplete_no_schema", table=table.name, datasource_id=ds_id)
            raise QualificationError(f"cross-source table {table.name!r} has no source schema metadata")
        catalog = catalogs[ds_id]
        if not _IDENTIFIER_PATTERN.match(catalog) or not _IDENTIFIER_PATTERN.match(schema):
            logger.warning(
                "qualification_invalid_identifier",
                namespace=namespace,
                datasource_id=ds_id,
                table=table.name,
            )
            raise QualificationError(f"cross-source routing for table {table.name!r} has an invalid catalog or schema")
        resolved.append((table, catalog, schema))

    # One datasource spanning two schemas is two-part (the context or connection
    # supplies the catalog); two or more datasources, or a name another datasource
    # also owns, is three-part.
    references_shared_name = any(t.name.lower() in cross_source_shared for t, _, _ in resolved)
    qualify_catalog = len(referenced) > 1 or references_shared_name
    for table, catalog, schema in resolved:
        # quoted=True: catalog names may contain hyphens; Athena accepts quoted
        # catalog and schema.
        table.set("db", exp.to_identifier(schema, quoted=True))
        if qualify_catalog:
            table.set("catalog", exp.to_identifier(catalog, quoted=True))

    qualified = parsed.sql(dialect=dialect)
    # The rewrite re-renders the whole statement, so re-parse the output and
    # confirm the real (non-CTE) table count is preserved; on a mismatch, refuse.
    # (Structural firewall rules are re-run on this output by the executor.)
    try:
        reparsed = sqlglot.parse_one(qualified, read=dialect)
        after = real_tables(reparsed)
    except sqlglot.errors.SqlglotError:
        after = None
    if after is None or len(after) != len(resolved):
        logger.warning(
            "qualification_roundtrip_mismatch",
            namespace=namespace,
            before=len(resolved),
            after=(len(after) if after is not None else -1),
        )
        raise QualificationError("cross-source SQL qualification could not preserve every table reference")
    logger.info(
        "cross_source_sql_qualified",
        namespace=namespace,
        target_count=len(targets),
        tables_qualified=len(resolved),
    )
    return qualified


def _routing_index(
    table_routing: dict[str, dict[str, str]],
) -> tuple[dict[str, dict[str, str]], dict[str, set[tuple[str, str]]]]:
    """Index routing entries by every key form a SQL reference might take.

    VKG keys ``datasourceRouting`` by the reference as it appeared in the
    translated SQL (``schema.table`` or bare ``table``). Index both, lowercased,
    so matching does not depend on how sqlglot normalised the identifier.

    A bare key is registered only while every qualified ref answering to it would
    qualify the SAME way. Ambiguity is therefore measured on the
    ``(datasourceId, sourceSchema)`` pair each ref resolves to, not on the
    datasource id alone (two schemas of one source can collide on a bare name).
    Entries needed to re-derive a collision here may be absent from the routing
    map, which is what :func:`ambiguous_reference` covers.

    Returns:
        ``(index, ambiguous_bare)`` where ``ambiguous_bare`` maps a withheld bare
        name to the ``(datasource, schema)`` pairs that claim it, so
        :func:`_match_routing` can tell "no routing for this table" (abandon the
        rewrite) apart from "this table name is ambiguous" (fail loudly) — the two
        need opposite treatment.
    """
    index: dict[str, dict[str, str]] = {}
    bare_targets: dict[str, set[tuple[str, str]]] = {}
    for ref, entry in table_routing.items():
        parts = split_sql_ident_path(ref.lower())
        key = ".".join(parts)
        index[key] = entry
        bare = parts[-1]
        target = (entry.get("datasourceId", ""), entry.get("sourceSchema", "").lower())
        bare_targets.setdefault(bare, set()).add(target)
        index.setdefault(bare, entry)
    ambiguous_bare = {bare: targets for bare, targets in bare_targets.items() if len(targets) > 1}
    for bare in ambiguous_bare:
        index.pop(bare, None)
    return index, ambiguous_bare


def _match_routing(
    table: exp.Table,
    lookup: dict[str, dict[str, str]],
    ambiguous_bare: dict[str, set[tuple[str, str]]],
) -> dict[str, str] | None:
    """Resolve ``table`` against the routing index, qualified form first.

    Returns ``None`` when the reference is unrouted; the caller then raises
    ``QualificationError``.

    Raises:
        QualificationError: when the reference is BARE and that bare name is
            claimed by two ``(datasource, schema)`` pairs: the collision lost
            information at induction time, so guessing a catalog risks reading
            the wrong physical table. Re-inducing the namespace makes the mapping
            emit ``"schema"."table"`` for the shared name.
    """
    name = table.name.lower()
    if table.db:
        qualified = f"{table.db.lower()}.{name}"
        if qualified in lookup:
            return lookup[qualified]
    if name in ambiguous_bare:
        claimants = sorted(f"{ds or '?'}/{schema or '?'}" for ds, schema in ambiguous_bare[name])
        raise QualificationError(
            f"Cannot execute a cross-source query: table '{table.name}' exists in more than one "
            f"data source or schema ({claimants}) and the query does not say which. "
            "Re-induce this namespace so its mappings carry schema-qualified table names."
        )
    return lookup.get(name)
