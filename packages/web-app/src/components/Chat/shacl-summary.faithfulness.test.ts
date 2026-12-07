// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { getShaclSummary } from "./shacl-summary";
import type { TraceStep } from "@app-types";

describe("getShaclSummary — answer-faithfulness extraction (s1)", () => {
  function traceWith(detail: Record<string, unknown>): TraceStep[] {
    return [
      { step: "shacl_validate", status: "success", durationMs: 5, detail },
    ];
  }

  it("extracts a contradictory verdict with contradicting entities", () => {
    const s = getShaclSummary(
      traceWith({
        violationCount: 5,
        source: "tier3-graph",
        answerFaithfulness: {
          verdict: "contradictory",
          rationale:
            "Answer indicates approval for entity that failed: req-TR-1002-bad.",
          contradictingEntities: ["req-TR-1002-bad"],
        },
      }),
    );
    expect(s?.faithfulness?.verdict).toBe("contradictory");
    expect(s?.faithfulness?.contradictingEntities).toEqual(["req-TR-1002-bad"]);
    expect(s?.faithfulness?.rationale).toContain("req-TR-1002-bad");
  });

  it("extracts a consistent verdict", () => {
    const s = getShaclSummary(
      traceWith({
        source: "tier3-graph",
        answerFaithfulness: { verdict: "consistent" },
      }),
    );
    expect(s?.faithfulness?.verdict).toBe("consistent");
  });

  it("leaves faithfulness undefined when the field is absent", () => {
    const s = getShaclSummary(traceWith({ violationCount: 0 }));
    expect(s?.faithfulness).toBeUndefined();
  });

  it("ignores an unrecognized verdict value", () => {
    const s = getShaclSummary(
      traceWith({ answerFaithfulness: { verdict: "maybe" } }),
    );
    expect(s?.faithfulness).toBeUndefined();
  });

  it("ignores a non-object answerFaithfulness value", () => {
    const s = getShaclSummary(
      traceWith({ answerFaithfulness: "contradictory" }),
    );
    expect(s?.faithfulness).toBeUndefined();
  });

  it("filters non-string contradicting entities defensively", () => {
    const s = getShaclSummary(
      traceWith({
        answerFaithfulness: {
          verdict: "contradictory",
          contradictingEntities: ["req-TR-1002-bad", 42, null],
        },
      }),
    );
    expect(s?.faithfulness?.contradictingEntities).toEqual(["req-TR-1002-bad"]);
  });
});
