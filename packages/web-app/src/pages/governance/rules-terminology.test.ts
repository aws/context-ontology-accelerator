// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

// The business term is "rule". Guard the Rules surfaces so "check" doesn't creep
// back into user-facing copy as a noun. Verb uses ("Check again", "check back in
// a moment", "checked automatically") are fine and allow-listed.
const FILES = [
  "pages/governance/RulesPage.tsx",
  "pages/governance/RulesForm.tsx",
  "pages/governance/RulesHelpPanel.tsx",
  "pages/governance/draftRuleWarnings.ts",
  "components/Chat/shacl-summary.ts",
];
const VERB_USES =
  /\b(Check again|check again|check back|checked|checking|checks what|check the rule definition|rows to check)\b/g;

function userStrings(source: string): string[] {
  // Double-quoted string literals that read as prose (contain a space).
  return [...source.matchAll(/"((?:[^"\\\n]|\\.)*)"/g)]
    .map((m) => m[1])
    .filter((s) => s.includes(" "));
}

describe("Rules terminology", () => {
  it.each(FILES)("%s uses 'rule', not 'check', in user-facing copy", (file) => {
    const source = readFileSync(resolve(__dirname, "../..", file), "utf8");
    const offenders = userStrings(source).filter(
      (s) =>
        /\bchecks?\b/i.test(s.replace(VERB_USES, "")) ||
        // The rename's classic slip: "A rule is a rule …".
        /\brule is a rule\b/i.test(s),
    );
    expect(offenders).toEqual([]);
  });

  it("the nav and routes say Rules", () => {
    const app = readFileSync(resolve(__dirname, "../..", "App.tsx"), "utf8");
    expect(app).toContain('text: t("Rules")');
    expect(app).toContain("/governance/rules");
    expect(app).not.toContain('text: t("Checks")');
  });
});
