// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * A minimal evaluator of synthesized IAM Deny statements, enough to ask "is this
 * action on this resource explicitly denied?" of a role's statements. It reads
 * Action/NotAction and Resource/NotResource with IAM's `*` and `?` wildcards and
 * resolves the pseudo parameters a template carries (`Ref` and `Fn::Join`).
 * Conditions are not modelled: a Deny with a Condition on a matching action fails the check loudly.
 */

export const PSEUDO = {
  "AWS::AccountId": "111122223333",
  "AWS::Partition": "aws",
  "AWS::Region": "us-west-2",
  "AWS::URLSuffix": "amazonaws.com",
} as const;

function resolve(value: unknown): string {
  if (typeof value === "string") return value;
  const v = value as Record<string, any>;
  if (v && typeof v.Ref === "string" && v.Ref in PSEUDO) {
    return PSEUDO[v.Ref as keyof typeof PSEUDO];
  }
  // The serve stack's SessionMemory ARN (a GetAtt in the synthesized template) stands for SERVE_MEMORY,
  // so the serve fixtures below apply to the app synth too.
  if (
    v &&
    Array.isArray(v["Fn::GetAtt"]) &&
    v["Fn::GetAtt"][1] === "MemoryArn"
  ) {
    return SERVE_MEMORY;
  }
  if (v && Array.isArray(v["Fn::Join"])) {
    const [sep, parts] = v["Fn::Join"];
    return (parts as unknown[]).map(resolve).join(sep);
  }
  throw new Error(`cannot resolve ${JSON.stringify(value)}`);
}

function matches(pattern: string, value: string): boolean {
  const re = pattern
    .split("")
    .map((c) =>
      c === "*"
        ? ".*"
        : c === "?"
          ? "."
          : c.replace(/[.+^${}()|[\]\\]/g, "\\$&"),
    )
    .join("");
  return new RegExp(`^${re}$`, "i").test(value);
}

const list = (v: unknown): unknown[] =>
  v === undefined ? [] : Array.isArray(v) ? v : [v];

/** Whether one statement explicitly denies `action` on `resource`. */
export function statementDenies(
  statement: any,
  action: string,
  resource: string,
): boolean {
  if (statement.Effect !== "Deny") return false;
  const actionHit =
    statement.Action !== undefined
      ? list(statement.Action).some((a) => matches(resolve(a), action))
      : !list(statement.NotAction).some((a) => matches(resolve(a), action));
  if (!actionHit) return false;
  if (statement.Condition !== undefined) {
    throw new Error(`Deny with a Condition: ${JSON.stringify(statement)}`);
  }
  const resourceHit =
    statement.Resource !== undefined
      ? list(statement.Resource).some((r) => matches(resolve(r), resource))
      : !list(statement.NotResource).some((r) => matches(resolve(r), resource));
  return resourceHit;
}

export function denied(
  statements: any[],
  action: string,
  resource: string,
): boolean {
  return statements.some((s) => statementDenies(s, action, resource));
}

const ACCOUNT = PSEUDO["AWS::AccountId"];

/** Requests that the Bedrock deny leaves open: embedding InvokeModel, on the profile and the models it routes to. */
export const OPEN: Array<[string, string]> = [
  [
    "bedrock:InvokeModel",
    `arn:aws:bedrock:us-west-2:${ACCOUNT}:inference-profile/us.cohere.embed-v4:0`,
  ],
  [
    "bedrock:InvokeModel",
    "arn:aws:bedrock:us-west-2::foundation-model/cohere.embed-v4:0",
  ],
  [
    "bedrock:InvokeModel",
    "arn:aws:bedrock:us-east-1::foundation-model/cohere.embed-v4:0",
  ],
  [
    "bedrock:InvokeModel",
    "arn:aws:bedrock:us-east-2::foundation-model/cohere.embed-v4:0",
  ],
  [
    "bedrock:InvokeModel",
    "arn:aws:bedrock:us-west-2::foundation-model/amazon.titan-embed-text-v2:0",
  ],
];

/** Requests that stay denied: text models, other actions on the embedding models, guardrails, agents, listing. */
export const CLOSED: Array<[string, string]> = [
  [
    "bedrock:InvokeModel",
    "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-3-5-haiku-20241022-v1:0",
  ],
  [
    "bedrock:InvokeModel",
    `arn:aws:bedrock:us-west-2:${ACCOUNT}:inference-profile/us.anthropic.claude-sonnet-4-5-20250929-v1:0`,
  ],
  [
    "bedrock:InvokeModel",
    "arn:aws:bedrock:us-west-2::foundation-model/amazon.titan-text-express-v1",
  ],
  [
    "bedrock:InvokeModel",
    "arn:aws:bedrock:us-west-2::foundation-model/cohere.command-r-plus-v1:0",
  ],
  [
    "bedrock:Converse",
    "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-3-5-haiku-20241022-v1:0",
  ],
  [
    "bedrock:Converse",
    `arn:aws:bedrock:us-west-2:${ACCOUNT}:inference-profile/us.cohere.embed-v4:0`,
  ],
  [
    "bedrock:InvokeModelWithResponseStream",
    "arn:aws:bedrock:us-west-2::foundation-model/cohere.embed-v4:0",
  ],
  [
    "bedrock:CreateModelInvocationJob",
    "arn:aws:bedrock:us-west-2::foundation-model/amazon.titan-embed-text-v2:0",
  ],
  [
    "bedrock:ApplyGuardrail",
    `arn:aws:bedrock:us-west-2:${ACCOUNT}:guardrail/abc123`,
  ],
  [
    "bedrock:InvokeAgent",
    `arn:aws:bedrock:us-west-2:${ACCOUNT}:agent-alias/A/B`,
  ],
  ["bedrock:ListFoundationModels", "*"],
  ["bedrock:InvokeModel", "*"],
  [
    "bedrock-agentcore:InvokeAgentRuntime",
    `arn:aws:bedrock-agentcore:us-west-2:${ACCOUNT}:runtime/r`,
  ],
];

