// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as apigw from "aws-cdk-lib/aws-apigateway";
import * as apigwv2 from "aws-cdk-lib/aws-apigatewayv2";
import * as bedrockagentcore from "aws-cdk-lib/aws-bedrockagentcore";
import * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as elbv2 from "aws-cdk-lib/aws-elasticloadbalancingv2";
import * as lambda from "aws-cdk-lib/aws-lambda";

import { PRIVATE_PROBE_METADATA } from "../constructs/private-front-door-monitoring";
import { AGENTCORE_INVOKE_ACTION } from "../utils/agentcore-policy";
import { isOpenCidr } from "../utils/private-mode";
import { IConstruct } from "constructs";

/**
 * One private-mode rule: inspect a construct and return an error message if it
 * breaks the rule, or undefined if it is fine.
 */
export type PrivateModeRule = (node: IConstruct) => string | undefined;

/**
 * Fail the synth when a private-mode deployment would leave a public entry
 * point or drop a required lock (#1769, design §8 and §18 "Fail-closed checks").
 *
 * Registered only when `deployment_mode=private`, so public deployments are
 * never visited. The rules: no CloudFront distribution, internal load balancers
 * only, no open ingress, PRIVATE REST APIs only, no HTTP/WebSocket APIs, API
 * custom domains or function URLs, AgentCore VPC-only resource policies, JWT
 * authorizer and VPC mode, and the front door's probes and alarms present.
 *
 * Throws rather than raising an error annotation, like
 * {@link ReservedRoleNamePrefix}: an annotation is only fatal when the caller
 * synthesises with validation on, and `Template.fromStack` is not that caller.
 */
export class PrivateModeAspect implements cdk.IAspect {
  constructor(private readonly rules: readonly PrivateModeRule[] = []) {}

  public visit(node: IConstruct): void {
    for (const rule of this.rules) {
      const problem = rule(node);
      if (problem) {
        throw new Error(`Private mode: ${problem} (at ${node.node.path})`);
      }
    }
  }
}

/** Resolve an L1 property that an L2 may have set lazily. */
function resolved(node: IConstruct, value: unknown): unknown {
  return cdk.Stack.of(node).resolve(value);
}

function openIngress(rules: unknown): string | undefined {
  if (!Array.isArray(rules)) return undefined;
  for (const r of rules as Record<string, unknown>[]) {
    for (const cidr of [r.cidrIp, r.cidrIpv6, r.CidrIp, r.CidrIpv6]) {
      if (typeof cidr === "string" && isOpenCidr(cidr)) return cidr;
    }
  }
  return undefined;
}

/** No CloudFront: private mode has no edge entry point. */
export const noCloudFront: PrivateModeRule = (node) =>
  node instanceof cloudfront.CfnDistribution
    ? "a CloudFront distribution is a public entry point"
    : undefined;

/** Every load balancer is internal (an unset scheme means internet-facing). */
export const internalLoadBalancersOnly: PrivateModeRule = (node) => {
  if (!(node instanceof elbv2.CfnLoadBalancer)) return undefined;
  return resolved(node, node.scheme) === "internal"
    ? undefined
    : "load balancer is not internal";
};

/** No security group accepts traffic from anywhere. */
export const noOpenIngress: PrivateModeRule = (node) => {
  if (node instanceof ec2.CfnSecurityGroup) {
    const cidr = openIngress(resolved(node, node.securityGroupIngress));
    return cidr ? `security group allows ingress from ${cidr}` : undefined;
  }
  if (node instanceof ec2.CfnSecurityGroupIngress) {
    const cidr = openIngress([
      {
        cidrIp: resolved(node, node.cidrIp),
        cidrIpv6: resolved(node, node.cidrIpv6),
      },
    ]);
    return cidr ? `security group allows ingress from ${cidr}` : undefined;
  }
  return undefined;
};

