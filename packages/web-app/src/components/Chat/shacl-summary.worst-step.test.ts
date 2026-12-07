// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// A single Deep-Reasoning request records MANY
// shacl_validate steps (one per structured sub-result in the agentic loop, plus
// the Tier-3 instance-graph pass). getShaclSummary used `trace.find` = the FIRST
// step, so a green first step hid a later real violation under a clean badge.
// getShaclSummary now summarizes the WORST step.

import { getShaclSummary, pickWorstShaclStep } from "./shacl-summary";
import type { TraceStep } from "@app-types";

function validate(
  detail: Record<string, unknown>,
  status: TraceStep["status"] = "success",
): TraceStep {
  return { step: "shacl_validate", status, durationMs: 5, detail };
}

describe("getShaclSummary — worst-step selection", () => {
  it("summarizes a later violating step, not a green first step", () => {
    // First sub-result conforms (0 violations); a later one finds 4. The badge
    // must reflect the violations, not the clean first step.
    const trace: TraceStep[] = [
      validate({ violationCount: 0 }),
      validate({ violationCount: 4 }),
    ];
    const s = getShaclSummary(trace);
    expect(s?.violationCount).toBe(4);
  });

  it("adds up the violations of every step that ran", () => {
    const trace: TraceStep[] = [
      validate({ violationCount: 1 }),
      validate({ violationCount: 9 }),
      validate({ violationCount: 3 }),
      validate({ skipReason: "empty" }, "skipped"),
    ];
    expect(getShaclSummary(trace)?.violationCount).toBe(13);
  });

  it("merges the rule groups of every step that ran", () => {
    const group = (shape: string, rowCount: number) => ({
      shape,
      component: "sh:MinCountConstraintComponent",
      rowCount,
    });
    const trace: TraceStep[] = [
      validate({ violationCount: 2, violationsByGroup: [group("ex:S.a", 2)] }),
      validate({
        violationCount: 4,
        violationsByGroup: [group("ex:S.a", 3), group("ex:S.b", 1)],
      }),
    ];
    const s = getShaclSummary(trace);
    expect(s?.groups.map((g) => [g.label, g.rowCount])).toEqual([
      ["ex:S.a", 5],
      ["ex:S.b", 1],
    ]);
  });

  it("is partial when any step that ran could not check every rule", () => {
    const trace: TraceStep[] = [
      validate({ violationCount: 0 }),
      validate({
        violationCount: 0,
        partial: true,
        partialError: "validator_timeout",
      }),
    ];
    const s = getShaclSummary(trace);
    expect(s?.partial).toBe(true);
    expect(s?.partialReason).toBe("validator_timeout");
    expect(getShaclSummary([validate({ violationCount: 0 })])?.partial).toBe(
      false,
    );
  });

  it("a RAN step beats a skipped step even if the skip came first", () => {
    const trace: TraceStep[] = [
      validate({ skipReason: "row_cap" }, "skipped"),
      validate({ violationCount: 2 }),
    ];
    const s = getShaclSummary(trace);
    expect(s?.ran).toBe(true);
    expect(s?.violationCount).toBe(2);
  });

  it("a ran step with violations is never masked by a later skip", () => {
    const trace: TraceStep[] = [
      validate({ violationCount: 5 }),
      validate({ skipReason: "empty" }, "skipped"),
    ];
    const s = getShaclSummary(trace);
    expect(s?.ran).toBe(true);
    expect(s?.violationCount).toBe(5);
  });

  it("falls back to violationsByGroup row totals when count is absent", () => {
    const trace: TraceStep[] = [
      validate({ violationCount: 0 }),
      validate({
        violationsByGroup: [
          {
            shape: "ns#AShape",
            component: "MinCountConstraintComponent",
            rowCount: 2,
          },
          {
            shape: "ns#BShape",
            component: "DatatypeConstraintComponent",
            rowCount: 3,
          },
        ],
      }),
    ];
    expect(getShaclSummary(trace)?.violationCount).toBe(5);
  });

  it("falls back to the raw warning-list length when neither count nor groups exist", () => {
    const trace: TraceStep[] = [
      validate({ violationCount: 0 }),
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 5,
        detail: {},
        conformanceWarnings: [
          { row: 0, shape: "ns#AShape", component: "", message: "x" },
          { row: 1, shape: "ns#AShape", component: "", message: "y" },
        ],
      },
    ];
    expect(getShaclSummary(trace)?.violationCount).toBe(2);
  });

  it("is stable: a single clean step is unchanged (earliest wins ties)", () => {
    const trace: TraceStep[] = [validate({ violationCount: 0 })];
    const s = getShaclSummary(trace);
    expect(s?.violationCount).toBe(0);
    expect(s?.ran).toBe(true);
  });

  it("returns null when there is no shacl_validate step", () => {
    const trace: TraceStep[] = [
      { step: "prefetch_sql", status: "success", durationMs: 1, detail: {} },
    ];
    expect(pickWorstShaclStep(trace)).toBeNull();
    expect(getShaclSummary(trace)).toBeNull();
  });
});
