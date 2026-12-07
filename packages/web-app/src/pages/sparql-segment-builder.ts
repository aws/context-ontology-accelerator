// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** The SPARQL Aggregation builder: members of a class that match conditions.
 *
 *  A condition is a property path from the member, a comparator and a value or a typed parameter. Conditions
 *  whose paths start with the same relationship (and variable) share that related node, so
 *  "app affinity › target is YouTube" and "app affinity › score > ?threshold" describe one affinity.
 *
 *  The builder writes the stored tree (coa_common bodies: pattern and filters) directly. A stored segment opens in
 *  the builder only when its tree reads back to exactly the same segment document and states no type (the builder
 *  takes the class from the entity); otherwise it opens as raw SPARQL. */

import { isRecord } from "@utils/type-guards";
import { RDF_TYPE } from "@utils/turtleLexer";

export const XSD = "http://www.w3.org/2001/XMLSchema#";

export interface Term {
  var?: string;
  param?: string;
  iri?: string;
  literal?: string;
  datatype?: string;
}

export type FilterOp = "EQ" | "NE" | "GT" | "LT" | "GTE" | "LTE";

export interface SparqlTree {
  languageVersion: string;
  memberVariable: string;
  pattern: Array<{ s: Term; p: string; o: Term }>;
  filters?: Array<{ var: string; op: FilterOp; value: Term }>;
}

export const COMPARATORS = ["=", "!=", ">", ">=", "<", "<="] as const;
export type Comparator = (typeof COMPARATORS)[number];

const OP_OF: Record<Comparator, FilterOp> = {
  "=": "EQ",
  "!=": "NE",
  ">": "GT",
  ">=": "GTE",
  "<": "LT",
  "<=": "LTE",
};
const COMPARATOR_OF: Record<FilterOp, Comparator> = {
  EQ: "=",
  NE: "!=",
  GT: ">",
  GTE: ">=",
  LT: "<",
  LTE: "<=",
};

/** A segment parameter document, as stored (unknown keys such as operatorOverride are kept). */
export interface ParameterDoc {
  name: string;
  type: "number" | "enum" | "entity";
  minimum?: string;
  maximum?: string;
  default?: string;
  operator?: string;
  entityClass?: string;
  allowedValues?: string[];
  [extra: string]: unknown;
}

/** What a condition's last property holds: a related item (an IRI), a number or text. */
export type ValueKind = "iri" | "number" | "text";

export type ConditionValue =
  | { kind: "value"; text: string; datatype?: string }
  | { kind: "parameter"; parameter: ParameterDoc };

export interface Hop {
  property: string;
  variable: string;
}

export interface Condition {
  /** The relationships walked before the last property, each binding a variable. */
  hops: Hop[];
  property: string;
  valueKind: ValueKind;
  comparator: Comparator;
  value: ConditionValue;
  /** The value is the triple's object (an IRI or entity parameter); otherwise a FILTER on `variable`. */
  inline: boolean;
  variable: string;
}

export type Measure =
  | { agg: "COUNT" }
  | { agg: "SUM" | "AVG" | "MIN" | "MAX"; property: string };

export const MEASURE_AGGS = ["COUNT", "SUM", "AVG", "MIN", "MAX"] as const;

export interface BuilderState {
  memberVariable: string;
  conditions: Condition[];
}

/** The parameter types the server admits for a condition's value kind. */
export const PARAMETER_TYPE: Record<ValueKind, ParameterDoc["type"]> = {
  iri: "entity",
  number: "number",
  text: "enum",
};

/** What a condition can compare with. A number is always a parameter: the server refuses a typed number literal at
 *  save (require_compilable), and a plain one would compare as text. */
export function compareKinds(valueKind: ValueKind): ConditionValue["kind"][] {
  return valueKind === "number" ? ["parameter"] : ["value", "parameter"];
}

const isNumber = (text: string) => /^[+-]?\d+(\.\d+)?$/.test(text.trim());

/** A literal's datatype as the server's text parser types it: decimal with a dot, integer without, none for text. */
export function literalDatatype(text: string): string | undefined {
  if (!isNumber(text)) return undefined;
  return XSD + (text.includes(".") ? "decimal" : "integer");
}

