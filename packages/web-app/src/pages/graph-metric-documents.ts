// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** The governed-model documents of a graph (SPARQL) metric, as the console creates it.
 *
 *  A graph metric is a governed segment with a SPARQL body on an RDF_IRI entity;
 *  the metric service's shared catalog checks every rule (ImportMetrics dryRun,
 *  then its commit). This module only shapes the form into the import
 *  body, pinned to tests/unit/fixtures/graph-segment-create-body.json. */

import {
  freshVariable,
  type ParameterDoc,
  type SparqlTree,
} from "./sparql-segment-builder";
import { isRecord } from "@utils/type-guards";
import type { ImportMetricsInput } from "@coa/control-plane-client";

export type GraphParameterType = "number" | "enum" | "entity";

export interface GraphParameterInput {
  name: string;
  type: GraphParameterType;
  minimum?: string;
  maximum?: string;
  default?: string;
  operator?: string;
  entityClass?: string;
  allowedValues?: string[];
}

export type GraphEntityInput =
  | { kind: "existing"; entityId: string; memberVariable: string }
  | { kind: "new"; name: string; classIri: string; memberVariable: string };

export interface GovernedDocument {
  kind: "dataset" | "entity" | "segment" | "metric";
  key: string;
  document: Record<string, unknown>;
}

export interface GovernedModelBody extends Required<
  Pick<ImportMetricsInput, "dataSourceId" | "replace">
> {
  documents: GovernedDocument[];
  loss: unknown[];
}

const PARAMETER_FIELDS = [
  "minimum",
  "maximum",
  "default",
  "operator",
  "entityClass",
] as const;

export function parameterDocument(
  p: GraphParameterInput,
): Record<string, unknown> {
  const out: Record<string, unknown> = { name: p.name, type: p.type };
  for (const field of PARAMETER_FIELDS) {
    const value = p[field]?.trim();
    if (value) out[field] = value;
  }
  if (p.allowedValues?.length) out.allowedValues = p.allowedValues;
  return out;
}

function entityDocuments(
  dataSourceId: string,
  entity: GraphEntityInput,
): GovernedDocument[] {
  if (entity.kind === "existing") return [];
  const dataset = `${entity.name}_members`;
  return [
    {
      kind: "dataset",
      key: dataset,
      document: {
        name: dataset,
        source: { dataSourceId, graphClass: entity.classIri },
        primaryKey: [entity.name],
        fields: [{ name: entity.name, datatype: "iri" }],
      },
    },
    {
      kind: "entity",
      key: entity.name,
      document: {
        name: entity.name,
        identity: {
          kind: "RDF_IRI",
          class: entity.classIri,
          memberVariable: entity.memberVariable,
        },
      },
    },
  ];
}

/** Python's str.isspace() set: the server trims and judges a description blank with str.strip(). */
const PY_SPACE =
  "\t\n\u000b\u000c\r\u001c-\u001f \u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000";
const PY_STRIP = new RegExp(`^[${PY_SPACE}]+|[${PY_SPACE}]+$`, "gu");

/** ``text.strip()`` as the server computes it (JS trim() differs on U+FEFF, U+001C-U+001F and U+0085). */
export function serverStrip(text: string): string {
  return text.replace(PY_STRIP, "");
}

export interface SegmentModelInput {
  dataSourceId: string;
  name: string;
  description?: string;
  entity: GraphEntityInput;
  parameters: Array<Record<string, unknown>>;
  /** The body: authoring text (`text`) or the stored tree (`pattern`, `filters`). */
  sparql: Record<string, unknown>;
}

function described(description: string | undefined) {
  const text = description === undefined ? undefined : serverStrip(description);
  return text ? { description: text } : {};
}

/** The import body of a new graph segment, with the dataset and entity documents of a new entity. */
export function segmentModelBody(input: SegmentModelInput): GovernedModelBody {
  const entityId =
    input.entity.kind === "existing"
      ? input.entity.entityId
      : input.entity.name;
  const segment: GovernedDocument = {
    kind: "segment",
    key: input.name,
    document: {
      name: input.name,
      ...described(input.description),
      scope: { entityId },
      parameters: input.parameters,
      absence: "no_row_or_edge",
      body: { sparql: input.sparql },
    },
  };
  return {
    dataSourceId: input.dataSourceId,
    documents: [...entityDocuments(input.dataSourceId, input.entity), segment],
    loss: [],
    replace: false,
  };
}

/** The stored segment document after an edit: the stored document with the form's description, parameters and
 *  body (its presets, absence and anything else the form does not show stay as stored). */
export function editedSegmentDocument(
  stored: Record<string, unknown>,
  edit: Pick<SegmentModelInput, "description" | "parameters" | "sparql">,
): Record<string, unknown> {
  const rest = { ...stored };
  delete rest.description;
  return {
    ...rest,
    ...described(edit.description),
    parameters: edit.parameters,
    body: { sparql: edit.sparql },
  };
}

