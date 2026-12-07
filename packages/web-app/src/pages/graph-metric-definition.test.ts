// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import contract from "@test-fixtures/sparql-body-render.json";
import { sparqlText } from "./graph-metric-definition";

describe("sparqlText (the read-only SPARQL metric definition)", () => {
  it.each(contract.cases.map((c) => [c.name, c] as const))(
    "renders %s exactly as the server's render_sparql does (the shared fixture)",
    (_name, c) => {
      expect(sparqlText(c.body)).toBe(c.text);
    },
  );

  it("shows a body stored as text as it is", () => {
    expect(sparqlText({ sparql: { text: "?member ?p ?o ." } })).toBe(
      "?member ?p ?o .",
    );
  });

  it("gives nothing for a body that is not SPARQL", () => {
    expect(sparqlText({ sql: { predicate: "amount > 10" } })).toBeNull();
  });
});
