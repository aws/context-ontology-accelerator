// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Enforce the sync contract that step_ids.py documents in prose:
 *
 *   "Keep in sync with packages/web-app/src/components/Chat/step-labels.ts."
 *
 * Nothing checked it, so the two drifted. This test parses the Python enum and
 * fails if any backend trace step has no curated UI label — the failure mode is
 * a raw title-cased ID ("Shacl Validate") leaking into the trace UI.
 *
 * It also pins the invariant behind the SHACL-specific gaps found in review:
 * every SHACL step must be recognised by isShaclStep, because both report
 * status="success" while degraded and would otherwise render green.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, it, expect } from "vitest";
import {
  STEP_DISPLAY_NAMES,
  STEP_LABELS,
  isShaclStep,
  shaclStepStatus,
  shaclStepCount,
  stepLabel,
} from "./step-labels";

const STEP_IDS_PY = join(
  __dirname,
  "../../../../context-manager/src/coa_serve/step_ids.py",
);

function backendStepIds(): string[] {
  const src = readFileSync(STEP_IDS_PY, "utf8");
  // Match `    NAME = "value"` inside the StepId StrEnum.
  const ids = [...src.matchAll(/^\s+[A-Z0-9_]+ = "([a-z0-9_.]+)"/gm)].map(
    (m) => m[1],
  );
  return [...new Set(ids)];
}

describe("trace step ID sync: step_ids.py <-> step-labels.ts", () => {
  it("finds the backend enum (guards against the test silently passing)", () => {
    const ids = backendStepIds();
    expect(ids.length).toBeGreaterThan(20);
    expect(ids).toContain("shacl_validate");
    expect(ids).toContain("shacl_blocking");
  });

  it("has a curated display name for EVERY backend trace step", () => {
    const missing = backendStepIds().filter(
      (id) => !(id in STEP_DISPLAY_NAMES),
    );
    expect(missing).toEqual([]);
  });

  it("has a LIVE (present-progressive) label for both SHACL steps", () => {
    // LiveSteps renders while a step is still running and deliberately prefers
    // STEP_LABELS ("Checking rules") over the past-tense
    // STEP_DISPLAY_NAMES ("Rule validation"). Both SHACL steps must be
    // present there or the live surface degrades to "Shacl Validate".
    for (const id of backendStepIds().filter((i) => i.startsWith("shacl"))) {
      expect(STEP_LABELS[id]).toBeTruthy();
      expect(STEP_LABELS[id]).not.toMatch(/^Shacl /);
    }
  });

  it("never falls back to a raw humanized ID for a backend step", () => {
    // humanizeStepId("shacl_validate") === "Shacl Validate" — the exact ugly
    // output this contract exists to prevent.
    for (const id of backendStepIds()) {
      expect(stepLabel(id)).not.toMatch(/^Shacl /);
      expect(stepLabel(id)).not.toBe(id);
    }
  });
});

describe("SHACL trace steps are treated consistently", () => {
  it("recognises both SHACL steps", () => {
    expect(isShaclStep("shacl_validate")).toBe(true);
    // Regression: an inline `=== "shacl_validate"` check missed this one, so a
    // run that WITHHELD rows still rendered a green success indicator.
    expect(isShaclStep("shacl_blocking")).toBe(true);
    expect(isShaclStep("t2.vkg.execute")).toBe(false);
  });

  it("covers every SHACL step the backend can emit", () => {
    const shaclIds = backendStepIds().filter((id) => id.startsWith("shacl"));
    expect(shaclIds.length).toBeGreaterThan(1);
    for (const id of shaclIds) expect(isShaclStep(id)).toBe(true);
  });

  it("shows amber when validation passed-but-warned", () => {
    expect(shaclStepStatus("success", 3)).toBe("warning");
    expect(shaclStepStatus("success", 0)).toBe("success");
  });

  it("counts withheld rows for shacl_blocking, warnings for shacl_validate", () => {
    expect(
      shaclStepCount({
        step: "shacl_blocking",
        detail: { blocking: true, rowsWithheld: 4, rowsReturned: 6 },
      }),
    ).toBe(4);
    expect(
      shaclStepCount({
        step: "shacl_validate",
        conformanceWarnings: [{}, {}],
      }),
    ).toBe(2);
  });

  it("parses a JSON-string detail (the shape the API actually returns)", () => {
    // TraceStep.detail is an untyped Smithy String, so it arrives serialized.
    expect(
      shaclStepCount({
        step: "shacl_blocking",
        detail: JSON.stringify({ rowsWithheld: 7, rowsReturned: 1 }),
      }),
    ).toBe(7);
  });

  it("degrades a blocking step to amber, never green", () => {
    const step = {
      step: "shacl_blocking",
      detail: { rowsWithheld: 2, rowsReturned: 8 },
    };
    expect(shaclStepStatus("success", shaclStepCount(step))).toBe("warning");
  });

  it("survives a malformed or absent detail without throwing", () => {
    expect(shaclStepCount({ step: "shacl_blocking", detail: "not json" })).toBe(
      0,
    );
    expect(shaclStepCount({ step: "shacl_blocking" })).toBe(0);
    expect(shaclStepCount({ step: "shacl_blocking", detail: null })).toBe(0);
  });
});
