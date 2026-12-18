// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// The rule-validation trace names each rule it applied (detail.rulesApplied) and
// labels a violation group by the rule's name. Traces recorded before rule names
// were published carry neither and must read exactly as before.

import { describe, expect, it } from "vitest";
import type { TraceStep } from "@app-types";
import { formatAppMessage } from "../../i18n/appMessages";
import type { AppTranslate } from "../../i18n/LocaleProvider";
import {
  getShaclSummary,
  groupLineText,
  groupViolations,
  ruleLineText,
  rulesHeadingText,
} from "./shacl-summary";

function validate(
  detail: Record<string, unknown>,
  extra: Partial<TraceStep> = {},
): TraceStep {
  return {
    step: "shacl_validate",
    status: "success",
    durationMs: 5,
    detail,
    ...extra,
  };
}

const TUITION = "Permitted use must match trust tuition permission";
const STATUS = "Order status is a known value";

describe("getShaclSummary — rules applied", () => {
  it("lists every named rule with its result, sorted by name", () => {
    const s = getShaclSummary([
      validate({
        rulesApplied: [
          { name: TUITION, result: "violated" },
          { name: STATUS, result: "passed" },
        ],
        rulesAppliedCount: 2,
      }),
    ]);
    expect(s?.rules).toEqual([
      { name: STATUS, result: "passed" },
      { name: TUITION, result: "violated" },
    ]);
    expect(s?.rulesTotal).toBe(2);
  });

  it("keeps the worst result for a rule named by several steps", () => {
    const s = getShaclSummary([
      validate({ rulesApplied: [{ name: STATUS, result: "passed" }] }),
      validate({ rulesApplied: [{ name: STATUS, result: "not_checked" }] }),
      validate({ rulesApplied: [{ name: STATUS, result: "passed" }] }),
      validate({ rulesApplied: [{ name: TUITION, result: "not_checked" }] }),
      validate({ rulesApplied: [{ name: TUITION, result: "violated" }] }),
    ]);
    expect(s?.rules).toEqual([
      { name: STATUS, result: "not_checked" },
      { name: TUITION, result: "violated" },
    ]);
  });

  it("marks a rule violated from its violation group when rulesApplied is absent", () => {
    const s = getShaclSummary([
      validate({
        violationCount: 1,
        violationsByGroup: [
          {
            shape: "x",
            component: "SPARQLConstraintComponent",
            rowCount: 1,
            rule: TUITION,
          },
        ],
      }),
    ]);
    expect(s?.rules).toEqual([{ name: TUITION, result: "violated" }]);
  });

  it("reports the true total when the backend capped the list", () => {
    const rulesApplied = Array.from({ length: 50 }, (_, i) => ({
      name: `Rule ${String(i).padStart(2, "0")}`,
      result: "passed",
    }));
    const s = getShaclSummary([
      validate({ rulesApplied, rulesAppliedCount: 63 }),
    ]);
    expect(s?.rules).toHaveLength(50);
    expect(s?.rulesTotal).toBe(63);
  });

  it("adds up what each capped step counted but did not list", () => {
    const capped = (prefix: string) =>
      validate({
        rulesApplied: Array.from({ length: 50 }, (_, i) => ({
          name: `${prefix} ${String(i).padStart(2, "0")}`,
          result: "passed",
        })),
        rulesAppliedCount: 60,
      });
    const s = getShaclSummary([capped("Constraint"), capped("Graph")]);
    expect(s?.rules).toHaveLength(50);
    expect(s?.rulesTotal).toBe(120);
  });

  it("ignores malformed entries", () => {
    const s = getShaclSummary([
      validate({
        rulesApplied: [
          null,
          "text",
          { name: 7, result: "passed" },
          { name: "", result: "passed" },
          { name: "No result" },
          { name: "Odd result", result: "maybe" },
          { name: STATUS, result: "passed" },
        ],
      }),
    ]);
    expect(s?.rules).toEqual([{ name: STATUS, result: "passed" }]);
  });

  it("has no rules for a trace recorded before rule names were published", () => {
    const s = getShaclSummary([
      validate({ violationCount: 0, rulesChecked: 2 }),
    ]);
    expect(s?.rules).toEqual([]);
    expect(s?.rulesTotal).toBe(0);
  });
});

