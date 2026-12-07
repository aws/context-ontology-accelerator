// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";

import { contextFlag } from "../../lib/context";

/**
 * A CDK context flag reads only true or false, as a JSON boolean (cdk.json) or as the string "true" or "false" in
 * any case, trimmed (`-c key=value`, a deploy context file). Anything else fails the synth, naming the key: a loose
 * comparison read "0" or "off" as on for a negated flag, and "1" or "yes" as off for a guard such as deny_bedrock.
 */

const flag = (value: unknown, fallback: boolean) =>
  contextFlag(
    new cdk.Stack(
      new cdk.App({ context: value === undefined ? {} : { some_flag: value } }),
      "test-stack",
    ).node,
    "some_flag",
    fallback,
  );

describe("a CDK context flag", () => {
  test.each([
    ["true", true],
    ["false", false],
    ["True", true],
    [" FALSE ", false],
    [true, true],
    [false, false],
  ])("reads %p as %p", (value, expected) => {
    expect(flag(value, !expected)).toBe(expected);
  });

  test.each([true, false])(
    "reads an absent flag as its default, %p",
    (fallback) => {
      expect(flag(undefined, fallback)).toBe(fallback);
    },
  );

  test.each(["1", "0", "yes", "off", "maybe", ""])(
    "refuses %p at synth, naming the key",
    (value) => {
      expect(() => flag(value, false)).toThrow(
        /some_flag must be true or false/,
      );
    },
  );
});