function valueTerm(c: Condition): Term {
  if (c.value.kind === "parameter") return { param: c.value.parameter.name };
  if (c.valueKind === "iri") return { iri: c.value.text.trim() };
  const text = c.valueKind === "number" ? c.value.text.trim() : c.value.text;
  // Only a number is typed from its digits; a text value such as zip 02139 stays text (or keeps its stored type).
  const datatype =
    c.value.datatype ??
    (c.valueKind === "number" ? literalDatatype(text) : undefined);
  return datatype ? { literal: text, datatype } : { literal: text };
}

/** The stored tree of the builder's conditions, triples in condition order, each shared triple once. */
export function builderTree(state: BuilderState): SparqlTree {
  const pattern: SparqlTree["pattern"] = [];
  const filters: NonNullable<SparqlTree["filters"]> = [];
  const seen = new Set<string>();
  const add = (s: string, p: string, o: Term) => {
    const key = JSON.stringify([s, p, o]);
    if (seen.has(key)) return;
    seen.add(key);
    pattern.push({ s: { var: s }, p, o });
  };
  for (const c of state.conditions) {
    let subject = state.memberVariable;
    for (const hop of c.hops) {
      add(subject, hop.property, { var: hop.variable });
      subject = hop.variable;
    }
    if (c.inline) {
      add(subject, c.property, valueTerm(c));
    } else {
      add(subject, c.property, { var: c.variable });
      filters.push({
        var: c.variable,
        op: OP_OF[c.comparator],
        value: valueTerm(c),
      });
    }
  }
  return {
    languageVersion: "1.1",
    memberVariable: state.memberVariable,
    pattern,
    ...(filters.length ? { filters } : {}),
  };
}

/** The parameters the conditions use, in order of first use. */
export function builderParameters(state: BuilderState): ParameterDoc[] {
  const out: ParameterDoc[] = [];
  for (const c of state.conditions) {
    if (c.value.kind !== "parameter") continue;
    const p = c.value.parameter;
    if (!out.some((q) => q.name === p.name)) out.push(cleanParameter(p));
  }
  return out;
}

/** A parameter document without blank optional fields, as the server stores it. */
function cleanParameter(p: ParameterDoc): ParameterDoc {
  const out: ParameterDoc = { ...p, name: p.name.trim() };
  for (const key of [
    "minimum",
    "maximum",
    "default",
    "operator",
    "entityClass",
  ] as const) {
    const value = out[key];
    if (typeof value === "string" && value.trim()) out[key] = value.trim();
    else delete out[key];
  }
  if (out.type !== "enum" || !out.allowedValues?.length)
    delete out.allowedValues;
  return out;
}

type Edge = { p: string; o: Term; index: number };

/** The builder's conditions for a stored tree and its parameters, or null when the tree is not that shape. */
export function conditionsFromTree(
  tree: SparqlTree,
  parameters: ParameterDoc[],
): BuilderState | null {
  const member = tree.memberVariable;
  const edges = new Map<string, Edge[]>();
  const objectUses = new Map<string, number>();
  for (const [index, t] of tree.pattern.entries()) {
    if (t.s.var === undefined || t.p === RDF_TYPE) return null;
    edges.set(t.s.var, [
      ...(edges.get(t.s.var) ?? []),
      { p: t.p, o: t.o, index },
    ]);
    if (t.o.var !== undefined)
      objectUses.set(t.o.var, (objectUses.get(t.o.var) ?? 0) + 1);
  }
  if ((objectUses.get(member) ?? 0) > 0) return null;
  for (const uses of objectUses.values()) if (uses > 1) return null;
  const filtersOn = new Map<string, NonNullable<SparqlTree["filters"]>>();
  for (const f of tree.filters ?? []) {
    if (f.value.var !== undefined) return null;
    filtersOn.set(f.var, [...(filtersOn.get(f.var) ?? []), f]);
  }
  const byName = new Map(parameters.map((p) => [p.name, p]));
  const conditions: Condition[] = [];
  const visited = new Set<string>([member]);

  const leafValue = (o: Term): ConditionValue | null => {
    if (o.param !== undefined) {
      const parameter = byName.get(o.param);
      return parameter ? { kind: "parameter", parameter } : null;
    }
    if (o.iri !== undefined) return { kind: "value", text: o.iri };
    if (o.literal !== undefined)
      return { kind: "value", text: o.literal, datatype: o.datatype };
    return null;
  };
  const kindOf = (o: Term, parameter?: ParameterDoc): ValueKind => {
    if (o.iri !== undefined || parameter?.type === "entity") return "iri";
    if (parameter?.type === "number") return "number";
    if (
      o.datatype &&
      /#(decimal|integer|double|float|int|long)$/.test(o.datatype)
    )
      return "number";
    return "text";
  };

  const walk = (subject: string, hops: Hop[]): boolean => {
    for (const edge of edges.get(subject) ?? []) {
      const { p, o } = edge;
      if (o.var === undefined) {
        const value = leafValue(o);
        if (!value) return false;
        const parameter =
          value.kind === "parameter" ? value.parameter : undefined;
        conditions.push({
          hops,
          property: p,
          valueKind: kindOf(o, parameter),
          comparator: "=",
          value,
          inline: true,
          variable: "",
        });
        continue;
      }
      if (visited.has(o.var)) return false;
      visited.add(o.var);
      const filters = filtersOn.get(o.var) ?? [];
      if (edges.has(o.var)) {
        if (filters.length) return false;
        if (!walk(o.var, [...hops, { property: p, variable: o.var }]))
          return false;
        continue;
      }
      if (!filters.length) return false;
      for (const f of filters) {
        const value = leafValue(f.value);
        if (!value) return false;
        const parameter =
          value.kind === "parameter" ? value.parameter : undefined;
        conditions.push({
          hops,
          property: p,
          valueKind: kindOf(f.value, parameter),
          comparator: COMPARATOR_OF[f.op],
          value,
          inline: false,
          variable: o.var,
        });
      }
    }
    return true;
  };
  if (!walk(member, [])) return null;
  if (visited.size !== new Set([member, ...objectUses.keys()]).size)
    return null;
  const state = { memberVariable: member, conditions };
  const same =
    canonical(builderTree(state)) === canonical(tree) &&
    canonical(builderParameters(state)) === canonical(parameters);
  return same ? state : null;
}

