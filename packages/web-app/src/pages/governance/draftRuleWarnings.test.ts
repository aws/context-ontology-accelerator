// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import {
  DRAFT_RULE_WARNING_COPY,
  draftRuleWarningMessage,
} from "./draftRuleWarnings";
import { formatAppMessage } from "../../i18n/appMessages";
import type {
  DraftRuleWarning,
  DraftRuleWarningCode,
} from "@api-hooks/use-rules";

const ALL_CODES: DraftRuleWarningCode[] = [
  "generation_failed",
  "no_usable_output",
  "advisory_unmappable",
  "needs_target_class",
  "needs_property",
  "advisory_no_shacl",
];

describe("draftRuleWarnings", () => {
  it("maps every engine code to an i18n key", () => {
    for (const code of ALL_CODES) {
      expect(DRAFT_RULE_WARNING_COPY[code]).toBeTruthy();
    }
  });

  it("copy is jargon-free and uses the business term (no check/constraint/SHACL/Turtle)", () => {
    for (const code of ALL_CODES) {
      const en = DRAFT_RULE_WARNING_COPY[code].toLowerCase();
      expect(en).not.toMatch(/\b(constraint|shacl|turtle)\b/);
      // The business term is "rule"; "check" must not come back as a noun.
      expect(en).not.toMatch(/\bchecks?\b/);
    }
  });

  it("localizes via t() (en renders the key verbatim)", () => {
    const t = (m: Parameters<typeof formatAppMessage>[1]) =>
      formatAppMessage("en", m);
    const msg = draftRuleWarningMessage(
      { code: "advisory_no_shacl", message: "ignored fallback" },
      t,
    );
    expect(msg).toBe(DRAFT_RULE_WARNING_COPY["advisory_no_shacl"]);
    expect(msg).toContain("recorded as a note only");
  });

  it("localizes via t() in ja", () => {
    const t = (m: Parameters<typeof formatAppMessage>[1]) =>
      formatAppMessage("ja", m);
    const msg = draftRuleWarningMessage(
      { code: "needs_target_class", message: "fallback" },
      t,
    );
    // ja catalogue entry, not the English key.
    expect(msg).not.toBe(DRAFT_RULE_WARNING_COPY["needs_target_class"]);
    expect(msg).toContain("レコード");
  });

  it("falls back to the engine message for an unknown code", () => {
    const t = (m: Parameters<typeof formatAppMessage>[1]) =>
      formatAppMessage("en", m);
    // A newer engine's code arrives over the wire, outside the known union.
    const fromWire: DraftRuleWarning = JSON.parse(
      '{"code": "some_future_code", "message": "raw engine fallback"}',
    );
    const msg = draftRuleWarningMessage(fromWire, t);
    expect(msg).toBe("raw engine fallback");
  });
});
