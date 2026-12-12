// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import {
  localizeDisplayStep,
  localizeLiveStep,
  localizeTraceStatus,
  localizeTraceStep,
  mapTraceStatus,
} from "./step-labels";
import { formatEnglishMessage } from "../../i18n/appMessages";

const t = formatEnglishMessage;

describe("Tier-2 drop and deferral labels", () => {
  it("names the gate-drop step on every surface", () => {
    for (const label of [
      localizeDisplayStep(t, "t2.dropped"),
      localizeLiveStep(t, "t2.dropped"),
      localizeTraceStep(t, "t2.dropped"),
    ]) {
      expect(label).toBe("Tier 2 result not used (low confidence)");
    }
  });

  it.each([
    ["t2.sql.failed", "NL→SQL result kept as fallback"],
    ["t2.vkg.failed", "VKG result kept as fallback"],
    ["t2.sparql.failed", "NL→SPARQL result kept as fallback"],
  ])("a deferred %s step reads %s, not strategy failed", (step, label) => {
    expect(localizeDisplayStep(t, step, "deferred")).toBe(label);
    expect(localizeTraceStep(t, step, "deferred")).toBe(label);
  });

  it("a failed strategy step keeps its failed label", () => {
    expect(localizeDisplayStep(t, "t2.sql.failed", "failed")).toBe(
      "NL→SQL strategy failed",
    );
    expect(localizeDisplayStep(t, "t2.sql.failed")).toBe(
      "NL→SQL strategy failed",
    );
  });

  it("styles a deferred step as neutral, not as an error", () => {
    expect(mapTraceStatus("deferred")).toBe("info");
    expect(mapTraceStatus("failed")).toBe("error");
    expect(localizeTraceStatus(t, "deferred")).toBe("Deferred");
  });
});
