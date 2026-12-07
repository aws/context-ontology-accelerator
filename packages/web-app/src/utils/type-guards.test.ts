// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { isOneOf, isRecord } from "./type-guards";

describe("type guards", () => {
  it.each([
    [{}, true],
    [{ a: 1 }, true],
    [null, false],
    [[], false],
    ["x", false],
    [undefined, false],
  ])("isRecord(%o) is %s", (value, expected) => {
    expect(isRecord(value)).toBe(expected);
  });

  it("isOneOf accepts only the listed values", () => {
    const formats = ["json", "yaml"];
    expect(isOneOf(formats, "yaml")).toBe(true);
    expect(isOneOf(formats, "YAML")).toBe(false);
    expect(isOneOf(formats, undefined)).toBe(false);
  });
});