/** Every REST API is PRIVATE. */
export const privateRestApisOnly: PrivateModeRule = (node) => {
  if (!(node instanceof apigw.CfnRestApi)) return undefined;
  const config = resolved(node, node.endpointConfiguration) as
    | { types?: unknown; Types?: unknown }
    | undefined;
  const types = config?.types ?? config?.Types;
  return Array.isArray(types) && types.length === 1 && types[0] === "PRIVATE"
    ? undefined
    : "REST API is not PRIVATE";
};

/** No API Gateway v2 (HTTP/WebSocket) APIs: they have no private endpoint type. */
export const noHttpApis: PrivateModeRule = (node) =>
  node instanceof apigwv2.CfnApi
    ? "an API Gateway HTTP or WebSocket API is a public entry point"
    : undefined;

/** No API Gateway custom domain names (v1 or v2): they are public. */
export const noApiCustomDomains: PrivateModeRule = (node) =>
  node instanceof apigw.CfnDomainName || node instanceof apigwv2.CfnDomainName
    ? "an API Gateway custom domain name is a public entry point"
    : undefined;

/** No Lambda function URLs (they are public HTTPS endpoints). */
export const noFunctionUrls: PrivateModeRule = (node) =>
  node instanceof lambda.CfnUrl
    ? "a Lambda function URL is a public entry point"
    : undefined;

interface PolicyStatementShape {
  Effect?: unknown;
  Principal?: unknown;
  Action?: unknown;
  Condition?: Record<string, Record<string, unknown>>;
}

/**
 * Parse a resolved resource policy. CDK renders a policy that holds tokens as
 * an `Fn::Join` of JSON text and token objects; each token sits inside a JSON
 * string value, so it is replaced by a placeholder naming the token, and equal
 * tokens get equal placeholders. Undefined when the policy does not parse.
 */
function parsePolicy(value: unknown): { Statement?: unknown } | undefined {
  let text: string | undefined;
  if (typeof value === "string") {
    text = value;
  } else if (value && typeof value === "object" && "Fn::Join" in value) {
    const join: unknown = Reflect.get(value, "Fn::Join");
    if (Array.isArray(join) && join[0] === "" && Array.isArray(join[1])) {
      const parts: unknown[] = join[1];
      text = parts
        .map((part) =>
          typeof part === "string"
            ? part
            : `__token:${JSON.stringify(part).replace(/[^A-Za-z0-9:.-]/g, "")}__`,
        )
        .join("");
    }
  }
  if (text === undefined) return undefined;
  try {
    const parsed: unknown = JSON.parse(text);
    return parsed !== null && typeof parsed === "object" ? parsed : undefined;
  } catch {
    return undefined;
  }
}

function actionsOf(statement: PolicyStatementShape): string[] {
  const a = statement.Action;
  if (typeof a === "string") return [a];
  return Array.isArray(a)
    ? a.filter((x): x is string => typeof x === "string")
    : [];
}

/**
 * The lock from `utils/agentcore-policy.ts`: an Allow for every principal on
 * the invoke actions when `aws:SourceVpce` equals an endpoint, and a Deny for
 * every principal on the same actions when it is not that same endpoint.
 */
function isVpceLock(policy: { Statement?: unknown } | undefined): boolean {
  const raw = policy?.Statement;
  const statements: PolicyStatementShape[] = Array.isArray(raw) ? raw : [];
  const covers = (s: PolicyStatementShape) =>
    s.Principal === "*" && actionsOf(s).includes(AGENTCORE_INVOKE_ACTION);
  const allowed = new Set<string>();
  for (const s of statements) {
    const v = s.Condition?.StringEquals?.["aws:SourceVpce"];
    if (s.Effect === "Allow" && covers(s) && v !== undefined) {
      allowed.add(JSON.stringify(v));
    }
  }
  return statements.some((s) => {
    if (s.Effect !== "Deny" || !covers(s)) return false;
    const denied = s.Condition?.StringNotEquals?.["aws:SourceVpce"];
    return denied !== undefined && allowed.has(JSON.stringify(denied));
  });
}

