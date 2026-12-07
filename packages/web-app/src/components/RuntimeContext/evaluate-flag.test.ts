// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { evaluatePanelEnabled, type RuntimeContext } from "./index";

const BASE: RuntimeContext = {
  region: "us-east-1",
  authority: "https://issuer.example.com",
  clientId: "client-abc",
  oidcConfig: {
    authority: "https://issuer.example.com",
    clientId: "client-abc",
  },
};

// The switch is on only when runtime-config.json sets it to the JSON value true; off by default.
// A config read from JSON may hold a string where a boolean is declared, so those cases are parsed from JSON.
describe("the evaluatePanel switch", () => {
  it.each([
    ["no config", undefined, false],
    ["absent", BASE, false],
    [
      "the string true",
      { ...BASE, ...JSON.parse(`{"evaluatePanel": "true"}`) },
      false,
    ],
    ["false", { ...BASE, evaluatePanel: false }, false],
    ["true", { ...BASE, evaluatePanel: true }, true],
  ])("%s -> %s", (_, config, expected) => {
    expect(evaluatePanelEnabled(config)).toBe(expected);
  });
});
