// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import { SqlDialect, type FragmentSpec } from "@coa/control-plane-client";
import { metricBody } from "./MetricForm";

const FRAGMENT: FragmentSpec = { memberKey: "m.id" };
const DIALECT = { dialect: SqlDialect.TRINO, expression: "SELECT 1" };

// Editing a fragment metric in the form must not drop its fragment: update replaces the
// whole definition, so the body sent back has to carry the fragment unchanged.
describe("metricBody", () => {
  it("keeps a fragment metric's fragment and needs no expression", () => {
    expect(metricBody(FRAGMENT, [])).toEqual({ fragment: FRAGMENT });
  });

  it("refuses to give a fragment metric an expression too", () => {
    expect(metricBody(FRAGMENT, [DIALECT])).toHaveProperty("error");
  });

  it("builds an expression metric from its dialects", () => {
    expect(metricBody(undefined, [DIALECT])).toEqual({
      expression: { dialects: [DIALECT] },
    });
  });

  it("requires a dialect for an expression metric", () => {
    expect(metricBody(undefined, [])).toHaveProperty("error");
  });

  it("refuses an unknown stored dialect rather than silently dropping its expression", () => {
    expect(
      metricBody(undefined, [{ dialect: "oracle", expression: "SELECT 1" }]),
    ).toEqual({
      error: "Choose a supported SQL dialect for every expression.",
    });
  });
});