/** The value with every object's keys in sorted order. */
function sorted(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(sorted);
  if (isRecord(value))
    return Object.fromEntries(
      Object.keys(value)
        .sort()
        .map((k) => [k, sorted(value[k])]),
    );
  return value;
}

/** JSON with sorted keys, so two documents compare by content. */
export function canonical(value: unknown): string {
  return JSON.stringify(sorted(value));
}

/** The local name of an IRI: after its last `/` or `#`. */
export function localName(iri: string): string {
  const cut = Math.max(iri.lastIndexOf("/"), iri.lastIndexOf("#"));
  return cut < 0 ? iri : iri.slice(cut + 1);
}

/** The namespace of an IRI: everything up to its last `/` or `#`. */
export function iriNamespace(iri: string): string {
  const cut = Math.max(iri.lastIndexOf("/"), iri.lastIndexOf("#"));
  return cut < 0 ? "" : iri.slice(0, cut + 1);
}

/** A variable name for a property that no other name in `taken` uses. */
export function freshVariable(property: string, taken: Set<string>): string {
  const base =
    localName(property).replace(/\W/g, "_").replace(/^(\d)/, "_$1") || "v";
  let name = base;
  for (let i = 2; taken.has(name); i++) name = `${base}${i}`;
  return name;
}

/** Every variable and parameter name the state uses. */
export function takenNames(state: BuilderState): Set<string> {
  const taken = new Set([state.memberVariable]);
  for (const c of state.conditions) {
    for (const h of c.hops) taken.add(h.variable);
    if (c.variable) taken.add(c.variable);
    if (c.value.kind === "parameter") taken.add(c.value.parameter.name);
  }
  return taken;
}

/** A new condition on `path` (relationships, then the last property), sharing hops another condition walks. */
export function newCondition(
  state: BuilderState,
  path: string[],
  valueKind: ValueKind,
): Condition {
  const taken = takenNames(state);
  const hops: Hop[] = [];
  for (const [i, property] of path.slice(0, -1).entries()) {
    const shared = state.conditions.find(
      (c) =>
        c.hops.length > i &&
        c.hops[i].property === property &&
        hops.every((h, j) => c.hops[j].variable === h.variable),
    );
    const variable = shared?.hops[i].variable ?? freshVariable(property, taken);
    taken.add(variable);
    hops.push({ property, variable });
  }
  const property = path[path.length - 1];
  const inline = valueKind === "iri";
  const variable = inline ? "" : freshVariable(property, taken);
  if (valueKind !== "number")
    return {
      hops,
      property,
      valueKind,
      comparator: "=",
      value: { kind: "value", text: "" },
      inline,
      variable,
    };
  // "> ?incomeValue": the template's strict operator, which a number parameter declares without an override.
  taken.add(variable);
  const name = freshVariable(`${localName(property)}Value`, taken);
  return {
    hops,
    property,
    valueKind,
    comparator: ">",
    value: {
      kind: "parameter",
      parameter: { name, type: "number", operator: ">" },
    },
    inline,
    variable,
  };
}