/** The import body that replaces one stored segment (UpdateSegment through governed ImportMetrics, replace). */
export function segmentReplaceBody(
  dataSourceId: string,
  key: string,
  document: Record<string, unknown>,
): GovernedModelBody {
  return {
    dataSourceId,
    documents: [{ kind: "segment", key, document }],
    loss: [],
    replace: true,
  };
}

export interface MeasuredMetricInput extends SegmentModelInput {
  /** The member property aggregated: its predicate, and its range (an XSD datatype) for the field's datatype. */
  measure: {
    agg: "SUM" | "AVG" | "MIN" | "MAX";
    property: string;
    range?: string;
  };
}

const XSD = "http://www.w3.org/2001/XMLSchema#";
const DOUBLE_RANGES = new Set([`${XSD}double`, `${XSD}float`]);
/** XML Schema's integer types (the built-in types derived from xsd:integer). */
const INTEGER_RANGES = new Set(
  [
    "integer",
    "nonPositiveInteger",
    "negativeInteger",
    "nonNegativeInteger",
    "positiveInteger",
    "long",
    "int",
    "short",
    "byte",
    "unsignedLong",
    "unsignedInt",
    "unsignedShort",
    "unsignedByte",
  ].map((t) => XSD + t),
);

/** A field's datatype for a numeric range: integers stay integers, floating point is double, the rest decimal. */
function fieldDatatype(range: string | undefined): string {
  if (range && DOUBLE_RANGES.has(range)) return "double";
  if (range && INTEGER_RANGES.has(range)) return "integer";
  return "decimal";
}

interface FieldDoc {
  name: string;
  expr?: { predicate?: string };
}

/** A stored document member as an object, or undefined when it is not one. */
export const objectOf = (
  value: unknown,
): Record<string, unknown> | undefined => (isRecord(value) ? value : undefined);

export const textOf = (value: unknown): string | undefined =>
  typeof value === "string" ? value : undefined;

/** A stored segment document as the console reads it: the fields it shows that hold what they should. */
export interface SegmentDoc {
  name?: string;
  description?: string;
  absence?: string;
  /** Those it can read; none when they are not a list. */
  parameters: ParameterDoc[];
  /** Each preset's text values. */
  presets: Record<string, Record<string, string>>;
  /** Its SPARQL tree when the body holds one of the stored shape. */
  body?: { sparql: SparqlTree };
}

const isSparqlTree = (value: unknown): value is SparqlTree => {
  const tree = objectOf(value);
  return (
    !!tree &&
    typeof tree.memberVariable === "string" &&
    Array.isArray(tree.pattern)
  );
};

const isParameterDoc = (value: unknown): value is ParameterDoc =>
  typeof objectOf(value)?.name === "string";

const textValues = (value: unknown): Record<string, string> =>
  Object.fromEntries(
    Object.entries(objectOf(value) ?? {}).flatMap(([k, v]) =>
      typeof v === "string" ? [[k, v]] : [],
    ),
  );

/** A stored segment document as the console reads it; undefined when it is not an object. */
export function segmentDocOf(document: unknown): SegmentDoc | undefined {
  const doc = objectOf(document);
  if (!doc) return undefined;
  const sparql = objectOf(doc.body)?.sparql;
  return {
    name: textOf(doc.name),
    description: textOf(doc.description),
    absence: textOf(doc.absence),
    parameters: Array.isArray(doc.parameters)
      ? doc.parameters.filter(isParameterDoc)
      : [],
    presets: Object.fromEntries(
      Object.entries(objectOf(doc.presets) ?? {}).map(([k, v]) => [
        k,
        textValues(v),
      ]),
    ),
    body: isSparqlTree(sparql) ? { sparql } : undefined,
  };
}

/** A stored field the console can read: an object with a text name, and its expression's predicate when it has one. */
function fieldOf(value: unknown): FieldDoc | undefined {
  const field = objectOf(value);
  const name = textOf(field?.name);
  if (name === undefined) return undefined;
  const predicate = textOf(objectOf(field?.expr)?.predicate);
  return { name, ...(predicate === undefined ? {} : { expr: { predicate } }) };
}

const segmentKeyOf = (name: string) => `${name}_segment`;

/** Whether saving `name` as a measured metric would meet a stored metric or segment of its names, so the console
 *  refuses it before sending (the server refuses it too, as duplicate_name). */
export function measuredNameTaken(
  name: string,
  stored: GovernedDocument[],
): boolean {
  const segment = segmentKeyOf(name);
  return stored.some(
    (d) =>
      (d.kind === "metric" && (d.key === name || d.document.name === name)) ||
      (d.kind === "segment" &&
        (d.key === segment || d.document.name === segment)),
  );
}