/**
 * Every AgentCore runtime is locked to a VPC endpoint: a resource policy on the
 * runtime and one on its DEFAULT endpoint, each allowing the invoke actions
 * only from one endpoint and denying them from any other (see `isVpceLock`
 * and `utils/agentcore-policy.ts`).
 */
export const runtimesLockedToVpce: PrivateModeRule = (node) => {
  if (!(node instanceof bedrockagentcore.CfnRuntime)) return undefined;
  const stack = cdk.Stack.of(node);
  const logicalId = stack.getLogicalId(node);
  let runtimePolicy = false;
  let endpointPolicy = false;
  for (const c of stack.node.findAll()) {
    if (!(c instanceof bedrockagentcore.CfnResourcePolicy)) continue;
    const arn = JSON.stringify(stack.resolve(c.resourceArn));
    if (!arn.includes(`"${logicalId}"`)) continue;
    if (!isVpceLock(parsePolicy(stack.resolve(c.policy)))) continue;
    if (arn.includes("/runtime-endpoint/DEFAULT")) endpointPolicy = true;
    else runtimePolicy = true;
  }
  if (!runtimePolicy)
    return "AgentCore runtime has no VPC-endpoint-only resource policy";
  if (!endpointPolicy)
    return "AgentCore runtime endpoint DEFAULT has no VPC-endpoint-only resource policy";
  return undefined;
};

/** Every AgentCore runtime checks a JWT (browser and MCP callers have no IAM identity). */
export const runtimesRequireJwt: PrivateModeRule = (node) => {
  if (!(node instanceof bedrockagentcore.CfnRuntime)) return undefined;
  const config = resolved(node, node.authorizerConfiguration) as
    | Record<string, unknown>
    | undefined;
  return config?.customJwtAuthorizer || config?.CustomJWTAuthorizer
    ? undefined
    : "AgentCore runtime has no JWT authorizer";
};

/**
 * Every AgentCore runtime runs in the VPC, so its calls to other runtimes
 * (MCP to Context Manager) leave through COA's endpoint and pass the lock.
 */
export const runtimesInVpc: PrivateModeRule = (node) => {
  if (!(node instanceof bedrockagentcore.CfnRuntime)) return undefined;
  const config = resolved(node, node.networkConfiguration) as
    | Record<string, unknown>
    | undefined;
  const mode = config?.networkMode ?? config?.NetworkMode;
  return mode === "VPC" ? undefined : "AgentCore runtime is not in VPC mode";
};

/**
 * The private ALB's stack carries both probes and the target-health alarms
 * (design §19.5), so monitoring cannot be dropped silently.
 */
export const frontDoorMonitored: PrivateModeRule = (node) => {
  if (!(node instanceof elbv2.CfnLoadBalancer)) return undefined;
  const stack = cdk.Stack.of(node);
  const probes = new Set<string>();
  let healthAlarms = 0;
  for (const c of stack.node.findAll()) {
    for (const m of c.node.metadata) {
      if (m.type === PRIVATE_PROBE_METADATA) probes.add(String(m.data));
    }
    if (
      c instanceof cloudwatch.CfnAlarm &&
      // A labelled metric renders in the Metrics form, not MetricName.
      JSON.stringify(stack.resolve([c.metricName, c.metrics])).includes(
        '"HealthyHostCount"',
      )
    ) {
      healthAlarms++;
    }
  }
  for (const probe of ["inside", "outside"]) {
    if (!probes.has(probe)) return `front door has no ${probe} probe`;
  }
  return healthAlarms >= 3
    ? undefined
    : "front door has no HealthyHostCount alarm for each target group";
};

/** The rules {@link PrivateModeAspect} enforces in private mode. */
export const PRIVATE_MODE_RULES: readonly PrivateModeRule[] = [
  noCloudFront,
  internalLoadBalancersOnly,
  noOpenIngress,
  privateRestApisOnly,
  noFunctionUrls,
  noHttpApis,
  noApiCustomDomains,
  runtimesLockedToVpce,
  runtimesRequireJwt,
  runtimesInVpc,
  frontDoorMonitored,
];
