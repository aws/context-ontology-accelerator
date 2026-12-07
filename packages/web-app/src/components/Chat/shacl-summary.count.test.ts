// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { getShaclSummary } from "./shacl-summary";
import type { ConformanceWarning, TraceStep } from "@app-types";

// (shacl-summary violationCount fallback): an older trace step that
// carries conformanceWarnings but no aggregate `violationCount` must NOT summarize
// to 0 — that would render a "conforms" badge over a result that has violations.
describe("getShaclSummary — violationCount fallback", () => {
  function traceWith(
    detail: Record<string, unknown>,
    warnings?: ConformanceWarning[],
  ): TraceStep[] {
    return [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 5,
        detail,
        ...(warnings ? { conformanceWarnings: warnings } : {}),
      },
    ];
  }

  it("uses the backend violationCount when present", () => {
    const s = getShaclSummary(traceWith({ violationCount: 7 }));
    expect(s?.violationCount).toBe(7);
  });

  it("falls back to the backend group rowCount total when count is absent", () => {
    const s = getShaclSummary(
      traceWith({
        violationsByGroup: [
          {
            shape: "ns#AShape",
            component: "MinCountConstraintComponent",
            rowCount: 3,
          },
          {
            shape: "ns#BShape",
            component: "DatatypeConstraintComponent",
            rowCount: 2,
          },
        ],
      }),
    );
    expect(s?.violationCount).toBe(5);
  });

  it("falls back to the raw warning count when neither count nor groups exist", () => {
    const warnings: ConformanceWarning[] = [
      {
        row: 0,
        shape: "ns#AShape",
        component: "DatatypeConstraintComponent",
        message: "m",
      },
      {
        row: 1,
        shape: "ns#AShape",
        component: "DatatypeConstraintComponent",
        message: "m",
      },
    ];
    const s = getShaclSummary(traceWith({}, warnings));
    // Two raw warnings -> count is 2, NOT 0 (the pre-fix "conforms" bug).
    expect(s?.violationCount).toBe(2);
  });

  it("is 0 only when there are genuinely no violations and no warnings", () => {
    const s = getShaclSummary(traceWith({ violationCount: 0 }));
    expect(s?.violationCount).toBe(0);
  });
});