const SERVE_MODEL_PROFILE = `arn:aws:bedrock:us-west-2:${ACCOUNT}:inference-profile/us.anthropic.claude-sonnet-5`;
export const SERVE_MEMORY = `arn:aws:bedrock-agentcore:us-west-2:${ACCOUNT}:memory/coa_dev_context_manager_memory-AbCdEf1234`;
const WORKLOAD_DIRECTORY = `arn:aws:bedrock-agentcore:us-west-2:${ACCOUNT}:workload-identity-directory/default`;

/** The query model, through InvokeModel (Converse) and InvokeModelWithResponseStream (ConverseStream). */
export const SERVE_MODEL_OPEN: Array<[string, string]> = [
  "bedrock:InvokeModel",
  "bedrock:InvokeModelWithResponseStream",
].flatMap(
  (action): Array<[string, string]> => [
    [action, SERVE_MODEL_PROFILE],
    [
      action,
      "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-sonnet-5",
    ],
    [
      action,
      "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5",
    ],
    [
      action,
      "arn:aws:bedrock:us-east-2::foundation-model/anthropic.claude-sonnet-5",
    ],
  ],
);

/** The workload-token actions AgentCore Runtime takes with its execution role. */
export const SERVE_TOKEN_OPEN: Array<[string, string]> = [
  "GetWorkloadAccessToken",
  "GetWorkloadAccessTokenForJWT",
  "GetWorkloadAccessTokenForUserId",
].flatMap(
  (action): Array<[string, string]> => [
    [`bedrock-agentcore:${action}`, WORKLOAD_DIRECTORY],
    [
      `bedrock-agentcore:${action}`,
      `${WORKLOAD_DIRECTORY}/workload-identity/coa_dev_context_manager-x1`,
    ],
  ],
);

/** The short-term memory serve reads, appends conversation turns to, and deletes a session's turns from. */
export const SERVE_MEMORY_OPEN: Array<[string, string]> = [
  "CreateEvent",
  "DeleteEvent",
  "ListEvents",
  "GetEvent",
  "ListSessions",
  "ListActors",
].map((action): [string, string] => [
  `bedrock-agentcore:${action}`,
  SERVE_MEMORY,
]);

/**
 * Every serve-only request: the query model and the 9 AgentCore actions. The
 * Models and memory are open on the model-access role and the tokens on the serve runtime role; no role has all.
 */
export const SERVE_OPEN: Array<[string, string]> = [
  ...SERVE_MODEL_OPEN,
  ...SERVE_TOKEN_OPEN,
  ...SERVE_MEMORY_OPEN,
];

/** Requests that stay denied on the serve runtime role too: other models and actions, guardrails, long-term memory, invoking runtimes. */
export const SERVE_CLOSED: Array<[string, string]> = [
  [
    "bedrock:InvokeModel",
    `arn:aws:bedrock:us-west-2:${ACCOUNT}:inference-profile/us.anthropic.claude-haiku-4-5-20251001-v1:0`,
  ],
  [
    "bedrock:InvokeModel",
    `arn:aws:bedrock:us-west-2:${ACCOUNT}:inference-profile/us.anthropic.claude-sonnet-4-6`,
  ],
  ["bedrock:CreateModelInvocationJob", SERVE_MODEL_PROFILE],
  [
    "bedrock:GetFoundationModel",
    "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-sonnet-5",
  ],
  [
    "bedrock:ApplyGuardrail",
    `arn:aws:bedrock:us-west-2:${ACCOUNT}:guardrail/abc123`,
  ],
  // DeleteEvent is permitted on SessionMemory only; other memories remain closed.
  [
    "bedrock-agentcore:DeleteEvent",
    `arn:aws:bedrock-agentcore:us-west-2:${ACCOUNT}:memory/other-mem`,
  ],
  // the L2 grantRead also allows these long-term-memory reads; the Deny must hold them.
  ["bedrock-agentcore:GetMemoryRecord", SERVE_MEMORY],
  ["bedrock-agentcore:ListMemoryRecords", SERVE_MEMORY],
  // the cap is the SessionMemory itself, not every memory in the account.
  [
    "bedrock-agentcore:CreateEvent",
    `arn:aws:bedrock-agentcore:us-west-2:${ACCOUNT}:memory/other-mem`,
  ],
  // a model that only shares the query model's prefix stays closed.
  [
    "bedrock:InvokeModel",
    "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-sonnet-5-1-v1:0",
  ],
  [
    "bedrock:InvokeModel",
    `arn:aws:bedrock:us-west-2:${ACCOUNT}:inference-profile/us.anthropic.claude-sonnet-5-1-v1:0`,
  ],
  ["bedrock-agentcore:RetrieveMemoryRecords", SERVE_MEMORY],
  ["bedrock-agentcore:DeleteMemory", SERVE_MEMORY],
  ["bedrock-agentcore:CreateEvent", "*"],
  [
    "bedrock-agentcore:GetWorkloadAccessToken",
    `arn:aws:bedrock-agentcore:us-west-2:${ACCOUNT}:workload-identity-directory/other`,
  ],
  [
    "bedrock-agentcore:InvokeAgentRuntime",
    `arn:aws:bedrock-agentcore:us-west-2:${ACCOUNT}:runtime/r`,
  ],
  ["bedrock-agentcore:CreateAgentRuntime", "*"],
];
