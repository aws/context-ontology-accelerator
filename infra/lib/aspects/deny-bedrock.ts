// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import { IConstruct } from "constructs";
import { DEFAULT_BEDROCK_MODEL_ID } from "../constants";
import { bedrockModelArn, isInferenceProfileId } from "../utils/bedrock-utils";

const DENIED_ACTIONS = ["bedrock:*", "bedrock-agentcore:*"];

/**
 * The embedding models whose `bedrock:InvokeModel` stays open: Cohere
 * Embed v4 through its `us.` inference profile (the code's default,
 * coa_common.constants.DEFAULT_EMBED_MODEL_ID), and Titan Text Embeddings v2
 * as the fallback if Cohere access is missing.
 */
export const OPEN_EMBEDDING_MODEL_IDS: readonly string[] = [
  DEFAULT_BEDROCK_MODEL_ID,
  "amazon.titan-embed-text-v2:0",
];

/**
 * The workload-token actions AgentCore Runtime takes with the serve runtime execution role (AWS's
 * AgentCore Runtime execution-role policy): they stay on that role, on the workload-identity directory only.
 */
export const SERVE_TOKEN_ACTIONS: readonly string[] = [
  "bedrock-agentcore:GetWorkloadAccessToken",
  "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
  "bedrock-agentcore:GetWorkloadAccessTokenForUserId",
];

/**
 * The short-term memory actions serve takes with the serve stack's Bedrock role (`<prefix>-<env>-serve-bedrock`),
 * on its own SessionMemory only.
 * DeleteEvent is for deleteSession, which removes the deleted session's events.
 */
export const SERVE_MEMORY_ACTIONS: readonly string[] = [
  "bedrock-agentcore:CreateEvent",
  "bedrock-agentcore:DeleteEvent",
  "bedrock-agentcore:ListEvents",
  "bedrock-agentcore:GetEvent",
  "bedrock-agentcore:ListSessions",
  "bedrock-agentcore:ListActors",
];

/** Converse authorizes as InvokeModel and ConverseStream as InvokeModelWithResponseStream. */
export const SERVE_MODEL_ACTIONS: readonly string[] = [
  "bedrock:InvokeModel",
  "bedrock:InvokeModelWithResponseStream",
];

/** The one role the Deny opens to models and memory: the serve stack's Bedrock role (`<prefix>-<env>-serve-bedrock`). */
export interface BedrockRoleException {
  readonly role: iam.IRole;
  /** The query model ids (BEDROCK_MODEL_ID); an inference profile also opens the models it routes to. */
  readonly modelIds: readonly string[];
  /** The serve runtime's own SessionMemory: the only memory the memory actions are left open on. */
  readonly memoryArn: string;
}

/** The serve runtime execution role: only the workload-token actions stay open on it. */
export interface ServeRuntimeException {
  readonly role: iam.IRole;
}

export interface DenyBedrockOptions {
  readonly bedrockRole?: BedrockRoleException;
  readonly serveRuntime?: ServeRuntimeException;
}

/** Throws unless the configured embedding model is one the Deny leaves open. */
export function assertEmbeddingModelOpen(modelId: string): void {
  if (!OPEN_EMBEDDING_MODEL_IDS.includes(modelId)) {
    throw new Error(
      `deny_bedrock: embedding model ${modelId} is not one of ${OPEN_EMBEDDING_MODEL_IDS.join(", ")}; ` +
        "every embedding call would be denied",
    );
  }
}

/**
 * An explicit Deny of every Bedrock and Bedrock AgentCore action on every IAM
 * role of the app, except `bedrock:InvokeModel` on the embedding models
 * (context `deny_bedrock=true`). An explicit Deny wins over every
 * Allow, so a grant elsewhere cannot reopen the rest. Roles that are not an
 * `iam.Role` (the CDK custom-resource provider roles are raw `CfnResource`s)
 * get a separate `AWS::IAM::Policy` attached, so their own inline policies are
 * kept. With `bedrockRole`, that one role may also invoke the query models and take the memory actions on
 * its SessionMemory; with `serveRuntime`, the serve runtime role keeps only the workload-token actions. Every other
 * role is unchanged.
 */
export class DenyBedrock implements cdk.IAspect {
  constructor(private readonly options: DenyBedrockOptions = {}) {}

  public visit(node: IConstruct): void {
    if (node instanceof iam.Role) {
      for (const statement of this.statementsFor(node)) {
        node.addToPrincipalPolicy(statement);
      }
    } else if (isRawRole(node)) {
      new iam.CfnPolicy(node.node.scope!, `${node.node.id}DenyBedrock`, {
        policyName: "DenyBedrock",
        roles: [node.ref],
        policyDocument: new iam.PolicyDocument({
          statements: denyStatements(node),
        }),
      });
    }
  }

  /** The Deny statements for ``role``: the Bedrock role's, the serve runtime's, or every other role's. */
  private statementsFor(role: iam.Role): iam.PolicyStatement[] {
    const { bedrockRole, serveRuntime } = this.options;
    if (bedrockRole && role === bedrockRole.role) {
      return bedrockRoleDenyStatements(
        role,
        bedrockRole.modelIds,
        bedrockRole.memoryArn,
      );
    }
    if (serveRuntime && role === serveRuntime.role) {
      return serveRuntimeDenyStatements(role);
    }
    return denyStatements(role);
  }
}

