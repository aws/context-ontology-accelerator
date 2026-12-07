// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** The read-only definition of a graph (SPARQL) metric, from the evaluate catalog's stored segment.
 *
 *  A stored SPARQL body is a tree (triples and filters). ``sparqlText`` renders it as coa_common's
 *  render_sparql does, pinned to tests/unit/fixtures/sparql-body-render.json, so the definition shows the
 *  pattern the server runs. */

import type { EvaluateParameter } from "../api-hooks/use-evaluate-metrics";
import type { AppTranslate } from "../i18n/LocaleProvider";
import type { AppMessage } from "../i18n/appMessages";

interface Term {
  var?: string;
  param?: string;
  iri?: string;
  literal?: string;
  datatype?: string;
}

interface StoredSparql {
  text?: string;
  pattern?: Array<{ s: Term; p: string; o: Term }>;
  filters?: Array<{ var: string; op: string; value: Term }>;
}

/** coa_common.governed_model.sparql_text's _RENDER_OPS, the inverse of its _OPS (SPARQL has "!=", not "<>"). */
const RENDER_OPS: Record<string, string> = {
  EQ: "=",
  NE: "!=",
  GT: ">",
  LT: "<",
  GTE: ">=",
  LTE: "<=",
};
const LANG_PREFIX = "urn:coa:lang:";

function term(t: Term): string {
  if (t.var !== undefined) return `?${t.var}`;
  if (t.param !== undefined) return `?${t.param}`;
  if (t.iri !== undefined) return `<${t.iri}>`;
  const escaped = (t.literal ?? "")
    .replace(/\\/g, "\\\\")
    .replace(/"/g, '\\"')
    .replace(/\n/g, "\\n")
    .replace(/\t/g, "\\t");
  const text = `"${escaped}"`;
  if (t.datatype === undefined) return text;
  if (t.datatype.startsWith(LANG_PREFIX))
    return `${text}@${t.datatype.slice(LANG_PREFIX.length)}`;
  return `${text}^^<${t.datatype}>`;
}

/** The SPARQL text of a stored segment body, or null when the body is not SPARQL. */
export function sparqlText(body: unknown): string | null {
  const sparql = (body as { sparql?: StoredSparql } | undefined)?.sparql;
  if (!sparql) return null;
  if (typeof sparql.text === "string") return sparql.text;
  const lines = (sparql.pattern ?? []).map(
    (t) => `${term(t.s)} <${t.p}> ${term(t.o)} .`,
  );
  for (const f of sparql.filters ?? [])
    lines.push(
      `FILTER (?${f.var} ${RENDER_OPS[f.op] ?? f.op} ${term(f.value)})`,
    );
  return lines.join("\n");
}

/** What a parameter admits, in words: its class, bounds, values, default and comparison. */
export function parameterDetails(
  p: EvaluateParameter,
  t: AppTranslate,
): string {
  const parts: string[] = [];
  if (p.entityClass) parts.push(p.entityClass);
  if (p.minimum !== undefined && p.maximum !== undefined)
    parts.push(
      t("{minimum} to {maximum}", {
        minimum: String(p.minimum),
        maximum: String(p.maximum),
      }),
    );
  else if (p.minimum !== undefined)
    parts.push(t("at least {minimum}", { minimum: String(p.minimum) }));
  else if (p.maximum !== undefined)
    parts.push(t("at most {maximum}", { maximum: String(p.maximum) }));
  if (p.allowedValues?.length)
    parts.push(t("one of {values}", { values: p.allowedValues.join(", ") }));
  if (p.default !== undefined)
    parts.push(t("default {value}", { value: String(p.default) }));
  if (p.operator)
    parts.push(t("compared with {operator}", { operator: p.operator }));
  return parts.join(", ");
}

/** One preset as text: its name and the values it binds. */
export function presetText(
  name: string,
  values: Record<string, string>,
): string {
  const bound = Object.entries(values)
    .map(([k, v]) => `${k} = ${v}`)
    .join(", ");
  return `${name}: ${bound}`;
}

export const ABSENCE_TEXT: Record<string, AppMessage> = {
  no_row_or_edge:
    "A member with no row or edge for the condition is not in the segment.",
};
