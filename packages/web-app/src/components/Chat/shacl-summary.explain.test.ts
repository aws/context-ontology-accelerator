// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { getShaclSummary } from "./shacl-summary";
import type { TraceStep } from "@app-types";

describe("getShaclSummary — denial explanation extraction", () => {
  function traceWith(detail: Record<string, unknown>): TraceStep[] {
    return [
      { step: "shacl_validate", status: "success", durationMs: 5, detail },
    ];
  }

  it("extracts a well-formed shaclExplanation into { text, summary }", () => {
    const s = getShaclSummary(
      traceWith({
        violationCount: 2,
        shaclExplanation: {
          explanation: "C004 exceeds the coverage limit.",
          violation_summary: "ClaimsFlatC004Shape fired.",
        },
      }),
    );
    expect(s?.explanation).toEqual({
      text: "C004 exceeds the coverage limit.",
      summary: "ClaimsFlatC004Shape fired.",
    });
  });

  it("leaves explanation undefined when the field is absent", () => {
    const s = getShaclSummary(traceWith({ violationCount: 0 }));
    expect(s?.explanation).toBeUndefined();
  });

  it("leaves explanation undefined when the explanation text is empty", () => {
    const s = getShaclSummary(
      traceWith({
        shaclExplanation: { explanation: "", violation_summary: "x" },
      }),
    );
    expect(s?.explanation).toBeUndefined();
  });

  it("tolerates a missing violation_summary (summary becomes '')", () => {
    const s = getShaclSummary(
      traceWith({ shaclExplanation: { explanation: "why" } }),
    );
    expect(s?.explanation).toEqual({ text: "why", summary: "" });
  });

  it("ignores a non-object shaclExplanation value", () => {
    const s = getShaclSummary(traceWith({ shaclExplanation: "not an object" }));
    expect(s?.explanation).toBeUndefined();
  });
});