/** The condition's path: its relationships, then its last property. */
export const conditionPath = (c: Condition) => [
  ...c.hops.map((h) => h.property),
  c.property,
];

/** The SPARQL term of a value in the preview: an IRI, a number, or a quoted string. */
function previewTerm(term: Term, defaults: Map<string, ParameterDoc>): string {
  if (term.var !== undefined) return `?${term.var}`;
  if (term.param !== undefined) {
    const p = defaults.get(term.param);
    if (p?.default === undefined) return `?${term.param}`;
    if (p.type === "entity") return `<${p.default}>`;
    if (p.type === "number") return p.default;
    return JSON.stringify(p.default);
  }
  if (term.iri !== undefined) return `<${term.iri}>`;
  const text = JSON.stringify(term.literal ?? "");
  if (!term.datatype) return text;
  if (term.datatype === XSD + "decimal" || term.datatype === XSD + "integer")
    return term.literal ?? "";
  if (term.datatype.startsWith("urn:coa:lang:"))
    return `${text}@${term.datatype.slice("urn:coa:lang:".length)}`;
  return `${text}^^<${term.datatype}>`;
}

const FILTER_TEXT: Record<FilterOp, string> = {
  EQ: "=",
  NE: "!=",
  GT: ">",
  LT: "<",
  GTE: ">=",
  LTE: "<=",
};

/** `<ns>local` written as `:local` wherever the IRI is in the member class's namespace. */
export function compactIris(text: string, namespace: string): string {
  if (!namespace) return text;
  const escaped = namespace.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const iri = new RegExp(`<${escaped}([A-Za-z_][\\w-]*)>`, "g");
  // A quoted string is a value, shown as written: only the IRIs outside quotes are compacted.
  return text
    .split(/("(?:[^"\\]|\\.)*")/)
    .map((part, i) => (i % 2 === 1 ? part : part.replace(iri, ":$1")))
    .join("");
}

/** The query a segment runs, read-only: parameter defaults filled in, IRIs in the member
 *  class's namespace written as `:name`. COUNT counts the distinct members; the other measures aggregate a
 *  property of each member. */
export function segmentQuery(
  classIri: string,
  tree: SparqlTree,
  parameters: ParameterDoc[],
  measure: Measure = { agg: "COUNT" },
): string {
  // A measure with no property yet has no query: an empty predicate would read as one that runs nothing.
  if (measure.agg !== "COUNT" && !measure.property) return "";
  const member = `?${tree.memberVariable}`;
  const defaults = new Map(parameters.map((p) => [p.name, p]));
  const lines = [
    ...(classIri ? [`${member} a <${classIri}> .`] : []),
    ...tree.pattern.map(
      (t) =>
        `${previewTerm(t.s, defaults)} <${t.p}> ${previewTerm(t.o, defaults)} .`,
    ),
    ...(tree.filters ?? []).map(
      (f) =>
        `FILTER (?${f.var} ${FILTER_TEXT[f.op]} ${previewTerm(f.value, defaults)})`,
    ),
  ];
  const body =
    measure.agg === "COUNT"
      ? [
          `SELECT (COUNT(DISTINCT ${member}) AS ?value) WHERE {`,
          ...lines.map((l) => `  ${l}`),
          "}",
        ]
      : // Each member once, then its property: a member matching the pattern twice is not counted twice.
        [
          `SELECT (${measure.agg}(?measured) AS ?value) WHERE {`,
          "  {",
          `    SELECT DISTINCT ${member} WHERE {`,
          ...lines.map((l) => `      ${l}`),
          "    }",
          "  }",
          `  ${member} <${measure.property}> ?measured .`,
          "}",
        ];
  const namespace = iriNamespace(classIri);
  const query = body.join("\n");
  const compacted = compactIris(query, namespace);
  return compacted === query ? query : `PREFIX : <${namespace}>\n${compacted}`;
}

