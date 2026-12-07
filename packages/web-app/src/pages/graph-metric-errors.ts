// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** How the console shows a graph metric refusal.
 *
 *  The metric service's shared catalog owns every rule and its wording; a refusal's
 *  message starts with the document path it checked. This module only maps that path
 *  to the form field the console built it from (graph-metric-documents.ts), and names
 *  the field in the form's words. Pinned to the real route's answers in
 *  tests/unit/fixtures/graph-metric-create-errors.json. */

import { formatEnglishMessage, type AppMessage } from "../i18n/appMessages";
import type { AppTranslate } from "../i18n/LocaleProvider";

export class GraphMetricRefusal extends Error {
  constructor(
    readonly code: string,
    message: string,
  ) {
    super(message);
    this.name = "GraphMetricRefusal";
  }
}

/** A measured save refused after its first `saved` requests were imported (the member dataset gained its field). */
export class MeasuredSaveIncomplete extends Error {
  constructor(
    readonly saved: number,
    readonly cause: Error,
  ) {
    super(cause.message);
    this.name = "MeasuredSaveIncomplete";
  }
}

export type GraphMetricField =
  | "name"
  | "entityName"
  | "classIri"
  | "memberVariable"
  | "text"
  | "parameters"
  | `parameter:${string}`;

export interface FieldError {
  field: GraphMetricField | null;
  text: string;
}

const PATHS: Array<[RegExp, GraphMetricField, AppMessage]> = [
  [/^segment\.name /, "name", "Name"],
  [
    /^(dataset\.source\.graphClass|entity\.identity\.class) /,
    "classIri",
    "Member class IRI",
  ],
  [
    /^(dataset\.name|dataset\.primaryKey|field\.name|entity\.name) /,
    "entityName",
    "New entity name",
  ],
  [
    /^(variable|entity\.identity\.memberVariable|body\.sparql\.memberVariable) /,
    "memberVariable",
    "Member variable",
  ],
  [/^body\.sparql\.text /, "text", "SPARQL body"],
  [/^parameter\.name /, "parameters", "Parameter name"],
];

/** Refusals whose message is prose about one field, with no path in front. */
const PROSE: Record<string, [GraphMetricField, AppMessage]> = {
  unsupported_syntax: ["text", "SPARQL body"],
  unbound_variable: ["text", "SPARQL body"],
  disconnected_body: ["memberVariable", "Member variable"],
};

const PARAMETER_FIELDS: Record<string, AppMessage> = {
  default: "Default",
  minimum: "Minimum",
  maximum: "Maximum",
  operator: "Operator",
  entityClass: "Entity class IRI",
  allowedValues: "Allowed values",
};
const PARAMETER = /^(?:enum )?parameter ([A-Za-z_]\w*)(?:\.(\w+))? ([\s\S]*)$/;
const PARAMETER_MEMBER = new RegExp(
  `^([A-Za-z_]\\w*)\\.(${Object.keys(PARAMETER_FIELDS).join("|")}) ([\\s\\S]*)$`,
);

function parameterError(message: string, t: AppTranslate): FieldError | null {
  const match = PARAMETER.exec(message) ?? PARAMETER_MEMBER.exec(message);
  if (!match) return null;
  const [, name, member, diagnostic] = match;
  const own = member ? PARAMETER_FIELDS[member] : undefined;
  return {
    field: `parameter:${name}`,
    text: own
      ? t("Parameter {name} — {field}: {message}", {
          name,
          field: t(own),
          message: diagnostic,
        })
      : t("Parameter {name}: {message}", { name, message: diagnostic }),
  };
}

/** The form field a refusal belongs to, and its text in the form's words (no code, no document path). */
export function fieldError(
  code: string,
  message: string,
  t: AppTranslate = formatEnglishMessage,
): FieldError {
  for (const [path, field, label] of PATHS) {
    if (path.test(message))
      return {
        field,
        text: `${field === "parameters" ? `${t("Parameters")}: ` : ""}${t(label)} ${message.replace(path, "")}`,
      };
  }
  const parameter = parameterError(message, t);
  if (parameter) return parameter;
  const prose = PROSE[code];
  if (prose) return { field: prose[0], text: `${t(prose[1])}: ${message}` };
  return { field: null, text: message };
}
