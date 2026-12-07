// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Two UI contracts for rule-validation steps.
 *
 * `shacl_blocking` must render DEGRADED, never green. The trace payload for a
 *       blocking run is `status="success"` with rows withheld, so a live trace capture
 *       CANNOT distinguish correct from incorrect rendering. Only a UI-level assertion
 *       can, which is why this case exists here rather than in the live driver.
 *
 * The SkipReason StrEnum in runtime_validator.py is a second cross-language
 *       contract (like StepId). Every reachable reason must have honest UI copy; a
 *       reason falling through to the default renders a bare identifier at the user.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, it, expect } from "vitest";
import { skipReasonText } from "./shacl-summary";
import { isShaclStep, shaclStepCount, shaclStepStatus } from "./step-labels";

// The pure validator core (incl. the SkipReason StrEnum) was relocated from
// coa_serve.shacl into the shared coa_common.shacl library; serve now imports
// it via a sys.modules alias. Read the enum from its canonical home.
const RUNTIME_VALIDATOR_PY = join(
  __dirname,
  "../../../../../libs/common/src/coa_common/shacl/runtime_validator.py",
);

/** Parse the SkipReason StrEnum members out of the Python source. */
function backendSkipReasons(): string[] {
  const src = readFileSync(RUNTIME_VALIDATOR_PY, "utf8");
  const block = src.match(/class SkipReason\(StrEnum\):([\s\S]*?)\n\n\n/);
  if (!block)
    throw new Error("SkipReason enum not found in runtime_validator.py");
  return [...block[1].matchAll(/^\s+[A-Z_]+ = "([a-z_]+)"/gm)].map((m) => m[1]);
}

describe("skip-reason taxonomy is complete and honest", () => {
  it("finds the backend enum (guards against a vacuous pass)", () => {
    const reasons = backendSkipReasons();
    expect(reasons.length).toBeGreaterThanOrEqual(8);
    expect(reasons).toContain("no_shapes");
    expect(reasons).toContain("validator_saturated");
  });

  it("has bespoke copy for EVERY reachable skip reason", () => {
    for (const reason of backendSkipReasons()) {
      const text = skipReasonText(reason);
      // The default branch echoes the raw identifier — that is the failure mode.
      expect(text, `no bespoke copy for "${reason}"`).not.toContain(reason);
      expect(text.length).toBeGreaterThan(10);
    }
  });

  it("tells the user rows were unaffected for the three ERROR reasons", () => {
    // A validator fault must never read as a rule problem: the rows are
    // fine, the check is what failed. Fail-open has to be legible.
    for (const reason of [
      "validator_error",
      "validator_timeout",
      "validator_saturated",
    ]) {
      expect(skipReasonText(reason)).toMatch(/rows were returned unaffected/);
    }
  });

  it("quotes the real numbers for row_cap rather than a vague phrase", () => {
    expect(
      skipReasonText("row_cap", { resultRowCount: 12000, rowCap: 10000 }),
    ).toBe("result set (12,000 rows) exceeds the validation cap (10,000)");
  });

  it("never claims 'all passed' for any skip reason", () => {
    for (const reason of backendSkipReasons()) {
      expect(skipReasonText(reason)).not.toMatch(/all passed|no violations/i);
    }
  });
});

describe("shacl_blocking renders DEGRADED, never green", () => {
  // The exact detail shape orchestrator.py records at _apply_shacl_blocking.
  const blockingStep = {
    step: "shacl_blocking",
    status: "success",
    durationMs: 12,
    detail: { blocking: true, rowsWithheld: 5, rowsReturned: 0 },
  };

  it("recognises shacl_blocking as a SHACL step", () => {
    expect(isShaclStep(blockingStep.step)).toBe(true);
  });

  it("maps a withholding run to amber, NOT success", () => {
    const status = shaclStepStatus(
      blockingStep.status,
      shaclStepCount(blockingStep),
    );
    expect(status).toBe("warning");
    // The regression: mapTraceStatus("success") alone yields "success" (green),
    // telling the user everything is fine while rows are being suppressed.
    expect(status).not.toBe("success");
  });

  it("reads withheld rows from a JSON-string detail too", () => {
    expect(
      shaclStepCount({
        ...blockingStep,
        detail: JSON.stringify(blockingStep.detail),
      }),
    ).toBe(5);
  });

  it("stays green when blocking ran but withheld nothing", () => {
    // Honest inverse: no rows suppressed is genuinely a clean result.
    const clean = {
      step: "shacl_blocking",
      status: "success",
      durationMs: 3,
      detail: { blocking: true, rowsWithheld: 0, rowsReturned: 11 },
    };
    expect(shaclStepStatus(clean.status, shaclStepCount(clean))).toBe(
      "success",
    );
  });

  it("keeps a hard failure red regardless of counts", () => {
    expect(shaclStepStatus("error", 0)).toBe("error");
  });
});
