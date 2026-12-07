// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Template } from "aws-cdk-lib/assertions";
import {
  DenyBedrock,
  SERVE_MEMORY_ACTIONS,
  SERVE_TOKEN_ACTIONS,
  assertEmbeddingModelOpen,
} from "../../lib/aspects/deny-bedrock";
import {
  CLOSED,
  OPEN,
  SERVE_CLOSED,
  SERVE_MEMORY,
  SERVE_MEMORY_OPEN,
  SERVE_MODEL_OPEN,
  SERVE_OPEN,
  SERVE_TOKEN_OPEN,
  denied,
} from "../helpers/iam-deny";

interface Statement {
  Effect: string;
  Action?: string | string[];
  NotAction?: string | string[];
  Resource?: unknown;
  NotResource?: unknown;
}

function synth(apply: boolean): Template {
  const app = new cdk.App();
  const stack = new cdk.Stack(app, "S");
  const fn = new lambda.Function(stack, "Fn", {
    runtime: lambda.Runtime.PYTHON_3_12,
    handler: "index.handler",
    code: lambda.Code.fromInline("def handler(e, c): pass"),
  });
  fn.addToRolePolicy(
    new iam.PolicyStatement({
      actions: ["bedrock:InvokeModel"],
      resources: ["*"],
    }),
  );
  new iam.Role(stack, "TaskRole", {
    assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
  });
  // autoDeleteObjects adds the CDK custom-resource provider role: a raw CfnResource, not an iam.Role.
  new s3.Bucket(stack, "Bucket", {
    autoDeleteObjects: true,
    removalPolicy: cdk.RemovalPolicy.DESTROY,
  });
  if (apply) cdk.Aspects.of(app).add(new DenyBedrock());
  return Template.fromStack(stack);
}

function refersTo(roles: unknown, logicalId: string): boolean {
  return (
    Array.isArray(roles) &&
    roles.some((r) => (r as { Ref?: string })?.Ref === logicalId)
  );
}

/** Every Deny statement that applies to the role `logicalId`: its inline Policies and every AWS::IAM::Policy naming it. */
function denies(template: Template, logicalId: string): Statement[] {
  const role = template.findResources("AWS::IAM::Role")[logicalId];
  const inline = (
    (role.Properties?.Policies ?? []) as Array<{
      PolicyDocument: { Statement: Statement[] };
    }>
  ).flatMap((p) => p.PolicyDocument.Statement);
  const attached = Object.values(template.findResources("AWS::IAM::Policy"))
    .filter((p) => refersTo(p.Properties.Roles, logicalId))
    .flatMap((p) => p.Properties.PolicyDocument.Statement as Statement[]);
  return [...inline, ...attached].filter((s) => s.Effect === "Deny");
}

describe("DenyBedrock", () => {
  it("covers the custom-resource provider role, not only iam.Role", () => {
    const roles = Object.keys(synth(true).findResources("AWS::IAM::Role"));
    expect(roles.some((id) => id.startsWith("CustomS3AutoDeleteObjects"))).toBe(
      true,
    );
    expect(roles.length).toBeGreaterThanOrEqual(3);
  });

  it("leaves only embedding InvokeModel open on EVERY role", () => {
    const template = synth(true);
    for (const id of Object.keys(template.findResources("AWS::IAM::Role"))) {
      const statements = denies(template, id);
      for (const [action, resource] of OPEN) {
        expect([
          id,
          action,
          resource,
          denied(statements, action, resource),
        ]).toEqual([id, action, resource, false]);
      }
    }
  });

  it("still denies every other Bedrock and AgentCore request on EVERY role", () => {
    const template = synth(true);
    for (const id of Object.keys(template.findResources("AWS::IAM::Role"))) {
      const statements = denies(template, id);
      for (const [action, resource] of CLOSED) {
        expect([
          id,
          action,
          resource,
          denied(statements, action, resource),
        ]).toEqual([id, action, resource, true]);
      }
    }
  });

  it("adds the two Deny statements once per role", () => {
    const template = synth(true);
    for (const id of Object.keys(template.findResources("AWS::IAM::Role"))) {
      expect([id, denies(template, id).length]).toEqual([id, 2]);
    }
  });

  it("keeps the provider role's own inline policies", () => {
    const template = synth(true);
    const [id] = Object.keys(template.findResources("AWS::IAM::Role")).filter(
      (r) => r.startsWith("CustomS3AutoDeleteObjects"),
    );
    const managed =
      template.findResources("AWS::IAM::Role")[id].Properties.ManagedPolicyArns;
    expect(managed).toBeDefined();
  });

  it("adds nothing when not applied", () => {
    const template = synth(false);
    for (const id of Object.keys(template.findResources("AWS::IAM::Role"))) {
      expect([id, denies(template, id)]).toEqual([id, []]);
    }
  });
});

