// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, it, expect } from "vitest";
import { confidenceOf } from "./Playground";

describe("confidenceOf", () => {
  it("passes a missing confidence on as missing, not as 0", () => {
    expect(confidenceOf(undefined)).toBeUndefined();
    expect(confidenceOf({})).toBeUndefined();
    expect(confidenceOf({ confidence: {} })).toBeUndefined();
  });

  it("passes a score on unchanged (the bubble clamps it)", () => {
    expect(confidenceOf({ confidence: { score: 0.4 } })).toBe(0.4);
    expect(confidenceOf({ confidence: { score: 0 } })).toBe(0);
  });
});
