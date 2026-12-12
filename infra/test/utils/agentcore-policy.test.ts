// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import { Template } from "aws-cdk-lib/assertions";

import {
  addVpceOnlyRuntimePolicies,
  runtimeEndpointArn,
  vpceOnlyRuntimePolicy,
} from "../../lib/utils/agentcore-policy";

// AgentCore VPC-endpoint-only resource policies (#1769, MR5).

const ARN = "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/cm-abc";
const VPCE = "vpce-0123456789abcdef0";

describe("vpceOnlyRuntimePolicy", () => {
  it("matches the policy tested in the spike", () => {
    expect(vpceOnlyRuntimePolicy(ARN, VPCE)).toEqual({
      Version: "2012-10-17",
      Statement: [
        {
          Sid: "AllowViaCoaVpce",
          Effect: "Allow",
          Principal: "*",
          Action: "bedrock-agentcore:InvokeAgentRuntime*",
          Resource: ARN,
          Condition: { StringEquals: { "aws:SourceVpce": VPCE } },
        },
        {
          Sid: "DenyOutsideCoaVpce",
          Effect: "Deny",
          Principal: "*",
          Action: "bedrock-agentcore:InvokeAgentRuntime*",
          Resource: ARN,
          Condition: { StringNotEquals: { "aws:SourceVpce": VPCE } },
        },
      ],
    });
  });

  it("names the DEFAULT endpoint", () => {
    expect(runtimeEndpointArn(ARN)).toBe(`${ARN}/runtime-endpoint/DEFAULT`);
  });
});

describe("addVpceOnlyRuntimePolicies", () => {
  it("adds a runtime and an endpoint policy, endpoint after runtime", () => {
    const stack = new cdk.Stack();
    const [runtime, endpoint] = addVpceOnlyRuntimePolicies(
      stack,
      "Cm",
      ARN,
      VPCE,
    );
    const t = Template.fromStack(stack);
    t.resourceCountIs("AWS::BedrockAgentCore::ResourcePolicy", 2);
    t.hasResourceProperties("AWS::BedrockAgentCore::ResourcePolicy", {
      ResourceArn: ARN,
    });
    t.hasResourceProperties("AWS::BedrockAgentCore::ResourcePolicy", {
      ResourceArn: `${ARN}/runtime-endpoint/DEFAULT`,
    });
    const endpointRes = t.toJSON().Resources[stack.getLogicalId(endpoint)];
    expect(endpointRes.DependsOn).toContain(stack.getLogicalId(runtime));
  });
});
