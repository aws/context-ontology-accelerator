// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** "Import or paste a definition" on the Create metric page (E6): what a pasted JSON text holds.
 *
 *  A metric record (the CreateMetric body, alone or as the one record of a metric-record file) fills the SQL form
 *  field for field, so saving it unchanged sends the same record. A COA-native segment (an entry, or the one
 *  segment of a COA-native file) fills the graph form. An Ossie metric (alone, or the one metric of an Ossie
 *  file) fills the SQL Aggregation fields from its measure; its Ossie-only fields are not kept. A parameterized
 *  metric in COA's own Ossie export fills the form as the record it carries. */

import {
  Parser,
  Scalar,
  isAlias,
  isNode,
  isPair,
  isScalar,
  isSeq,
  parseDocument,
  visit,
  type Document,
} from "yaml";
import type { GovernedDocument } from "./graph-metric-documents";
import { isOneOf, isRecord } from "@utils/type-guards";
import {
  COA_NATIVE_FORMAT,
  isOssieVersion,
} from "../api-hooks/use-interchange";
import type { FragmentSpec } from "../api-hooks/use-metrics";
import type { AppMessage, AppMessageValues } from "../i18n/appMessages";

/** The CreateMetric body's keys; the form's fields are named after them (E7). */
export const RECORD_KEYS = [
  "name",
  "description",
  "dataSourceId",
  "sourceTable",
  "expression",
  "fragment",
  "defaultTimeGrain",
  "unit",
  "returnType",
  "label",
  "aiContext",
  "ontologyConcepts",
] as const;

export type MetricRecord = Partial<
  Record<(typeof RECORD_KEYS)[number], unknown>
> & { name: string };

export interface OssieMeasure {
  name: string;
  description?: string;
  table: string;
  aggregate: "SUM" | "COUNT" | "AVG" | "MIN" | "MAX" | "COUNT_DISTINCT";
  column: string;
  dataSourceId?: string;
}

export type PastedDefinition =
  | { kind: "record"; record: MetricRecord }
  | { kind: "segment"; segment: GovernedDocument; entity?: GovernedDocument }
  | { kind: "ossie"; measure: OssieMeasure }
  | { kind: "error"; message: AppMessage; values?: AppMessageValues };

const fail = (
  message: AppMessage,
  values?: AppMessageValues,
): PastedDefinition => ({
  kind: "error",
  message,
  ...(values ? { values } : {}),
});

