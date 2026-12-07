// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import type { TraceStep } from "@app-types";
import { flaggedRowPositions, flaggedRowsTruncated } from "./shacl-summary";

const warning = (row: number) => ({ row, shape: "s", message: "m" });

const validate = (
  extra: Partial<TraceStep> = {},
  detail: Record<string, unknown> = {},
): TraceStep => ({
  step: "shacl_validate",
  status: "success",
  durationMs: 1,
  detail,
  ...extra,
});

describe("flaggedRowPositions", () => {
  it("collects the flagged rows of every validation step", () => {
    const trace = [
      validate({ conformanceWarnings: [warning(0), warning(2)] }),
      validate({ conformanceWarnings: [warning(2), warning(5)] }),
    ];
    expect([...flaggedRowPositions(trace)].sort()).toEqual([0, 2, 5]);
  });

  it("marks a row whose warnings fell past the server's cap, from flaggedRows", () => {
    const trace = [
      validate({
        conformanceWarnings: [warning(0)],
        flaggedRows: [0, 7, 49],
        flaggedRowCount: 3,
      }),
    ];
    expect(flaggedRowPositions(trace).has(49)).toBe(true);
    expect(flaggedRowPositions(trace).has(7)).toBe(true);
  });

  it("marks nothing for the graph path or when blocking withheld rows", () => {
    expect(
      flaggedRowPositions([
        validate({ flaggedRows: [1] }, { source: "tier3-graph" }),
      ]).size,
    ).toBe(0);
    expect(
      flaggedRowPositions([
        validate({ flaggedRows: [1] }),
        { step: "shacl_blocking", status: "success", durationMs: 1 },
      ]).size,
    ).toBe(0);
  });
});

describe("flaggedRowsTruncated", () => {
  it("is true only when more rows were flagged than listed", () => {
    expect(
      flaggedRowsTruncated([
        validate({ flaggedRows: [0, 1], flaggedRowCount: 5 }),
      ]),
    ).toBe(true);
    expect(
      flaggedRowsTruncated([
        validate({ flaggedRows: [0, 1], flaggedRowCount: 2 }),
      ]),
    ).toBe(false);
    expect(flaggedRowsTruncated([validate()])).toBe(false);
  });
});

describe("skip reasons a rule could not be checked for", () => {
  it("says the values were missing, or the request ran out of time", async () => {
    const { skipReasonText } = await import("./shacl-summary");
    expect(skipReasonText("values_not_checked")).toContain("no values");
    expect(skipReasonText("deadline_exhausted")).toContain("ran out of time");
  });
});
