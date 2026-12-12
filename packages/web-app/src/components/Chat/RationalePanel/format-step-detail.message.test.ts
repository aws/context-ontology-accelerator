// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import { formatStepDetail } from "./format-step-detail";

const REJECTION =
  "NL→SQL returned no rows at confidence 0.1 (below 0.3), so this result was set aside.";

describe("formatStepDetail: the step message", () => {
  it("shows the message instead of the reason-specific text", () => {
    expect(
      formatStepDetail({
        step: "t2.sql.failed",
        detail: { reason: "empty_low_confidence", confidence: 0.1 },
        message: REJECTION,
      }),
    ).toBe(REJECTION);
  });

  it("shows the message when detail was withheld from the caller", () => {
    expect(
      formatStepDetail({ step: "t2.sql.failed", message: REJECTION }),
    ).toBe(REJECTION);
  });

  it("falls back to the detail when there is no message", () => {
    expect(
      formatStepDetail({
        step: "t2.sql.failed",
        detail: { reason: "empty_low_confidence", confidence: 0.1 },
      }),
    ).toBe(
      "Returned no rows with low confidence (confidence 0.1) — trying another approach.",
    );
    expect(formatStepDetail({ step: "t2.dropped" })).toBe(
      "A Tier 2 result was not used because its confidence was low.",
    );
  });
});
