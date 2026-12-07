// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** The SQL Aggregation builder (E1): a table, an aggregate of one column, and row filters.
 *
 *  Until fragments carry SQL metrics (H), the builder saves the SELECT it composes as the metric's expression. The
 *  composition is fixed, so a stored expression that reads back to the same text reopens in the builder; any other
 *  SELECT is raw SQL (E2). */

import { isReserved } from "./sql-reserved-words";
import { isOneOf } from "@utils/type-guards";

export const AGGREGATES = [
  "SUM",
  "COUNT",
  "AVG",
  "MIN",
  "MAX",
  "COUNT_DISTINCT",
] as const;
export type Aggregate = (typeof AGGREGATES)[number];

export const SQL_OPERATORS = ["=", "<>", ">", ">=", "<", "<="] as const;
export type SqlOperator = (typeof SQL_OPERATORS)[number];

export interface SqlFilter {
  column: string;
  operator: SqlOperator;
  value: string;
  /** How the value is written: quoted text, or a number. From the column's type (text when the type is missing);
   *  a filter without one (an older save) writes a value that looks like a number as a number. */
  type?: "text" | "number";
}

const NUMERIC_TYPE =
  /^(tinyint|smallint|int|integer|bigint|int\d+|decimal|numeric|number|float|real|double|double precision)\b/i;

/** A filter's value type from its column's data type: a numeric column takes numbers, anything else text. A missing
 *  type is text: a quoted value on a numeric column is coerced or refused loudly, an unquoted one on a text column
 *  can match the wrong rows. */
export function valueTypeOf(dataType: string | undefined): "text" | "number" {
  return dataType && NUMERIC_TYPE.test(dataType.trim()) ? "number" : "text";
}

export interface SqlAggregation {
  table: string;
  aggregate: Aggregate;
  /** The aggregated column; empty for COUNT of rows. */
  column: string;
  filters: SqlFilter[];
}

// Unquoted names fold case in most databases, so only an all-lower-case plain name the dialect doesn't reserve is left
// unquoted.
const SIMPLE = /^[a-z_][a-z0-9_]*$/;
const NUMBER = /^-?\d+(\.\d+)?$/;
const BACKTICKS = new Set(["MYSQL", "DATABRICKS"]);

function identifier(name: string, dialect: string): string {
  if (SIMPLE.test(name) && !isReserved(name, dialect)) return name;
  return BACKTICKS.has(dialect)
    ? `\`${name.replace(/`/g, "``")}\``
    : `"${name.replace(/"/g, '""')}"`;
}

// These read a backslash in a string as an escape (MySQL in its default mode); PostgreSQL and Trino read it as written.
const BACKSLASH_ESCAPES = new Set([
  "MYSQL",
  "DATABRICKS",
  "SNOWFLAKE",
  "REDSHIFT",
]);
// Spark SQL has no '' escape (it joins two adjacent strings), so Databricks writes a quote as \'.
const BACKSLASH_QUOTE = new Set(["DATABRICKS"]);

function literal(f: SqlFilter, dialect: string): string {
  const v = f.value.trim();
  const asNumber =
    f.type === "number" || (f.type === undefined && NUMBER.test(v));
  if (asNumber && NUMBER.test(v)) return v;
  const escaped = BACKSLASH_ESCAPES.has(dialect) ? v.replace(/\\/g, "\\\\") : v;
  const quote = BACKSLASH_QUOTE.has(dialect) ? "\\'" : "''";
  return `'${escaped.replace(/'/g, quote)}'`;
}

const aliasOf = (table: string) =>
  (table.match(/[A-Za-z]/)?.[0] ?? "t").toLowerCase();

/** `SELECT SUM(o.total_amount) AS value FROM orders o WHERE o.status = 'completed'`, or "" until a table is chosen,
 *  and until a column is chosen for any aggregate but COUNT (only COUNT(*) is valid SQL). */