describe("violation groups carry the rule name", () => {
  it("labels a group by its rule instead of the generic cross-field label", () => {
    const line = groupLineText(
      {
        label: "shacl_rules:cross-field rule",
        component: "SPARQLConstraintComponent",
        rowCount: 1,
        rule: TUITION,
      },
      "instance",
    );
    expect(line).toBe(`${TUITION}: 1 instance — breaks a cross-field rule`);
  });

  it("reads exactly as before when the group has no rule name", () => {
    const line = groupLineText(
      {
        label: "shacl_rules:cross-field rule",
        component: "SPARQLConstraintComponent",
        rowCount: 1,
      },
      "instance",
    );
    expect(line).toBe(
      "cross-field rule: 1 instance — breaks a cross-field rule",
    );
  });

  it("keeps two rules on one property apart when grouping raw warnings", () => {
    const groups = groupViolations([
      { row: 0, shape: "a", message: "m", component: "C", rule: "One" },
      { row: 1, shape: "a", message: "m", component: "C", rule: "Two" },
      { row: 2, shape: "a", message: "m", component: "C", rule: "Two" },
    ]);
    expect(groups.map((g) => [g.rule, g.rowCount])).toEqual([
      ["Two", 2],
      ["One", 1],
    ]);
  });

  it("merges the groups of two steps by rule", () => {
    const group = (rule: string, rowCount: number) => ({
      shape: "a",
      component: "C",
      rowCount,
      rule,
    });
    const s = getShaclSummary([
      validate({ violationCount: 1, violationsByGroup: [group("One", 1)] }),
      validate({
        violationCount: 3,
        violationsByGroup: [group("One", 2), group("Two", 1)],
      }),
    ]);
    expect(s?.groups.map((g) => [g.rule, g.rowCount])).toEqual([
      ["One", 3],
      ["Two", 1],
    ]);
  });
});

describe("a namespace-graph check run twice in one trace", () => {
  const group = (rowCount: number) => ({
    shape: "shacl_rules:cross-field rule",
    component: "SPARQLConstraintComponent",
    rowCount,
    rule: TUITION,
  });
  const graphStep = (violationCount: number) =>
    validate({
      source: "tier3-graph",
      instancesValidated: 28,
      violationCount,
      violationsByGroup: [group(violationCount)],
      rulesApplied: [{ name: TUITION, result: "violated" }],
    });

  it("counts the same flagged instance once", () => {
    const s = getShaclSummary([graphStep(1), graphStep(1)]);
    expect(s?.violationCount).toBe(1);
    expect(s?.groups.map((g) => g.rowCount)).toEqual([1]);
    expect(s && ruleLineText(s.rules[0], s.unit, s.groups)).toBe(
      `${TUITION} — 1 instance flagged`,
    );
  });

  it("keeps the pass that found the most", () => {
    expect(getShaclSummary([graphStep(1), graphStep(3)])?.violationCount).toBe(
      3,
    );
  });

  it("still adds a result-row check to the graph check", () => {
    const rows = validate({ rowsValidated: 5, violationCount: 2 });
    expect(
      getShaclSummary([graphStep(1), rows, graphStep(1)])?.violationCount,
    ).toBe(3);
  });
});

describe("rule lines", () => {
  const groups = [
    { label: "x", component: "C", rowCount: 2, rule: TUITION },
    { label: "y", component: "C", rowCount: 1, rule: TUITION },
  ];

  it("reads passed, not checked and flagged rules in plain words", () => {
    expect(
      ruleLineText({ name: STATUS, result: "passed" }, "row", groups),
    ).toBe(`${STATUS} — passed`);
    expect(
      ruleLineText({ name: STATUS, result: "not_checked" }, "row", groups),
    ).toBe(`${STATUS} — not checked (a column it reads was not returned)`);
    expect(
      ruleLineText({ name: TUITION, result: "violated" }, "instance", groups),
    ).toBe(`${TUITION} — 3 instances flagged`);
    expect(
      ruleLineText({ name: TUITION, result: "violated" }, "row", undefined),
    ).toBe(`${TUITION} — flagged`);
  });

  it("says how many more rules are not listed", () => {
    expect(rulesHeadingText(3, 3)).toBe("Rules checked:");
    expect(rulesHeadingText(3, 1200)).toBe("Rules checked (+1,197 more):");
  });
});

describe("rule lines in Japanese", () => {
  const ja: AppTranslate = (m, v) => formatAppMessage("ja", m, v);

  it("translates every state, the heading and the group line", () => {
    const text = [
      ruleLineText({ name: STATUS, result: "passed" }, "row", undefined, ja),
      ruleLineText(
        { name: STATUS, result: "not_checked" },
        "row",
        undefined,
        ja,
      ),
      ruleLineText({ name: TUITION, result: "violated" }, "row", undefined, ja),
      rulesHeadingText(1, 1, ja),
      rulesHeadingText(1, 3, ja),
    ].join("\n");
    expect(text).toContain(`${STATUS} — 合格`);
    expect(text).toContain("未検証");
    expect(text).toContain(`${TUITION} — 違反`);
    expect(text).toContain("検証されたルール");
    expect(text).not.toMatch(/passed|flagged|not checked|Rules checked/);
  });
});
