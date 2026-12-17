// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";

import {
  AgentAccessPrerequisites,
  resolveAgentAccessEnabled,
} from "../../lib/context";

const ready: AgentAccessPrerequisites = {
  authorizationFoundation: true,
  registrationLifecycle: true,
  machineContextManager: true,
  edgeValidation: true,
  propagationProfile: true,
  securityObservability: true,
  technicalVerification: true,
  userAcceptanceReview: true,
};

const resolve = (
  value: unknown,
  prerequisites: AgentAccessPrerequisites = ready,
) =>
  resolveAgentAccessEnabled(
    new cdk.Stack(
      new cdk.App({
        context: value === undefined ? {} : { agent_access_enabled: value },
      }),
      "test-stack",
    ).node,
    prerequisites,
  );

describe("the standalone-agent capability gate", () => {
  it("defaults off", () => {
    expect(resolve(undefined)).toBe(false);
  });

  it("stays off when explicitly disabled", () => {
    expect(resolve("false")).toBe(false);
  });

  it("enables only when every code-owned prerequisite is ready", () => {
    expect(resolve("true")).toBe(true);
  });

  test.each(Object.keys(ready) as Array<keyof AgentAccessPrerequisites>)(
    "refuses enablement when %s is missing",
    (missing) => {
      expect(() => resolve("true", { ...ready, [missing]: false })).toThrow(
        new RegExp(`missing: ${missing}`),
      );
    },
  );
});