export function composeSql(input: SqlAggregation, dialect: string): string {
  if (!input.table || (!input.column && input.aggregate !== "COUNT")) return "";
  const alias = aliasOf(input.table);
  const ref = (column: string) => `${alias}.${identifier(column, dialect)}`;
  const target = input.column ? ref(input.column) : "*";
  const measure =
    input.aggregate === "COUNT_DISTINCT"
      ? `COUNT(DISTINCT ${target})`
      : `${input.aggregate}(${target})`;
  const where = input.filters
    .filter((f) => f.column && f.value.trim())
    .map((f) => `${ref(f.column)} ${f.operator} ${literal(f, dialect)}`);
  return [
    `SELECT ${measure} AS value FROM ${identifier(input.table, dialect)} ${alias}`,
    ...(where.length ? [`WHERE ${where.join(" AND ")}`] : []),
  ].join(" ");
}

const NAME =
  String.raw`(?:[A-Za-z_][A-Za-z0-9_]*|"(?:[^"]|"")+"|` + "`(?:[^`]|``)+`)";
const COMPOSED = new RegExp(
  String.raw`^SELECT (COUNT\(DISTINCT |SUM\(|COUNT\(|AVG\(|MIN\(|MAX\()(?:([a-z])\.(${NAME})|\*)\) AS value FROM (${NAME}) ([a-z])(?: WHERE (.*))?$`,
);
const filterPattern = (text: string) =>
  new RegExp(
    String.raw`^([a-z])\.(${NAME}) (=|<>|>=|<=|>|<) (-?\d+(?:\.\d+)?|${text})$`,
  );
const FILTER = filterPattern(String.raw`'(?:[^']|'')*'`);
const BACKSLASH_FILTER = filterPattern(String.raw`'(?:[^'\\]|''|\\[\s\S])*'`);

function unquote(name: string): string {
  if (name.startsWith('"')) return name.slice(1, -1).replace(/""/g, '"');
  if (name.startsWith("`")) return name.slice(1, -1).replace(/``/g, "`");
  return name;
}

function unliteral(
  text: string,
  dialect: string,
): { value: string; type: "text" | "number" } {
  if (!text.startsWith("'")) return { value: text, type: "number" };
  const inner = text.slice(1, -1);
  // Any other escape (\n, \t) reads back as its letter, so the strict re-compose sends that SELECT to raw SQL.
  return {
    value: BACKSLASH_ESCAPES.has(dialect)
      ? inner.replace(/\\([\s\S])|''/g, (_, c?: string) => c ?? "'")
      : inner.replace(/''/g, "'"),
    type: "text",
  };
}

/** The WHERE clause's conditions: split on " AND " outside quoted values only. */
function conditions(where: string, dialect: string): string[] {
  const backslash = BACKSLASH_ESCAPES.has(dialect);
  const parts: string[] = [];
  let quoted = false;
  let start = 0;
  for (let i = 0; i < where.length; i++) {
    if (quoted && backslash && where[i] === "\\") i++;
    else if (where[i] === "'") quoted = !quoted;
    else if (!quoted && where.startsWith(" AND ", i)) {
      parts.push(where.slice(start, i));
      start = i + " AND ".length;
      i = start - 1;
    }
  }
  parts.push(where.slice(start));
  return parts;
}

/** The builder's fields for a stored SELECT, or null when the console did not compose it (open it as raw SQL). */
export function readComposedSql(
  sql: string,
  dialect: string,
): SqlAggregation | null {
  const m = COMPOSED.exec(sql.trim());
  if (!m) return null;
  const [, head, , column, table, , where] = m;
  const aggregate =
    head === "COUNT(DISTINCT " ? "COUNT_DISTINCT" : head.slice(0, -1);
  if (!isOneOf(AGGREGATES, aggregate)) return null;
  const filters: SqlFilter[] = [];
  const filter = BACKSLASH_ESCAPES.has(dialect) ? BACKSLASH_FILTER : FILTER;
  for (const part of where ? conditions(where, dialect) : []) {
    const f = filter.exec(part);
    if (!f || !isOneOf(SQL_OPERATORS, f[3])) return null;
    filters.push({
      column: unquote(f[2]),
      operator: f[3],
      ...unliteral(f[4], dialect),
    });
  }
  const input: SqlAggregation = {
    table: unquote(table),
    aggregate,
    column: column ? unquote(column) : "",
    filters,
  };
  return composeSql(input, dialect) === sql.trim() ? input : null;
}

/** A saved expression entry (one of `expression.dialects`). */
export interface DialectExpression {
  dialect: string;
  expression: string;
}

