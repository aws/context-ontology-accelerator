// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";

import { assertNoRetiredContextKeys } from "../../lib/context";

const node = (context: Record<string, unknown>) =>
  new cdk.App({ context }).node;

describe("retired context keys", () => {
  test("pass when none is set", () => {
    expect(() => assertNoRetiredContextKeys(node({}))).not.toThrow();
  });

  test.each([
    ["evaluate_api", "the governed-metrics API"],
    ["graph_sources", "graph sources"],
    ["metric_interchange", "metric interchange"],
    ["serve_evaluate_api_url", "serve's direct call to the metric API function"],
    ["serve_metric_transport", "serve's direct call to the metric API function"],
  ])("%s fails the synth with any value", (key, feature) => {
    for (const value of ["true", "false", "on", "off", "", false]) {
      expect(() => assertNoRetiredContextKeys(node({ [key]: value }))).toThrow(
        `${key} was removed: ${feature} is always on. Remove the setting.`,
      );
    }
  });
});
