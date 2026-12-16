// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as bedrockagentcore from "aws-cdk-lib/aws-bedrockagentcore";
import { Construct } from "constructs";

/**
 * Every invoke action (InvokeAgentRuntime, InvokeAgentRuntimeForUser and any
 * later invoke variant). Control-plane actions are left out on purpose:
 * CloudFormation updates the runtime without going through the endpoint.
 */
export const AGENTCORE_INVOKE_ACTION = "bedrock-agentcore:InvokeAgentRuntime*";

/** ARN of a runtime's DEFAULT endpoint, which carries its own resource policy. */
export function runtimeEndpointArn(runtimeArn: string): string {
  return `${runtimeArn}/runtime-endpoint/DEFAULT`;
}

/**
 * Resource policy that lets a runtime (or its endpoint) be invoked only
 * through one VPC endpoint (#1769, design §8; tested in spike round 1 and 4).
 *
 * `Principal: "*"` is required: browser and MCP callers carry a JWT, not an IAM
 * identity, and the runtime's JWT authorizer still checks every call. The
 * explicit Deny keeps the public AgentCore endpoint out even for a caller
 * with a valid token or an IAM grant.
 */
export function vpceOnlyRuntimePolicy(
  resourceArn: string,
  vpcEndpointId: string,
): Record<string, unknown> {
  return {
    Version: "2012-10-17",
    Statement: [
      {
        Sid: "AllowViaCoaVpce",
        Effect: "Allow",
        Principal: "*",
        Action: AGENTCORE_INVOKE_ACTION,
        Resource: resourceArn,
        Condition: { StringEquals: { "aws:SourceVpce": vpcEndpointId } },
      },
      {
        Sid: "DenyOutsideCoaVpce",
        Effect: "Deny",
        Principal: "*",
        Action: AGENTCORE_INVOKE_ACTION,
        Resource: resourceArn,
        Condition: { StringNotEquals: { "aws:SourceVpce": vpcEndpointId } },
      },
    ],
  };
}

/**
 * Lock a runtime to one VPC endpoint: a resource policy on the runtime and one
 * on its DEFAULT endpoint (AgentCore checks both). The endpoint policy is
 * created after the runtime policy, as in the spike.
 */
export function addVpceOnlyRuntimePolicies(
  scope: Construct,
  id: string,
  runtimeArn: string,
  vpcEndpointId: string,
): [bedrockagentcore.CfnResourcePolicy, bedrockagentcore.CfnResourcePolicy] {
  const endpointArn = runtimeEndpointArn(runtimeArn);
  const runtimePolicy = new bedrockagentcore.CfnResourcePolicy(
    scope,
    `${id}VpceOnlyPolicy`,
    {
      resourceArn: runtimeArn,
      policy: JSON.stringify(vpceOnlyRuntimePolicy(runtimeArn, vpcEndpointId)),
    },
  );
  const endpointPolicy = new bedrockagentcore.CfnResourcePolicy(
    scope,
    `${id}EndpointVpceOnlyPolicy`,
    {
      resourceArn: endpointArn,
      policy: JSON.stringify(vpceOnlyRuntimePolicy(endpointArn, vpcEndpointId)),
    },
  );
  endpointPolicy.addDependency(runtimePolicy);
  return [runtimePolicy, endpointPolicy];
}
