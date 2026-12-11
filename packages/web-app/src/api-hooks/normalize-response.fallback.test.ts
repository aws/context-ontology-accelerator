// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import {
  normalizeDroppedResult,
  normalizeResponse,
} from "./normalize-response";

const DROP_MESSAGE =
  "Tier 2 (NL→SQL) found 42 rows, but its confidence (0.15) is below the 0.3 threshold, so they were not used. The answer came from Tier 3.";

function result(extra: Record<string, unknown>) {
  return normalizeResponse({
    result: {
      tier: 3,
      confidence: { score: 0.7, rationale: "" },
      trace: [],
      partial: false,
      ...extra,
    },
  })?.result;
}

describe("normalizeResponse: Tier-2 drop fields", () => {
  it("keeps fallback, fallbackReason and droppedResult", () => {
    const r = result({
      fallback: true,
      fallbackReason: "tier2_low_confidence",
      droppedResult: {
        tier: 2,
        strategy: "nl_to_sql",
        confidence: 0.15,
        threshold: 0.3,
        rowCount: 42,
        truncated: false,
        queryUsed: "SELECT 1",
      },
    });
    expect(r?.fallback).toBe(true);
    expect(r?.fallbackReason).toBe("tier2_low_confidence");
    expect(r?.droppedResult).toEqual({
      tier: 2,
      strategy: "nl_to_sql",
      confidence: 0.15,
      threshold: 0.3,
      rowCount: 42,
      truncated: false,
      queryUsed: "SELECT 1",
    });
  });

  it("keeps a fallback reason added to the contract later", () => {
    expect(
      result({ fallback: true, fallbackReason: "a_future_reason" })
        ?.fallbackReason,
    ).toBe("a_future_reason");
  });

  it("leaves the fields out when serve sends none", () => {
    const r = result({});
    expect(r).not.toHaveProperty("fallback");
    expect(r).not.toHaveProperty("fallbackReason");
    expect(r).not.toHaveProperty("droppedResult");
  });

  it("drops malformed members of droppedResult and a non-object droppedResult", () => {
    expect(
      normalizeDroppedResult({
        confidence: "0.1",
        threshold: Number.NaN,
        rowCount: 3,
        truncated: "no",
      }),
    ).toEqual({ rowCount: 3 });
    expect(normalizeDroppedResult("x")).toBeUndefined();
    expect(result({ fallback: "yes", droppedResult: 5 })).not.toHaveProperty(
      "fallback",
    );
  });

  it("keeps a trace step's text message and drops a non-text one", () => {
    const r = result({
      trace: [
        {
          step: "t2.dropped",
          status: "skipped",
          durationMs: 0,
          message: DROP_MESSAGE,
        },
        { step: "t3.synthesize", status: "success", durationMs: 1, message: 7 },
      ],
    });
    expect(r?.trace[0].message).toBe(DROP_MESSAGE);
    expect(r?.trace[1]).not.toHaveProperty("message");
  });
});