const RECORD_FILE = "coa-metric-records";
const MEASURE =
  /^(COUNT\(\s*DISTINCT\s+|SUM\(|COUNT\(|AVG\(|MIN\(|MAX\()\s*("[A-Za-z_]\w*"|[A-Za-z_]\w*)\.("[A-Za-z_]\w*"|[A-Za-z_]\w*)\s*\)$/i;

/** The one item of a file's list, or why there is not exactly one. */
const one = <T>(items: unknown): T | PastedDefinition => {
  if (!Array.isArray(items) || items.length === 0)
    return fail("The file holds no metric.");
  if (items.length > 1)
    return fail(
      "The file holds {count} metrics; paste one, or import the file instead.",
      { count: items.length },
    );
  return items[0] as T;
};
const isFailure = (v: unknown): v is PastedDefinition =>
  isRecord(v) && v.kind === "error";
const DOCUMENT_KINDS: readonly string[] = [
  "dataset",
  "entity",
  "segment",
  "metric",
] satisfies GovernedDocument["kind"][];
const isGovernedDocument = (v: unknown): v is GovernedDocument =>
  isRecord(v) &&
  typeof v.kind === "string" &&
  DOCUMENT_KINDS.includes(v.kind) &&
  typeof v.key === "string" &&
  isRecord(v.document);
const OSSIE_AGGREGATES: readonly OssieMeasure["aggregate"][] = [
  "SUM",
  "COUNT",
  "AVG",
  "MIN",
  "MAX",
  "COUNT_DISTINCT",
];

function record(value: unknown): PastedDefinition {
  if (!isRecord(value) || typeof value.name !== "string")
    return fail("A metric record needs a name.");
  if (!("expression" in value) && !("fragment" in value))
    return fail("A metric record needs an expression or a fragment.");
  const unknown = Object.keys(value).filter(
    (k) => !(RECORD_KEYS as readonly string[]).includes(k),
  );
  if (unknown.length)
    return fail("A metric record has no field {fields}.", {
      fields: unknown.join(", "),
    });
  return { kind: "record", record: { ...value, name: value.name } };
}

function coaExtension(value: unknown): Record<string, unknown> {
  const ext = Array.isArray(value)
    ? value.find((e) => isRecord(e) && e.vendor_name === "COA")
    : undefined;
  try {
    const data: unknown =
      isRecord(ext) && typeof ext.data === "string" ? JSON.parse(ext.data) : {};
    return isRecord(data) ? data : {};
  } catch {
    return {};
  }
}

/** The parameterized metric COA's own Ossie export carries for ``name``, read back as its record. Its Ossie measure
 *  is only the member count a plain Ossie reader sees, so filling the form from it would drop every filter. The
 *  export is portable: its data source is the exporting namespace's, so the user picks one here (a plain Ossie
 *  measure's source is kept only when it is one of this namespace's). */
function fragmentRecord(name: string, entry: unknown): PastedDefinition {
  let parsed: unknown;
  try {
    parsed = typeof entry === "string" ? JSON.parse(entry) : entry;
  } catch {
    parsed = undefined;
  }
  if (!isRecord(parsed) || !isRecord(parsed.fragment))
    return fail(
      "The Ossie metric {name} carries a parameterized metric the console cannot read. Use Import instead.",
      { name },
    );
  const portable: Record<string, unknown> = { ...parsed, name };
  delete portable.dataSourceId;
  return record(portable);
}

function sourceColumn(dataset: unknown, fieldName: string): string | undefined {
  if (!isRecord(dataset) || !Array.isArray(dataset.fields)) return fieldName;
  const field = dataset.fields.find((f) => isRecord(f) && f.name === fieldName);
  if (!field) return fieldName;
  const dialects = isRecord(field.expression)
    ? field.expression.dialects
    : undefined;
  if (!Array.isArray(dialects)) return undefined;
  const selected =
    dialects.find((d) => isRecord(d) && d.dialect === "ANSI_SQL") ??
    dialects[0];
  if (!isRecord(selected) || typeof selected.expression !== "string")
    return undefined;
  const match = /^(["`]?)([A-Za-z_]\w*)\1$/.exec(selected.expression.trim());
  return match?.[2];
}

function ossie(metric: unknown, datasets: unknown): PastedDefinition {
  if (!isRecord(metric) || typeof metric.name !== "string")
    return fail("An Ossie metric needs a name.");
  const own = coaExtension(metric.custom_extensions);
  if ("fragmentMetric" in own)
    return fragmentRecord(metric.name, own.fragmentMetric);
  const dialects = isRecord(metric.expression)
    ? metric.expression.dialects
    : undefined;
  const text =
    Array.isArray(dialects) && isRecord(dialects[0])
      ? String(dialects[0].expression ?? "")
      : "";
  const notOneAggregate = () =>
    fail(
      "The Ossie metric's measure {measure} is not one aggregate of one field, so it cannot fill the form.",
      { measure: JSON.stringify(text) },
    );
  const m = MEASURE.exec(text.trim());
  if (!m) return notOneAggregate();
  const [, head, datasetToken, fieldToken] = m;
  const dataset = datasetToken.replaceAll('"', "");
  const fieldName = fieldToken.replaceAll('"', "");
  const upper = head.toUpperCase().replace(/\s+/g, "");
  const aggregate = upper.startsWith("COUNT(DISTINCT")
    ? "COUNT_DISTINCT"
    : upper.slice(0, -1);
  if (!isOneOf(OSSIE_AGGREGATES, aggregate)) return notOneAggregate();
  const ds = Array.isArray(datasets)
    ? datasets.find((d) => isRecord(d) && d.name === dataset)
    : undefined;
  const column = sourceColumn(ds, fieldName);
  if (column === undefined)
    return fail(
      "The Ossie field {field} does not read a single source column, so it cannot fill the form.",
      { field: `${dataset}.${fieldName}` },
    );
  const source = isRecord(ds) && typeof ds.source === "string" ? ds.source : "";
  const ext = isRecord(ds) ? coaExtension(ds.custom_extensions) : {};
  return {
    kind: "ossie",
    measure: {
      name: metric.name,
      ...(typeof metric.description === "string"
        ? { description: metric.description }
        : {}),
      table: source ? (source.split(".").pop() ?? source) : dataset,
      aggregate,
      column,
      ...(typeof ext.dataSourceId === "string"
        ? { dataSourceId: ext.dataSourceId }
        : {}),
    },
  };
}

function coaNative(documents: unknown): PastedDefinition {
  const docs = Array.isArray(documents)
    ? documents.filter(isGovernedDocument)
    : [];
  const segment = one<GovernedDocument>(
    docs.filter((d) => d.kind === "segment"),
  );
  if (isFailure(segment)) return segment;
  const scope = segment.document.scope;
  const entityId = isRecord(scope) ? scope.entityId : undefined;
  const entity = docs.find((d) => d.kind === "entity" && d.key === entityId);
  return { kind: "segment", segment, ...(entity ? { entity } : {}) };
}

/** PyYAML's YAML 1.1 implicit types (resolver.py: bool, float, int, merge, null, timestamp, value), by which the
 *  server's loader reads a plain scalar. A plain scalar none of them matches is text to the server, whatever the
 *  YAML 1.1 spec makes of it: a zip code 02139, 1e3 (a float needs a dot and a signed exponent), y. */
const PYYAML_IMPLICIT = [
  /^(?:yes|Yes|YES|no|No|NO|true|True|TRUE|false|False|FALSE|on|On|ON|off|Off|OFF)$/,
  /^(?:[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+][0-9]+)?|\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$/,
  /^(?:[-+]?0b[0-1_]+|[-+]?0[0-7_]+|[-+]?(?:0|[1-9][0-9_]*)|[-+]?0x[0-9a-fA-F_]+|[-+]?[1-9][0-9_]*(?::[0-5]?[0-9])+)$/,
  /^(?:<<)$/,
  /^(?:~|null|Null|NULL|)$/,
  /^(?:[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]|[0-9][0-9][0-9][0-9]-[0-9][0-9]?-[0-9][0-9]?(?:[Tt]|[ \t]+)[0-9][0-9]?:[0-9][0-9]:[0-9][0-9](?:\.[0-9]*)?(?:[ \t]*(?:Z|[-+][0-9][0-9]?(?::[0-9][0-9])?))?)$/,
  /^(?:=)$/,
];

/** A decimal numeral as its significant digits and exponent, so "0.80", "8e-1" and the double 0.8 compare equal;
 *  null for anything else (0x1F, 1:30). */
function decimalKey(text: string): string | null {
  const m = /^([-+]?)(\d*)(?:\.(\d*))?(?:[eE]([-+]?\d+))?$/.exec(text);
  if (!m || (!m[2] && !m[3])) return null;
  const fraction = m[3] ?? "";
  const digits = (m[2] + fraction).replace(/^0+/, "");
  if (!digits) return "0";
  const significant = digits.replace(/0+$/, "");
  const exponent =
    Number(m[4] ?? 0) - fraction.length + (digits.length - significant.length);
  return `${m[1] === "-" ? "-" : ""}${significant}e${exponent}`;
}

const INF_OR_NAN = /^(?:[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$/;
// A YAML 1.1 octal (010), hex, binary or sexagesimal (1:30, 1:30.5) number: an integer is exact while it is safe.
const NON_DECIMAL = /^[-+]?(?:0[0-7]+|0[xXbB].*|.*:.*)$/;

/** Why a number read from `source` at `field` can't be kept: not finite, or not what a double holds exactly (the
 *  server keeps big integers and exact decimals; the console would round them). A decimal numeral is exact when
 *  the double reads back as the decimal written: 1e20 and 9007199254740994 are, 9007199254740993 is not. */
function numberRefusal(
  value: number,
  source: string | undefined,
  field: string,
): PastedDefinition | null {
  const written = (source ?? String(value)).replace(/_/g, "");
  if (!Number.isFinite(value) && INF_OR_NAN.test(written))
    return fail("{field} holds {number}, which is not a finite number.", {
      field,
      number: written,
    });
  const exact = NON_DECIMAL.test(written)
    ? Number.isInteger(value)
      ? Number.isSafeInteger(value)
      : Number.isFinite(value)
    : Number.isFinite(value) &&
      decimalKey(written) !== null &&
      decimalKey(written) === decimalKey(String(value));
  return exact
    ? null
    : fail(
        "{field} holds the number {number}, which the console can't keep exactly.",
        { field, number: written },
      );
}

const TIMESTAMP =
  /^(\d{4})-(\d{1,2})-(\d{1,2})(?:(?:[Tt]| +)(\d{1,2}):(\d{2}):(\d{2})(?:\.\d*)?(?: *(?:Z|[-+]\d{1,2}(?::\d{2})?))?)?$/;

/** Whether a YAML timestamp is a real date and time, as PyYAML's constructor requires (2002-02-30 is not; a tab
 *  before the time is not YAML to it). */
function realTimestamp(source: string): boolean {
  const m = TIMESTAMP.exec(source);
  if (!m) return false;
  const [year, month, day] = [m[1], m[2], m[3]].map(Number);
  const date = new Date(Date.UTC(year, month - 1, day));
  const dateIsReal =
    date.getUTCFullYear() === year &&
    date.getUTCMonth() === month - 1 &&
    date.getUTCDate() === day;
  const [hour, minute, second] = [m[4], m[5], m[6]].map((x) => Number(x ?? 0));
  return dateIsReal && hour < 24 && minute < 60 && second < 60;
}

/** A node's place in the definition, as a field path: name, expression.dialects[0].expression. */
function fieldPath(path: readonly unknown[], node: unknown): string {
  const parts: string[] = [];
  [...path, node].forEach((item, i, all) => {
    if (isPair(item))
      parts.push(
        `.${isScalar(item.key) ? String(item.key.source ?? item.key.value) : String(item.key)}`,
      );
    else if (isSeq(item))
      parts.push(`[${item.items.indexOf(all[i + 1] as never)}]`);
  });
  return parts.join("").replace(/^\./, "") || "the definition";
}

/** A key as the server's dict compares it: Python's True == 1 == 1.0, and text is text. */
function keyIdentity(key: unknown): string {
  const k = isScalar(key) ? key.value : key;
  if (k === null || k === undefined) return "null";
  if (typeof k === "boolean" || typeof k === "number") return `n:${Number(k)}`;
  if (typeof k === "string") return `s:${k}`;
  if (k instanceof Date) return `d:${k.getTime()}`;
  return `o:${JSON.stringify(k)}`;
}

/** A key's name in the JS object the console fills the form from (yaml's toJS): text, whatever its type. */
function printedKey(key: unknown): string {
  const k = isScalar(key) ? key.value : key;
  if (k === null || k === undefined) return "";
  return typeof k === "object" ? String(key) : String(k);
}

/** The first key a mapping gives twice once its keys are typed as the server types them, or that prints as the
 *  name of an earlier key (1 and '1', true and 'true', ~ and ''): the server keeps those apart, but a JS object would
 *  merge them. By field. */
function repeatedKey(doc: Document): PastedDefinition | null {
  let refused: PastedDefinition | null = null;
  visit(doc, {
    Map(_key, map, path) {
      const seen = new Set<string>();
      const printed = new Set<string>();
      for (const pair of map.items) {
        const identity = keyIdentity(pair.key);
        const name = printedKey(pair.key);
        const field = () => fieldPath([...path, map], pair);
        if (seen.has(identity)) {
          refused = fail(
            "{field} is given twice; a key may appear only once.",
            { field: field() },
          );
          return visit.BREAK;
        }
        if (printed.has(name)) {
          refused = fail(
            "{field} reads as the same key as another key here; rename one of them.",
            { field: field() },
          );
          return visit.BREAK;
        }
        seen.add(identity);
        printed.add(name);
      }
      return undefined;
    },
  });
  return refused;
}

const YAML_DIRECTIVE = /^%YAML[ \t]+(\S+)/;
const YAML_1_2 = /^%YAML[ \t]+1\.2(?=[ \t#]|$)/;

/** The text as the server's loader (PyYAML) reads its %YAML directive: a document under any %YAML 1.x is read by
 *  YAML 1.1's rules, so "%YAML 1.2", which yaml reads by 1.2's (010 is 10, yes is text), is written over in place as
 *  1.1; another major version, or the directive given twice, is refused, as the server refuses it. */
function readAsYaml11(text: string): string | PastedDefinition {
  let read = text;
  let given = false;
  for (const token of new Parser().parse(text)) {
    if (token.type !== "directive") continue;
    const version = YAML_DIRECTIVE.exec(token.source)?.[1];
    if (version === undefined) continue;
    if (given)
      return fail(
        "The definition gives the %YAML directive twice; give it once.",
      );
    given = true;
    if (!/^1\./.test(version))
      return fail(
        "The definition's %YAML {version} directive names a YAML version the server can't read; use 1.1, or leave the line out.",
        { version },
      );
    if (YAML_1_2.test(token.source))
      read =
        read.slice(0, token.offset) +
        token.source.replace("1.2", "1.1") +
        read.slice(token.offset + token.source.length);
  }
  return read;
}

/** YAML read as strictly as the server's loader (ossie.load's _StrictLoader): YAML 1.1 types as PyYAML resolves
 *  them, one document, no key given twice once typed, no anchor, alias or tag (the non-specific "!" too, which the
 *  two sides type differently), no invalid date, and no number the console can't keep. Each refusal names its
 *  field. */
function loadYaml(text: string): { value: unknown } | PastedDefinition {
  const read = readAsYaml11(text);
  if (typeof read !== "string") return read;
  const doc = parseDocument(read, {
    version: "1.1",
    uniqueKeys: false,
    merge: false,
    prettyErrors: false,
  });
  let refused: PastedDefinition | null = null;
  visit(doc, (_key, node, path) => {
    const field = () => fieldPath(path, node);
    // yaml applies a YAML 1.1 merge key even with merge: false; the server's loader refuses the record it makes.
    if (
      isPair(node) &&
      isScalar(node.key) &&
      node.key.type === Scalar.PLAIN &&
      node.key.source === "<<"
    ) {
      refused = fail(
        "{field} uses a merge key (<<), which a YAML definition may not.",
        { field: field() },
      );
      return visit.BREAK;
    }
    if (isAlias(node) || (isNode(node) && node.anchor)) {
      refused = fail(
        "{field} uses an anchor or alias, which a YAML definition may not.",
        { field: field() },
      );
      return visit.BREAK;
    }
    if (isNode(node) && node.tag) {
      refused = fail(
        "{field} has a tag, which a YAML definition may not use.",
        {
          field: field(),
        },
      );
      return visit.BREAK;
    }
    if (!(node instanceof Scalar) || node.type !== Scalar.PLAIN)
      return undefined;
    const source = node.source;
    if (typeof source !== "string") return undefined;
    if (
      typeof node.value !== "string" &&
      !PYYAML_IMPLICIT.some((r) => r.test(source))
    )
      node.value = source;
    else if (node.value instanceof Date && !realTimestamp(source)) {
      refused = fail("{field} holds {text}, which is not a valid date.", {
        field: field(),
        text: source,
      });
      return visit.BREAK;
    } else if (typeof node.value === "number") {
      if (Object.is(node.value, -0) && Number.isInteger(node.value))
        node.value = 0;
      refused = numberRefusal(node.value, source, field());
      if (refused) return visit.BREAK;
    }
    return undefined;
  });
  const refusal = refused ?? repeatedKey(doc);
  if (refusal) return refusal;
  if (doc.errors.length)
    return fail("The definition is not valid YAML: {reason}", {
      reason: doc.errors[0].message,
    });
  try {
    return { value: doc.toJS() };
  } catch (err) {
    return fail("The definition is not valid YAML: {reason}", {
      reason: err instanceof Error ? err.message : String(err),
    });
  }
}

/** Why JSON text the server would refuse, or the console would round, can't fill the form: a key given twice (the
 *  server refuses it), or a number no double holds exactly. JSON is YAML 1.2, so its JSON schema reads the text
 *  again with each key and number as written. */
function jsonRefusal(text: string): PastedDefinition | null {
  const doc = parseDocument(text, {
    version: "1.2",
    schema: "json",
    uniqueKeys: false,
    prettyErrors: false,
  });
  let refused: PastedDefinition | null = null;
  visit(doc, {
    Scalar(_key, node, path) {
      if (typeof node.value !== "number") return undefined;
      refused = numberRefusal(node.value, node.source, fieldPath(path, node));
      return refused ? visit.BREAK : undefined;
    },
  });
  return refused ?? repeatedKey(doc);
}

/** The pasted text as data: JSON when it starts with "{", as the server decides, and YAML otherwise. */
function load(text: string): { value: unknown } | PastedDefinition {
  if (!text.trimStart().startsWith("{")) return loadYaml(text);
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch (err) {
    return fail("The definition is not valid JSON: {reason}", {
      reason: err instanceof Error ? err.message : String(err),
    });
  }
  return jsonRefusal(text) ?? { value };
}

/** The metric fields the form loads, as a stored metric or a pasted record gives them. */
export interface LoadableMetric {
  name?: string;
  description?: string;
  dataSourceId?: string;
  sourceTable?: string;
  defaultTimeGrain?: string;
  unit?: string;
  returnType?: string;
  label?: string;
  fragment?: FragmentSpec;
  expression?: {
    dialects?: ReadonlyArray<{ dialect?: string; expression?: string }>;
  };
  aiContext?: {
    synonyms?: readonly string[];
    instructions?: string;
    examples?: readonly string[];
  };
  ontologyConcepts?: readonly string[];
}

const textOf = (v: unknown): string | undefined =>
  typeof v === "string" ? v : undefined;
const textsOf = (v: unknown): string[] =>
  Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : [];
const isFragmentSpec = (v: unknown): v is FragmentSpec =>
  isRecord(v) && typeof v.memberKey === "string";

/** A pasted record's fields as the form loads them; a field of the wrong type loads as empty (the server
 *  checks the whole record again on save). */
export function loadableRecord(record: MetricRecord): LoadableMetric {
  const expression = isRecord(record.expression) ? record.expression : {};
  const ai = isRecord(record.aiContext) ? record.aiContext : undefined;
  return {
    name: record.name,
    description: textOf(record.description),
    dataSourceId: textOf(record.dataSourceId),
    sourceTable: textOf(record.sourceTable),
    defaultTimeGrain: textOf(record.defaultTimeGrain),
    unit: textOf(record.unit),
    returnType: textOf(record.returnType),
    label: textOf(record.label),
    fragment: isFragmentSpec(record.fragment) ? record.fragment : undefined,
    expression: {
      dialects: (Array.isArray(expression.dialects) ? expression.dialects : [])
        .filter(isRecord)
        .map((d) => ({
          dialect: textOf(d.dialect),
          expression: textOf(d.expression),
        })),
    },
    ...(ai && {
      aiContext: {
        synonyms: textsOf(ai.synonyms),
        instructions: textOf(ai.instructions),
        examples: textsOf(ai.examples),
      },
    }),
    ontologyConcepts: textsOf(record.ontologyConcepts),
  };
}

/** What a pasted definition holds (JSON or YAML), or why it cannot fill the form. */
export function readDefinition(text: string): PastedDefinition {
  const loaded = load(text);
  if (isFailure(loaded)) return loaded;
  const value = (loaded as { value: unknown }).value;
  if (!isRecord(value)) return fail("A definition is one object (a mapping).");
  if (value.format === RECORD_FILE) {
    const r = one<unknown>(value.metrics);
    return isFailure(r) ? r : record(r);
  }
  if (value.format === COA_NATIVE_FORMAT) return coaNative(value.documents);
  if (value.kind === "segment" && isRecord(value.document))
    return coaNative([value]);
  if (isOssieVersion(value.version)) {
    const m = one<unknown>(value.metrics);
    return isFailure(m) ? m : ossie(m, value.datasets);
  }
  if (
    isRecord(value.expression) &&
    !("sourceTable" in value) &&
    !("dataSourceId" in value) &&
    Array.isArray(value.custom_extensions)
  )
    return ossie(value, undefined);
  return record(value);
}
