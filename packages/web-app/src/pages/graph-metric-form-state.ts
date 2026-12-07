// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import type { StoredGraphMetric } from "../api-hooks/use-graph-definitions";
import {
  editedSegmentDocument,
  objectOf,
  parameterDocument,
  segmentModelBody,
  textOf,
  type GovernedDocument,
  type GraphParameterInput,
} from "./graph-metric-documents";
import { localName, type ParameterDoc } from "./sparql-segment-builder";

const EDITABLE_PARAMETER_KEYS = new Set([
  "name",
  "type",
  "minimum",
  "maximum",
  "default",
  "operator",
  "entityClass",
  "allowedValues",
]);

export const parameterInput = (p: ParameterDoc): GraphParameterInput => ({
  name: p.name,
  type: p.type,
  minimum: p.minimum,
  maximum: p.maximum,
  default: p.default,
  operator: p.operator,
  entityClass: p.entityClass,
  allowedValues: p.allowedValues,
});

/** A raw-mode parameter row as a document, keeping what the row does not show (operatorOverride) as stored. */
export function rawParameter(
  row: GraphParameterInput,
  stored: ParameterDoc[],
): Record<string, unknown> {
  const kept = Object.entries(
    stored.find((p) => p.name === row.name.trim()) ?? {},
  ).filter(([k]) => !EDITABLE_PARAMETER_KEYS.has(k));
  return { ...parameterDocument(row), ...Object.fromEntries(kept) };
}

/** The entity a class's members belong to: the stored one for that class, or a new one. */
export function entityDocs(documents: GovernedDocument[]) {
  return documents
    .filter((d) => d.kind === "entity")
    .map((d) => {
      const identity = objectOf(d.document.identity);
      return {
        key: d.key,
        classIri: textOf(identity?.class) ?? "",
        memberVariable: textOf(identity?.memberVariable) ?? "member",
        graph: textOf(identity?.kind) === "RDF_IRI",
      };
    })
    .filter((e) => e.graph);
}

/** A new metric from a pasted segment keeps the pasted document's other fields (presets, governance), with the
 *  form's name, entity, description, parameters and body (every field round-trips). */
export function withPrefill(
  body: ReturnType<typeof segmentModelBody>,
  prefill: StoredGraphMetric | undefined,
  description: string,
  edit: Pick<
    Parameters<typeof editedSegmentDocument>[1],
    "parameters" | "sparql"
  >,
): ReturnType<typeof segmentModelBody> {
  if (!prefill) return body;
  return {
    ...body,
    documents: body.documents.map((d) =>
      d.kind !== "segment"
        ? d
        : {
            ...d,
            document: {
              ...editedSegmentDocument(prefill.segment.document, {
                description,
                ...edit,
              }),
              name: d.document.name,
              scope: d.document.scope,
            },
          },
    ),
  };
}

export const snakeName = (iri: string) =>
  localName(iri)
    .replace(/([a-z0-9])([A-Z])/g, "$1_$2")
    .replace(/\W/g, "_")
    .toLowerCase();