/** Whether a new entity's name is taken: by an entity of that name or key, or by its dataset `<name>_members`. */
export function entityNameTaken(
  name: string,
  stored: GovernedDocument[],
): boolean {
  return stored.some(
    (d) =>
      (d.kind === "entity" && (d.key === name || d.document.name === name)) ||
      (d.kind === "dataset" && d.key === `${name}_members`),
  );
}

/** The requests that save SUM, AVG, MIN or MAX of a member property, in order, and the field
 *  the first adds when it widens a dataset. The documents are the segment selecting the members, the member dataset
 *  declaring the property as a field, and the governed metric aggregating that field, filtered by the segment.
 *
 *  Replace removes and recreates every existing record it names, except a dataset that only gains fields, which the
 *  server updates in place. So a stored member dataset that lacks the field is sent first and alone under replace,
 *  and everything else is created without it: a segment or metric of the same key or name, saved by anyone since the
 *  namespace was read, is refused as duplicate_name, never overwritten. Pinned to graph-measure-save-body.json. */
export function measuredMetricRequests(
  input: MeasuredMetricInput,
  stored: GovernedDocument[],
): {
  requests: GovernedModelBody[];
  widened?: { dataset: string; field: string };
} {
  const segmentKey = segmentKeyOf(input.name);
  const base = segmentModelBody({ ...input, name: segmentKey });
  const created = base.documents.find((d) => d.kind === "dataset");
  const kept =
    input.entity.kind === "existing"
      ? memberDataset(input.entity.entityId, stored)
      : undefined;
  const dataset = (created ?? kept)!;
  // Every stored field is sent back as stored; only the readable ones are matched and named against.
  const fields: unknown[] = Array.isArray(dataset.document.fields)
    ? dataset.document.fields
    : [];
  const readable = fields
    .map(fieldOf)
    .filter((f): f is FieldDoc => f !== undefined);
  const existing = readable.find(
    (f) => f.expr?.predicate === input.measure.property,
  );
  const field =
    existing?.name ??
    freshVariable(input.measure.property, new Set(readable.map((f) => f.name)));
  const withField: GovernedDocument = {
    ...dataset,
    document: {
      ...dataset.document,
      fields: [
        ...fields,
        {
          name: field,
          datatype: fieldDatatype(input.measure.range),
          expr: { predicate: input.measure.property },
        },
      ],
    },
  };
  const metric: GovernedDocument = {
    kind: "metric",
    key: input.name,
    document: {
      name: input.name,
      ...described(input.description),
      dataset: dataset.key,
      measure: { agg: input.measure.agg, field: `${dataset.key}.${field}` },
      scale: MEASURE_SCALE,
      filters: [{ segment: segmentKey }],
    },
  };
  const others = base.documents.filter((d) => d !== created);
  const create = (documents: GovernedDocument[]): GovernedModelBody => ({
    ...base,
    documents,
    replace: false,
  });
  if (existing) return { requests: [create([...others, metric])] };
  if (created) return { requests: [create([withField, ...others, metric])] };
  return {
    requests: [
      { ...base, documents: [withField], replace: true },
      create([...others, metric]),
    ],
    widened: { dataset: dataset.key, field },
  };
}

/** The scale a measured graph metric answers at (AVG needs one declared); the form has no control for it. */
export const MEASURE_SCALE = 2;

/** An entity with no member dataset the console can add a field to: none it can read (the export leaves out an
 *  unreadable record), or several declaring its class with none named `<entity>_members`. */
export class MemberDatasetError extends Error {
  /** noClass: the stored entity names no class, so no dataset can be its member dataset. */
  constructor(
    readonly entity: string,
    readonly reason: "noClass" | "noDataset" = "noDataset",
  ) {
    super(
      reason === "noClass"
        ? `${entity} has no class`
        : `${entity} has no one readable member dataset`,
    );
    this.name = "MemberDatasetError";
  }
}

/** A stored entity's member dataset: the dataset declaring the entity's class, `<entity>_members` when several do
 *  (the name the console gives it). */
function memberDataset(
  entityId: string,
  stored: GovernedDocument[],
): GovernedDocument {
  const entity = storedEntity(entityId, stored);
  if (!entity.classIri) throw new MemberDatasetError(entity.name, "noClass");
  const members = stored.filter(
    (d) =>
      d.kind === "dataset" &&
      textOf(objectOf(d.document.source)?.graphClass) === entity.classIri,
  );
  const dataset =
    members.length === 1
      ? members[0]
      : members.find((d) => d.key === `${entity.name}_members`);
  if (!dataset) throw new MemberDatasetError(entity.name);
  return dataset;
}

function storedEntity(entityId: string, stored: GovernedDocument[]) {
  const doc = stored.find(
    (d) => d.kind === "entity" && d.key === entityId,
  )?.document;
  return {
    name: String(doc?.name ?? entityId),
    classIri: textOf(objectOf(doc?.identity)?.class) ?? "",
  };
}
