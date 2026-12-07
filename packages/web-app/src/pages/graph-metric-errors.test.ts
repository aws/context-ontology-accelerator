// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import contract from "@test-fixtures/graph-metric-create-errors.json";
import { fieldError } from "./graph-metric-errors";
import { formatAppMessage } from "../i18n/appMessages";
import type { AppTranslate } from "../i18n/LocaleProvider";

/** The document paths and codes the server's messages start with; none may reach the user. */
const RAW = [
  /\bschema_validation\b/,
  /\bunsupported_syntax\b/,
  /\bunbound_variable\b/,
  /\bdisconnected_body\b/,
  /\bout_of_bounds\b/,
  /\b(segment|dataset|entity|field|parameter|body)\.[a-zA-Z]/,
];

const LABELS: Record<string, string> = {
  name: "Name",
  entityName: "New entity name",
  classIri: "Member class IRI",
  memberVariable: "Member variable",
  text: "SPARQL body",
  parameters: "Parameters",
};

function label(field: string): string {
  return field.startsWith("parameter:")
    ? `Parameter ${field.slice("parameter:".length)}`
    : LABELS[field];
}

describe("fieldError (the real validate route's answers, tests/unit/fixtures/graph-metric-create-errors.json)", () => {
  it.each(contract.cases)(
    "$case: under its field, in plain English",
    ({ field, code, message }) => {
      const shown = fieldError(code, message);
      expect(shown.field).toBe(field);
      expect(shown.text.startsWith(label(field))).toBe(true);
      for (const raw of RAW) expect(shown.text).not.toMatch(raw);
    },
  );

  it("keeps the rule and the value the server names", () => {
    const shown = fieldError(
      "schema_validation",
      "dataset.source.graphClass must be a full IRI such as https://example.test/schema/Household (got 'Household')",
    );
    expect(shown.text).toBe(
      "Member class IRI must be a full IRI such as https://example.test/schema/Household (got 'Household')",
    );
  });

  it("names a parameter's own field in the form's words", () => {
    expect(
      fieldError(
        "schema_validation",
        "parameter minScore.default must be a finite decimal number",
      ).text,
    ).toBe("Parameter minScore — Default: must be a finite decimal number");
    expect(
      fieldError("schema_validation", "app.entityClass is required").text,
    ).toBe("Parameter app — Entity class IRI: is required");
    expect(
      fieldError(
        "schema_validation",
        "enum parameter tier declares no allowedValues",
      ).text,
    ).toBe("Parameter tier: declares no allowedValues");
  });

  it("shows a SPARQL refusal, with its example, under the SPARQL body", () => {
    const sparql = contract.cases.find((c) => c.case === "sparql_optional")!;
    const shown = fieldError(sparql.code, sparql.message);
    expect(shown.text).toBe(`SPARQL body: ${sparql.message}`);
    expect(shown.text).toContain("SELECT ?member WHERE {");
  });

  it("shows a message it cannot place without its code", () => {
    expect(fieldError("revision_conflict", "the catalog changed")).toEqual({
      field: null,
      text: "the catalog changed",
    });
  });
});

const japanese: AppTranslate = (message, values) =>
  formatAppMessage("ja", message, values);

describe("localized graph refusal labels", () => {
  it.each([
    {
      code: "schema_validation",
      message:
        "dataset.source.graphClass must be an IRI: https://example.test/Class",
      field: "classIri",
      text: "メンバークラス IRI must be an IRI: https://example.test/Class",
    },
    {
      code: "schema_validation",
      message: "parameter minScore.minimum must be >= 10 (got 3)",
      field: "parameter:minScore",
      text: "パラメーター minScore — 最小値: must be >= 10 (got 3)",
    },
    {
      code: "schema_validation",
      message: "parameter.name is empty",
      field: "parameters",
      text: "パラメーター: パラメーター名 is empty",
    },
    {
      code: "unsupported_syntax",
      message:
        "OPTIONAL is not supported: SELECT ?member WHERE { ?member ?p ?o }",
      field: "text",
      text: "SPARQL 本体: OPTIONAL is not supported: SELECT ?member WHERE { ?member ?p ?o }",
    },
  ])(
    "localizes the console label for $field and preserves the diagnostic",
    ({ code, message, field, text }) => {
      expect(fieldError(code, message, japanese)).toEqual({ field, text });
    },
  );
  it("preserves an unplaced server diagnostic verbatim", () => {
    expect(
      fieldError("revision_conflict", "the catalog changed", japanese),
    ).toEqual({ field: null, text: "the catalog changed" });
  });
});
