// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import { Annotations, Match } from "aws-cdk-lib/assertions";

import { resolveContext, warnOnHyphenatedEnv } from "../../lib/context";

/**
 * The environment's grants match its resources by name, `{prefix}-{env}-*` (the metric API's S3 buckets and Athena
 * workgroups). An environment named `dev-x` would be matched by `dev`'s grants. An existing deployment may have such a
 * name, so synth accepts it and warns.
 */

const resolve = (env: string) =>
  resolveContext(
    new cdk.Stack(new cdk.App({ context: { env } }), "test-stack").node,
  );

describe("the environment name", () => {
  test.each(["dev", "beta", "tst", "pentest", "demo", "prod", "staging2"])(
    "%p is accepted",
    (env) => {
      expect(resolve(env).envName).toBe(env);
    },
  );

  test("a non-string env set in cdk.json is used as before", () => {
    expect(resolve(2 as unknown as string).envName).toBe(2);
  });

  test.each(["dev-x", "dev-", "-dev", "my-env"])(
    "%p is accepted at synth with a warning: another environment's '{prefix}-{env}-*' grants would match it",
    (env) => {
      const stack = new cdk.Stack(
        new cdk.App({ context: { env } }),
        "test-stack",
      );
      expect(resolveContext(stack.node).envName).toBe(env);
      warnOnHyphenatedEnv(stack);
      Annotations.fromStack(stack).hasWarning(
        "*",
        Match.stringLikeRegexp(`env "${env}" contains '-'`),
      );
    },
  );

  test("an env name without '-' gets no warning", () => {
    const stack = new cdk.Stack(
      new cdk.App({ context: { env: "dev" } }),
      "test-stack",
    );
    warnOnHyphenatedEnv(stack);
    Annotations.fromStack(stack).hasNoWarning("*", Match.anyValue());
  });
});
