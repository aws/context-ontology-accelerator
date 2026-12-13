// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { formatAppMessage } from "../../i18n/appMessages";
import type { AppTranslate } from "../../i18n/LocaleProvider";
import {
  componentPhrase,
  countText,
  groupLabel,
  groupLineText,
  shaclRulesLabel,
  skipReasonText,
} from "./shacl-summary";
import { formatStepDetail } from "./RationalePanel/format-step-detail";

const ja: AppTranslate = (m, v) => formatAppMessage("ja", m, v);

describe("plain-language rule-validation text", () => {
  it("names the failure, not the SHACL component", () => {
    expect(componentPhrase("InConstraintComponent")).toBe(
      "not an allowed value",
    );
    expect(
      componentPhrase("http://www.w3.org/ns/shacl#SPARQLConstraintComponent"),
    ).toBe("breaks a cross-field rule");
    expect(componentPhrase("SomethingNewConstraintComponent")).toBe(
      "breaks a rule",
    );
    expect(componentPhrase("")).toBe("breaks a rule");
  });

  it("labels a group by the property, without shape plumbing", () => {
    expect(groupLabel("OrderShape.orders_status")).toBe("orders_status");
    expect(groupLabel("CancelledTotalsShape")).toBe("cross-field rule");
    expect(groupLabel("cross-field rule")).toBe("cross-field rule");
    expect(groupLabel("shacl_rules:cross-field rule 2")).toBe(
      "cross-field rule 2",
    );
    expect(groupLabel("shacl_rules:CancelledTotalsShape")).toBe(
      "cross-field rule",
    );
    expect(groupLabel("cross-field rule 2", ja)).toBe("フィールド間ルール 2");
    expect(groupLabel("RefResolvedShape", ja)).toBe("フィールド間ルール");
    expect(groupLabel("orders_status")).toBe("orders_status");
    expect(
      groupLineText(
        {
          label: "OrderShape.orders_status",
          component: "InConstraintComponent",
          rowCount: 7,
        },
        "row",
      ),
    ).toBe("orders_status: 7 rows — not an allowed value");
    expect(
      groupLineText({ label: "X", component: "", rowCount: 1 }, "instance"),
    ).toBe("X: 1 instance — breaks a rule");
  });

  it("pluralizes and joins rule counts", () => {
    expect(countText(1, "row")).toBe("1 row");
    expect(countText(1200, "row")).toBe(`${(1200).toLocaleString()} rows`);
    expect(shaclRulesLabel({ constraintsChecked: 3, rulesChecked: 1 })).toBe(
      "3 value rules and 1 cross-field rule",
    );
    expect(shaclRulesLabel({ constraintsChecked: 0, rulesChecked: 0 })).toBe(
      "rules",
    );
  });

  it("reports rule counts alongside violations", () => {
    expect(
      formatStepDetail({
        step: "shacl_validate",
        detail: {
          rowsValidated: 7,
          violationCount: 8,
          constraintsChecked: 3,
          rulesChecked: 1,
        },
      }),
    ).toBe(
      "8 rule warnings across 7 rows (rows still returned); 3 value rules and 1 cross-field rule checked.",
    );
  });

  it("renders the step, groups and skip reasons in Japanese", () => {
    const step = formatStepDetail(
      {
        step: "shacl_validate",
        detail: {
          rowsValidated: 7,
          violationCount: 8,
          constraintsChecked: 3,
          rulesChecked: 1,
        },
      },
      ja,
    );
    const line = groupLineText(
      {
        label: "orders_status",
        component: "InConstraintComponent",
        rowCount: 7,
      },
      "row",
      ja,
    );
    const skip = formatStepDetail(
      { step: "shacl_validate", detail: { skipReason: "validator_error" } },
      ja,
    );
    const blocking = formatStepDetail(
      { step: "shacl_blocking", detail: { rowsWithheld: 1, rowsReturned: 6 } },
      ja,
    );
    for (const text of [
      step,
      line.replace("orders_status", ""),
      skip,
      blocking,
    ]) {
      expect(text).not.toMatch(/[A-Za-z]{3,}/);
    }
    // An unknown reason (a newer server) reads as a plain skip, never the raw id.
    expect(skipReasonText("unknown_reason", {}, ja)).toBe(
      "検証はスキップされました",
    );
  });
});