const PROLOGUE_LINE = /^(?:PREFIX\s|#)/i;
const SELECT_WORD = /^SELECT\b/i;
const WHERE_OPEN = /\bWHERE\s*\{/i;
const CLOSES = /\}\s*$/;

/** Whether raw SPARQL is a full `SELECT … WHERE { … }`; PREFIX lines and comments may come first. A linear
 *  scan, not one pattern: a pattern with a repeated prologue backtracks exponentially when PREFIX declarations
 *  share a line. As before, a prologue line (PREFIX … or # …) may end in the SELECT itself. */
export function isFullSelect(text: string): boolean {
  let rest = text.trimStart();
  while (PROLOGUE_LINE.test(rest)) {
    const lineEnd = rest.indexOf("\n");
    const line = lineEnd < 0 ? rest : rest.slice(0, lineEnd);
    // As the old pattern read it: the prologue may run straight into SELECT (no word boundary before it).
    const select = line.search(/SELECT\b/i);
    if (select > 0) {
      rest = rest.slice(select);
      break;
    }
    if (lineEnd < 0) return false;
    rest = rest.slice(lineEnd + 1).trimStart();
  }
  if (!SELECT_WORD.test(rest)) return false;
  const body = rest.slice("SELECT".length);
  const where = WHERE_OPEN.exec(body);
  const close = CLOSES.exec(body);
  return !!where && !!close && close.index > where.index;
}

/** A stored tree written as a full SELECT, the raw form an existing segment opens with. */
export function rawSelect(tree: SparqlTree, patternText: string): string {
  const body = patternText
    .split("\n")
    .map((l) => `  ${l}`)
    .join("\n");
  return `SELECT ?${tree.memberVariable} WHERE {\n${body}\n}`;
}

/** A property of the ontology, as the builder's pickers need it. */
export interface PropertyInfo {
  uri: string;
  label: string;
  domain?: string;
  range?: string;
  kind: "object" | "datatype";
}

const NUMERIC_RANGE =
  /#(decimal|integer|double|float|int|long|short|byte|(non)?(Negative|Positive)Integer|negativeInteger|positiveInteger|unsigned\w+)$/;

/** What a property's values are: related items for an object property, numbers or text by its range. */
export function valueKindOf(
  p: Pick<PropertyInfo, "kind" | "range">,
): ValueKind {
  if (p.kind === "object") return "iri";
  return p.range && NUMERIC_RANGE.test(p.range) ? "number" : "text";
}

export interface PathChoice {
  path: string[];
  label: string;
  valueKind: ValueKind;
}

/** The paths a condition can compare: each property of the class, and each property of a class one
 *  relationship away ("App affinity › Score"). A class the ontology gives no properties offers them all. */
export function pathChoices(
  classIri: string,
  properties: PropertyInfo[],
): PathChoice[] {
  const of = (cls: string) => properties.filter((p) => p.domain === cls);
  const direct = of(classIri).length ? of(classIri) : properties;
  const choices: PathChoice[] = [];
  for (const p of direct) {
    choices.push({ path: [p.uri], label: p.label, valueKind: valueKindOf(p) });
    if (p.kind !== "object" || !p.range || p.range === classIri) continue;
    for (const q of of(p.range))
      choices.push({
        path: [p.uri, q.uri],
        label: `${p.label} › ${q.label}`,
        valueKind: valueKindOf(q),
      });
  }
  return choices;
}

const INEXACT_RANGES = new Set([`${XSD}double`, `${XSD}float`]);

/** The numeric properties of the class that `agg` can aggregate: every one for MIN and MAX, and for SUM and AVG
 *  those not held as a double or float, which the engine refuses to add (it can't add them exactly). */
export function measureChoices(
  classIri: string,
  properties: PropertyInfo[],
  agg?: Measure["agg"],
): PropertyInfo[] {
  const numeric = properties.filter(
    (p) => p.domain === classIri && valueKindOf(p) === "number",
  );
  return agg === "SUM" || agg === "AVG"
    ? numeric.filter((p) => !(p.range && INEXACT_RANGES.has(p.range)))
    : numeric;
}

/** A condition in words, for the view page: "App affinity › Score > ?minScore". */
export function conditionText(
  c: Condition,
  labelOf: (iri: string) => string,
): string {
  const path = conditionPath(c).map(labelOf).join(" › ");
  const value =
    c.value.kind === "parameter"
      ? `?${c.value.parameter.name}`
      : c.valueKind === "text"
        ? JSON.stringify(c.value.text)
        : c.valueKind === "iri"
          ? labelOf(c.value.text)
          : c.value.text;
  return `${path} ${c.comparator} ${value}`;
}