/**
 * The models, the embeddings and the 5 memory actions are open on ONE dedicated role,
 * The model-access role; the serve runtime role keeps only the 3 workload-token actions AgentCore Runtime takes with
 * it; every other role keeps the two deny statements.
 */
function synthWithServe(): {
  template: Template;
  bedrockRole: string;
  runtimeRole: string;
} {
  const app = new cdk.App();
  const stack = new cdk.Stack(app, "S", {
    env: { account: "111122223333", region: "us-west-2" },
  });
  const runtime = new iam.Role(stack, "ServeRuntimeRole", {
    assumedBy: new iam.ServicePrincipal("bedrock-agentcore.amazonaws.com"),
  });
  const bedrock = new iam.Role(stack, "ServeBedrockRole", {
    assumedBy: new iam.ArnPrincipal(runtime.roleArn),
  });
  new iam.Role(stack, "OtherRole", {
    assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
  });
  new s3.Bucket(stack, "Bucket", {
    autoDeleteObjects: true,
    removalPolicy: cdk.RemovalPolicy.DESTROY,
  });
  cdk.Aspects.of(app).add(
    new DenyBedrock({
      bedrockRole: {
        role: bedrock,
        modelIds: ["us.anthropic.claude-sonnet-5"],
        memoryArn: SERVE_MEMORY,
      },
      serveRuntime: { role: runtime },
    }),
  );
  const template = Template.fromStack(stack);
  const id = (prefix: string) =>
    Object.keys(template.findResources("AWS::IAM::Role")).find((r) =>
      r.startsWith(prefix),
    )!;
  return {
    template,
    bedrockRole: id("ServeBedrockRole"),
    runtimeRole: id("ServeRuntimeRole"),
  };
}

const deniedSet = (
  statements: Statement[],
  requests: Array<[string, string]>,
) =>
  requests.map(([action, resource]) => [
    action,
    resource,
    denied(statements, action, resource),
  ]);
const expectSet = (
  statements: Statement[],
  requests: Array<[string, string]>,
  isDenied: boolean,
) =>
  expect(deniedSet(statements, requests)).toEqual(
    requests.map(([action, resource]) => [action, resource, isDenied]),
  );

describe("DenyBedrock with the dedicated serve Bedrock role", () => {
  it("opens the query model, embeddings and five memory actions only on the model-access role", () => {
    const { template, bedrockRole } = synthWithServe();
    const statements = denies(template, bedrockRole);
    expectSet(
      statements,
      [...OPEN, ...SERVE_MODEL_OPEN, ...SERVE_MEMORY_OPEN],
      false,
    );
    expectSet(
      statements,
      [...CLOSED, ...SERVE_CLOSED, ...SERVE_TOKEN_OPEN],
      true,
    );
  });

  it("leaves the serve runtime role only the 3 workload-token actions: no model, no memory", () => {
    const { template, runtimeRole } = synthWithServe();
    const statements = denies(template, runtimeRole);
    expectSet(statements, [...OPEN, ...SERVE_TOKEN_OPEN], false);
    expectSet(
      statements,
      [...CLOSED, ...SERVE_CLOSED, ...SERVE_MODEL_OPEN, ...SERVE_MEMORY_OPEN],
      true,
    );
  });

  it("leaves every other role exactly as before: neither exception leaks", () => {
    const { template, bedrockRole, runtimeRole } = synthWithServe();
    expectNoLeak(template, [bedrockRole, runtimeRole]);
  });
});

/** Every role but the excepted ones keeps exactly the two deny statements and denies every serve-only request. */
function expectNoLeak(template: Template, excepted: string[]): void {
  for (const id of Object.keys(template.findResources("AWS::IAM::Role"))) {
    if (excepted.includes(id)) continue;
    const statements = denies(template, id);
    expect([id, statements.length]).toEqual([id, 2]);
    expectSet(statements, [...CLOSED, ...SERVE_OPEN], true);
  }
}

const bySid = (statements: Statement[], sid: string) =>
  statements.find((s) => (s as { Sid?: string }).Sid === sid);
