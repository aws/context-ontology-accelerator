// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import { Annotations, Match } from "aws-cdk-lib/assertions";

import { warnOnHyphenatedPrefix } from "../../lib/context";

/**
 * Grants match a deployment's resources by name, `{prefix}-{env}-*` (`{prefix}_{env}_*` for Glue). The env name may
 * not contain a hyphen, but the prefix may, so prefix `coa` with env `dev` also matches prefix `coa-dev` with env `x`.
 * Synth says so when the prefix contains a hyphen, and goes on: a warning, not a refusal, until every deployment's
 * prefix is known.
 */

const stackWith = (resource_prefix?: string) => {
  const app = new cdk.App({
    context: resource_prefix === undefined ? {} : { resource_prefix },
  });
  const stack = new cdk.Stack(app, "test-stack");
  warnOnHyphenatedPrefix(stack);
  return stack;
};

describe("a hyphenated resource prefix", () => {
  test.each(["coa-dev", "my-project", "a-b-c"])(
    "%p synthesizes with one warning naming the overlap",
    (prefix) => {
      const warnings = Annotations.fromStack(stackWith(prefix)).findWarning(
        "*",
        Match.stringLikeRegexp(
          `resource_prefix "${prefix}" contains '-'.*another deployment`,
        ),
      );
      expect(warnings).toHaveLength(1);
    },
  );

  test.each([undefined, "coa", "scl", "myproject"])(
    "%p synthesizes with no such warning",
    (prefix) => {
      expect(
        Annotations.fromStack(stackWith(prefix)).findWarning(
          "*",
          Match.stringLikeRegexp("resource_prefix"),
        ),
      ).toEqual([]);
    },
  );
});
