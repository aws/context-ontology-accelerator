// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { formatValue } from "./EvaluatePanel";
import type { EvaluateValue } from "../api-hooks/use-evaluate-metrics";

describe("formatValue", () => {
  it("shows an AVG over no members as no value, as an empty SUM, MIN or MAX is", () => {
    const empty = {
      avg: null,
      sum: null,
      count: 0,
    } as unknown as EvaluateValue;
    expect(formatValue(empty)).toBe(
      formatValue(null as unknown as EvaluateValue),
    );
    expect(formatValue(empty)).toBe("No value");
  });

  it("shows an AVG with its sum and count", () => {
    const avg = {
      avg: "1.50",
      sum: "3.00",
      count: 2,
    } as unknown as EvaluateValue;
    expect(formatValue(avg)).toBe("1.50 (sum 3.00 over 2)");
  });
});
