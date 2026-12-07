// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import {
  engineLabelOf,
  engineQualifiersOf,
  hasFederationIdentifierRejection,
  playgroundStructuredSamples,
} from "./Playground";
import type { TraceStep } from "@app-types";

describe("engineLabelOf", () => {
  it("reads the engine serve names in the answer's metadata", () => {
    expect(engineLabelOf({ engine: "COA EvaluateMetrics" })).toBe(
      "COA EvaluateMetrics",
    );
  });

  it("is absent for other answers", () => {
    expect(engineLabelOf(undefined)).toBeUndefined();
    expect(engineLabelOf({ modelId: "m" })).toBeUndefined();
    expect(engineLabelOf({ engine: 3 })).toBeUndefined();
  });
});

describe("hasFederationIdentifierRejection", () => {
  const step = (s: string, failureCategory?: string): TraceStep => ({
    step: s,
    status: failureCategory ? "failed" : "ok",
    durationMs: 0,
    detail: failureCategory ? { failureCategory } : undefined,
  });

  it("is true when the all-failed step carries the category", () => {
    expect(
      hasFederationIdentifierRejection([
        step("t2.sql.failed", "FEDERATION_INVALID_IDENTIFIER"),
      ]),
    ).toBe(true);
  });

  it("is false when only a per-shot execute error carries it and a shot recovered", () => {
    // shot 1 rejected (category on the execute step), shot 2 recovered, so no
    // t2.sql.failed step: the line must not show under the recovered answer.
    expect(
      hasFederationIdentifierRejection([
        step("t2.sql.execute", "FEDERATION_INVALID_IDENTIFIER"),
      ]),
    ).toBe(false);
  });

  it("is false for an empty or undefined trace", () => {
    expect(hasFederationIdentifierRejection([])).toBe(false);
    expect(hasFederationIdentifierRejection(undefined)).toBe(false);
  });
});

describe("engineQualifiersOf", () => {
  it("reads the engine's qualifiers from the answer's metadata", () => {
    expect(
      engineQualifiersOf({
        engine: "COA EvaluateMetrics",
        overlap: false,
        grain: "month",
        resolvedRange: { start: "2026-01-01", end: "2026-02-01" },
        queryLanguage: "SPARQL",
      }),
    ).toEqual({
      qualifiers: {
        overlap: false,
        grain: "month",
        resolvedRange: { start: "2026-01-01", end: "2026-02-01" },
      },
      queryLanguage: "SPARQL",
    });
  });

  it("is empty for other answers", () => {
    expect(engineQualifiersOf(undefined)).toEqual({});
    expect(engineQualifiersOf({ overlap: true })).toEqual({});
  });
});

describe("playgroundStructuredSamples", () => {
  const ns = "55b0d5f3-72aa-4c02-850f-901ccb2140b0";

  it("offers the stub samples in a dev build only", () => {
    expect(playgroundStructuredSamples(ns, true).length).toBe(7);
    expect(playgroundStructuredSamples(ns, false)).toEqual([]);
  });
});