/** The embedding ARNs; invoking a profile is also authorized against the model it routes to. */
export function embeddingArns(scope: IConstruct): string[] {
  return modelArns(scope, OPEN_EMBEDDING_MODEL_IDS);
}

/** Each model's own ARN and, for an inference profile, the foundation model it routes to in every region. */
export function modelArns(
  scope: IConstruct,
  modelIds: readonly string[],
): string[] {
  if (
    modelIds.some(
      (id) =>
        typeof id !== "string" ||
        !id.length ||
        id.length > 256 ||
        /[^a-zA-Z0-9._:/-]/.test(id),
    )
  ) {
    throw new Error("Bedrock grants require literal model IDs");
  }
  const account = cdk.Stack.of(scope).account;
  return modelIds.flatMap((id) =>
    isInferenceProfileId(id)
      ? [
          bedrockModelArn(id, "*", account),
          bedrockModelArn(id.slice(id.indexOf(".") + 1), "*", account),
        ]
      : [bedrockModelArn(id, "*", account)],
  );
}

/** Every action but `bedrock:InvokeModel` on the embedding models: one statement in every role's Deny. */
function denyEmbeddingsButInvoke(embeddings: string[]): iam.PolicyStatement {
  return new iam.PolicyStatement({
    sid: "DenyEmbeddingsButInvokeModel",
    effect: iam.Effect.DENY,
    notActions: ["bedrock:InvokeModel"],
    resources: embeddings,
  });
}

/**
 * Two Deny statements: every Bedrock and AgentCore action on anything but the
 * embedding ARNs, and every action but `bedrock:InvokeModel` on them.
 */
function denyStatements(scope: IConstruct): iam.PolicyStatement[] {
  const embeddings = embeddingArns(scope);
  return [
    new iam.PolicyStatement({
      sid: "DenyBedrockButEmbeddings",
      effect: iam.Effect.DENY,
      actions: DENIED_ACTIONS,
      notResources: embeddings,
    }),
    denyEmbeddingsButInvoke(embeddings),
  ];
}

/**
 * The serve stack's Bedrock role's five Deny statements: Bedrock on anything but the embedding and query models; every action
 * but InvokeModel on the embeddings; every action but the two invoke actions on the query models; AgentCore on
 * anything but its SessionMemory; every action but the memory actions on it.
 */
function bedrockRoleDenyStatements(
  scope: IConstruct,
  modelIds: readonly string[],
  memoryArn: string,
): iam.PolicyStatement[] {
  const embeddings = embeddingArns(scope);
  const models = modelArns(scope, modelIds);
  return [
    new iam.PolicyStatement({
      sid: "DenyBedrockButEmbeddingsAndServeModels",
      effect: iam.Effect.DENY,
      actions: ["bedrock:*"],
      notResources: [...embeddings, ...models],
    }),
    denyEmbeddingsButInvoke(embeddings),
    new iam.PolicyStatement({
      sid: "DenyServeModelsButInvoke",
      effect: iam.Effect.DENY,
      notActions: [...SERVE_MODEL_ACTIONS],
      resources: models,
    }),
    new iam.PolicyStatement({
      sid: "DenyAgentCoreButServeMemory",
      effect: iam.Effect.DENY,
      actions: ["bedrock-agentcore:*"],
      notResources: [memoryArn],
    }),
    new iam.PolicyStatement({
      sid: "DenyServeMemoryButMemoryActions",
      effect: iam.Effect.DENY,
      notActions: [...SERVE_MEMORY_ACTIONS],
      resources: [memoryArn],
    }),
  ];
}

/**
 * The serve runtime role's four Deny statements: Bedrock on anything but the embeddings (no Allow opens them on
 * it); every action but InvokeModel on the embeddings; AgentCore on anything but its workload identity; every action
 * but the workload-token actions on that.
 */
function serveRuntimeDenyStatements(scope: IConstruct): iam.PolicyStatement[] {
  const embeddings = embeddingArns(scope);
  const { account, region } = cdk.Stack.of(scope);
  const workloadIdentity = [
    `arn:aws:bedrock-agentcore:${region}:${account}:workload-identity-directory/default`,
    `arn:aws:bedrock-agentcore:${region}:${account}:workload-identity-directory/default/workload-identity/*`,
  ];
  return [
    new iam.PolicyStatement({
      sid: "DenyBedrockButEmbeddings",
      effect: iam.Effect.DENY,
      actions: ["bedrock:*"],
      notResources: embeddings,
    }),
    denyEmbeddingsButInvoke(embeddings),
    new iam.PolicyStatement({
      sid: "DenyAgentCoreButWorkloadIdentity",
      effect: iam.Effect.DENY,
      actions: ["bedrock-agentcore:*"],
      notResources: workloadIdentity,
    }),
    new iam.PolicyStatement({
      sid: "DenyWorkloadIdentityButTokenActions",
      effect: iam.Effect.DENY,
      notActions: [...SERVE_TOKEN_ACTIONS],
      resources: workloadIdentity,
    }),
  ];
}

/** An AWS::IAM::Role resource that no `iam.Role` owns (an owned one is the role's default child). */
function isRawRole(node: IConstruct): node is cdk.CfnResource {
  if (
    !(node instanceof cdk.CfnResource) ||
    node.cfnResourceType !== "AWS::IAM::Role"
  ) {
    return false;
  }
  const owner = node.node.scope;
  return !(owner instanceof iam.Role && owner.node.defaultChild === node);
}