/** The entries the builder saves: the SELECT in the chosen dialect and, when that dialect writes it differently from
 *  Trino (a backslash, a Databricks quote, a backtick-quoted name), the Trino form beside it. Tier 1 runs the TRINO
 *  entry, else the first, as Trino SQL, so the Trino form is what runs. */
export function composeDialects(
  input: SqlAggregation,
  dialect: string,
): DialectExpression[] {
  const own = { dialect, expression: composeSql(input, dialect) };
  const trino = composeSql(input, "TRINO");
  return dialect === "TRINO" || own.expression === trino
    ? [own]
    : [own, { dialect: "TRINO", expression: trino }];
}

/** The builder's fields and dialect for saved entries, or null when they are not exactly what composeDialects
 *  writes (open them as raw SQL, as stored). An older one-entry save that now needs its Trino form is raw too. */
export function readComposedDialects(
  entries: DialectExpression[],
): { aggregation: SqlAggregation; dialect: string } | null {
  const first = entries[0];
  if (!first || entries.length > 2) return null;
  const aggregation = readComposedSql(first.expression, first.dialect);
  if (!aggregation) return null;
  const written = composeDialects(aggregation, first.dialect);
  const same =
    written.length === entries.length &&
    written.every(
      (e, i) =>
        e.dialect === entries[i].dialect &&
        e.expression === entries[i].expression.trim(),
    );
  return same ? { aggregation, dialect: first.dialect } : null;
}

/** The raw rows to save, given the entries the metric was loaded with. When those were the builder's pair (a
 *  dialect's SELECT and its Trino form) and the Trino row is still there unchanged, it follows whatever the author did
 *  to the other rows (an edit, a relabel, an added row): rebuilt when one row is left that the builder still writes
 *  in its dialect, kept out when that row is itself relabelled TRINO, and otherwise dropped (droppedTrino), so Tier 1
 *  runs the rows the author sees, read as Trino SQL, never the old query. A Trino row the author edited is theirs,
 *  and so is a removed one: the rows are saved as they are, but a removal is said (droppedTrino) when the row left
 *  still needs a Trino form, since Tier 1 then reads that row as Trino SQL. */
export function rawEntriesToSave(
  rows: DialectExpression[],
  loaded: DialectExpression[],
): { entries: DialectExpression[]; droppedTrino: boolean } {
  const as = { entries: rows, droppedTrino: false };
  if (loaded.length !== 2 || !readComposedDialects(loaded)) return as;
  const [own, trino] = loaded;
  const at = rows.findIndex(
    (r) => r.dialect === "TRINO" && r.expression === trino.expression,
  );
  if (at < 0) {
    if (rows.some((r) => r.dialect === "TRINO")) return as;
    const [row] = rows;
    const aggregation =
      rows.length === 1 ? readComposedSql(row.expression, row.dialect) : null;
    const needsNone =
      aggregation !== null &&
      composeDialects(aggregation, row.dialect).length === 1;
    return { entries: rows, droppedTrino: rows.length > 0 && !needsNone };
  }
  const others = rows.filter((_, i) => i !== at);
  const unchanged =
    others.length === 1 &&
    others[0].dialect === own.dialect &&
    others[0].expression === own.expression;
  if (unchanged || others.length === 0) return as;
  if (others.length === 1) {
    const [row] = others;
    if (row.dialect === "TRINO")
      return { entries: others, droppedTrino: false };
    const aggregation = readComposedSql(row.expression, row.dialect);
    if (aggregation)
      return {
        entries: composeDialects(aggregation, row.dialect),
        droppedTrino: false,
      };
  }
  return {
    entries: others,
    droppedTrino: !others.some((r) => r.dialect === "TRINO"),
  };
}

const STATEMENT = /^\s*(?:\(\s*)*(?:SELECT|WITH)\b/i;
const LEADING_COMMENTS = /^(?:\s+|--[^\n]*(?:\n|$)|\/\*[\s\S]*?\*\/)*/;

/** Whether raw SQL is a full statement (E2), as the metric service requires: a bare aggregate such as
 *  `SUM(orders.total)` is not. */
export function isFullSelectSql(sql: string): boolean {
  return STATEMENT.test(sql.replace(LEADING_COMMENTS, ""));
}