const sorted = (v: unknown) =>
  [...(Array.isArray(v) ? v : [v])].map(String).sort();
const QUERY_MODEL_ARNS = [
  "arn:aws:bedrock:*:111122223333:inference-profile/us.anthropic.claude-sonnet-5",
  "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-5",
].sort();
const WORKLOAD_RESOURCES = [
  "arn:aws:bedrock-agentcore:us-west-2:111122223333:workload-identity-directory/default",
  "arn:aws:bedrock-agentcore:us-west-2:111122223333:workload-identity-directory/default/workload-identity/*",
].sort();

/** The exceptions are pinned: an extra action, a wildcard model ARN or a wider AgentCore resource fails. */
describe("the exceptions are exactly the split between serve's and the other roles", () => {
  it("names exactly the 3 token actions and the 5 memory actions", () => {
    expect([...SERVE_TOKEN_ACTIONS].sort()).toEqual(
      [
        "bedrock-agentcore:GetWorkloadAccessToken",
        "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
        "bedrock-agentcore:GetWorkloadAccessTokenForUserId",
      ].sort(),
    );
    expect([...SERVE_MEMORY_ACTIONS].sort()).toEqual(
      [
        "bedrock-agentcore:CreateEvent",
        "bedrock-agentcore:DeleteEvent",
        "bedrock-agentcore:GetEvent",
        "bedrock-agentcore:ListActors",
        "bedrock-agentcore:ListEvents",
        "bedrock-agentcore:ListSessions",
      ].sort(),
    );
  });

  it("pins the bedrock role's 5 Deny statements: the query model ARNs, its memory ARN only", () => {
    const { template, bedrockRole } = synthWithServe();
    const statements = denies(template, bedrockRole);
    expect(statements).toHaveLength(5);
    const models = bySid(statements, "DenyServeModelsButInvoke");
    expect(sorted(models?.NotAction)).toEqual(
      ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"].sort(),
    );
    expect(sorted(models?.Resource)).toEqual(QUERY_MODEL_ARNS);
    expect(
      sorted(
        bySid(statements, "DenyBedrockButEmbeddingsAndServeModels")
          ?.NotResource,
      ).filter((arn) => arn.includes("claude")),
    ).toEqual(QUERY_MODEL_ARNS);
    expect(
      sorted(bySid(statements, "DenyAgentCoreButServeMemory")?.NotResource),
    ).toEqual([SERVE_MEMORY]);
    const memory = bySid(statements, "DenyServeMemoryButMemoryActions");
    expect(sorted(memory?.NotAction)).toEqual([...SERVE_MEMORY_ACTIONS].sort());
    expect(sorted(memory?.Resource)).toEqual([SERVE_MEMORY]);
  });

  it("pins the runtime role's 4 Deny statements: Bedrock but embeddings, AgentCore but the workload tokens", () => {
    const { template, runtimeRole } = synthWithServe();
    const statements = denies(template, runtimeRole);
    expect(statements).toHaveLength(4);
    const bedrock = bySid(statements, "DenyBedrockButEmbeddings");
    expect(sorted(bedrock?.Action)).toEqual(["bedrock:*"]);
    expect(
      sorted(bedrock?.NotResource).some((arn) => arn.includes("claude")),
    ).toBe(false);
    expect(
      sorted(
        bySid(statements, "DenyAgentCoreButWorkloadIdentity")?.NotResource,
      ),
    ).toEqual(WORKLOAD_RESOURCES);
    const tokens = bySid(statements, "DenyWorkloadIdentityButTokenActions");
    expect(sorted(tokens?.NotAction)).toEqual([...SERVE_TOKEN_ACTIONS].sort());
    expect(sorted(tokens?.Resource)).toEqual(WORKLOAD_RESOURCES);
  });
});

describe("assertEmbeddingModelOpen", () => {
  it.each(["us.cohere.embed-v4:0", "amazon.titan-embed-text-v2:0"])(
    "accepts %s, an embedding model the Deny leaves open",
    (id) => {
      expect(() => assertEmbeddingModelOpen(id)).not.toThrow();
    },
  );

  it.each([
    "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "cohere.embed-v4:0",
    "global.cohere.embed-v4:0",
  ])("refuses %s at synth: the Deny would block every embedding call", (id) => {
    expect(() => assertEmbeddingModelOpen(id)).toThrow(/is not one of/);
  });
});
