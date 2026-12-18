// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Template, Match } from "aws-cdk-lib/assertions";
import { expectIdempotencyWiring } from "../utils/idempotency-assertions";
import {
  LONG_PREFIX_CONTEXT,
  expectValidAossNames,
} from "../utils/aoss-name-assertions";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import {
  MetricGrantMode,
  MetricServiceStack,
  type MetricServiceStackProps,
} from "../../lib/stacks/services/metric-service-stack";
import { DEFAULT_BEDROCK_MODEL_ID } from "../../lib/constants";
import { expectAossGrantsCoveredByDataPolicies } from "../utils/aoss-access-assertions";

// Mock bundlePython to avoid fingerprinting the entire repo root during tests.
jest.mock("../../lib/utils/python-bundling", () => ({
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const TEST_ENV = { account: "123456789012", region: "us-east-1" };
const TEST_CONTEXT = { "aws:cdk:bundling-stacks": [] };
const RRM_TABLE_ARN = "arn:aws:dynamodb:us-east-1:123456789012:table/test-rrm";
const ROLES_ARN = "arn:aws:dynamodb:us-east-1:123456789012:table/test-roles";

function metricStack(
  metricGrantMode?: MetricGrantMode | string,
  context: Record<string, string> = {},
  props: Partial<MetricServiceStackProps> = {},
): MetricServiceStack {
  const app = new cdk.App({ context: { ...TEST_CONTEXT, ...context } });
  const network = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
  return new MetricServiceStack(app, "TestMetricService", {
    vpc: network.vpc,
    lambdaSecurityGroup: network.lambdaSecurityGroup,
    sparqlSourceEgressSecurityGroup: network.sparqlSourceEgressSecurityGroup,
    aossSecurityGroup: network.aossSecurityGroup,
    neptuneEndpoint: "test-neptune.cluster-abc.us-east-1.neptune.amazonaws.com",
    neptuneClusterArn:
      "arn:aws:neptune-db:us-east-1:123456789012:cluster-abc123/*",
    rolesTable: dynamodb.Table.fromTableArn(network, "Roles", ROLES_ARN),
    resourceRoleMappingsTable: dynamodb.Table.fromTableArn(
      network,
      "Rrm",
      RRM_TABLE_ARN,
    ),
    metricGrantMode: metricGrantMode as MetricGrantMode | undefined,
    env: TEST_ENV,
    ...props,
  });
}

describe("MetricServiceStack graph route", () => {
  const ENDPOINT = "source.cluster-xyz.us-east-1.neptune.amazonaws.com";
  const apiFn = (template: Template) => {
    const fn = Object.values(
      template.findResources("AWS::Lambda::Function"),
    ).find(
      (r) =>
        r.Properties?.Handler === "coa_metrics.api.metric_api_handler.handler",
    );
    if (!fn) throw new Error("Metric API Lambda missing from template");
    return fn;
  };
  it("has no graph endpoint at the default settings", () => {
    expect(
      apiFn(Template.fromStack(metricStack())).Properties.Environment.Variables,
    ).not.toHaveProperty("COA_GRAPH_NEPTUNE_ENDPOINT");
  });
  it("reads an explicitly configured source cluster", () => {
    const template = Template.fromStack(
      metricStack(undefined, {
        metric_api_graph_neptune_endpoint: ENDPOINT,
        graph_source_neptune_clusters: "cluster-DEMO",
      }),
    );
    expect(
      apiFn(template).Properties.Environment.Variables
        .COA_GRAPH_NEPTUNE_ENDPOINT,
    ).toBe(`https://${ENDPOINT}:8182`);
    const statements = Object.values(template.findResources("AWS::IAM::Policy"))
      .flatMap((p) => p.Properties.PolicyDocument.Statement)
      .filter((st) => JSON.stringify(st.Resource).includes("cluster-DEMO"));
    expect(statements).toHaveLength(1);
    expect(statements[0].Action).toBe("neptune-db:ReadDataViaQuery");
  });

  it("gives a raised REST budget time to return before the metric Lambda exits", () => {
    const template = Template.fromStack(
      metricStack(undefined, {
        api_endpoint_type: "REGIONAL",
        query_integration_timeout_s: "120",
      }),
    );
    const { Timeout, Environment } = apiFn(template).Properties;
    expect(Timeout).toBeGreaterThan(120);
    expect(Environment.Variables.QUERY_INTEGRATION_TIMEOUT_S).toBe("120");
  });

  it("refuses a Lambda timeout that leaves the REST integration no time to return", () => {
    expect(() =>
      metricStack(undefined, {
        api_endpoint_type: "REGIONAL",
        query_integration_timeout_s: "120",
        metric_api_timeout_s: "120",
        metric_mcp_budget_s: "100",
      }),
    ).toThrow(/metric_api_timeout_s=120 must leave a second/);
  });

  // The timeout chain a direct invocation (serve's governed Tier 1, the MCP server) runs in, which API Gateway does
  // not bound (utils/metric-timeouts.ts): MCP invoke 210 > serve resolve 200 > route 130 <= metric budget 140 <
  // metric Lambda 150. The Lambda's CPU scales with its memory.
  describe("the direct-invocation budget", () => {
    const env = (context: Record<string, string> = {}) =>
      apiFn(Template.fromStack(metricStack(undefined, context))).Properties;

    it("runs the metric API for 150 s with 1769 MB, a 140 s budget and a 145 s graph source ceiling", () => {
      const { Timeout, MemorySize, Environment } = env();
      expect(Timeout).toBe(150);
      expect(MemorySize).toBe(1769);
      expect(Environment.Variables).toMatchObject({
        METRIC_MCP_BUDGET_S: "140",
        METRIC_GRAPH_SOURCE_TIMEOUT_S: "145",
      });
    });

    it("takes the timeout, memory and budget from context, the budget staying 5 s under the timeout", () => {
      const { Timeout, MemorySize, Environment } = env({
        metric_api_timeout_s: "200",
        metric_api_memory_mb: "3008",
        metric_mcp_budget_s: "190",
      });
      expect(Timeout).toBe(200);
      expect(MemorySize).toBe(3008);
      expect(Environment.Variables).toMatchObject({
        METRIC_MCP_BUDGET_S: "190",
        METRIC_GRAPH_SOURCE_TIMEOUT_S: "195",
      });
      // The default budget follows a lower timeout instead of failing the synth.
      expect(
        env({ metric_api_timeout_s: "130" }).Environment.Variables
          .METRIC_MCP_BUDGET_S,
      ).toBe("125");
    });
  });

  it.each([
    [{ metric_api_timeout_s: "29" }, /metric_api_timeout_s=29/],
    [{ metric_api_timeout_s: "901" }, /metric_api_timeout_s=901/],
    [{ metric_api_memory_mb: "64" }, /metric_api_memory_mb=64/],
    [{ metric_api_memory_mb: "10241" }, /metric_api_memory_mb=10241/],
    [{ metric_api_memory_mb: "big" }, /metric_api_memory_mb=big/],
    [
      { metric_mcp_budget_s: "146" },
      /metric_mcp_budget_s=146: must be at least 5 s under/,
    ],
    [
      { metric_graph_source_timeout_s: "151" },
      /metric_graph_source_timeout_s=151/,
    ],
  ])("refuses %o at synth", (context, message) => {
    expect(() => metricStack(undefined, context)).toThrow(message);
  });
});

describe("MetricServiceStack", () => {
  let template: Template;

  beforeAll(() => {
    template = Template.fromStack(metricStack());
  });

  it("names every aoss:APIAccessAll role in an AOSS data-access policy", () => {
    expectAossGrantsCoveredByDataPolicies(template);
  });

  it("wires only the create-operation Lambda(s) to the idempotency table", () => {
    expectIdempotencyWiring(template, ["-metric-api"]);
  });

  test("creates metric API Lambda function", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      Runtime: "python3.12",
      // REST stays at API Gateway's 29 s; a direct call may take up to its budget (140 s) within the 150 s timeout
      Timeout: 150,
      MemorySize: 1769,
    });
  });

  test("Lambda is placed in VPC with private subnets", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      VpcConfig: Match.objectLike({
        SubnetIds: Match.anyValue(),
        SecurityGroupIds: Match.anyValue(),
      }),
    });
  });

  test("Lambda has required environment variables", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      Environment: Match.objectLike({
        Variables: Match.objectLike({
          NEPTUNE_ENDPOINT: Match.stringLikeRegexp("https://.*:8182"),
          OPENSEARCH_ENDPOINT: Match.objectLike({
            Ref: Match.stringLikeRegexp(
              "SsmParameterValue.*opensearchendpoint.*",
            ),
          }),
          EVENTBRIDGE_BUS_NAME: "default",
          BEDROCK_MODEL_ID: DEFAULT_BEDROCK_MODEL_ID,
          BEDROCK_REGION: "us-east-1",
        }),
      }),
    });
  });

  test("OSI staging bucket versions and retains recovery artifacts", () => {
    template.hasResourceProperties("AWS::S3::Bucket", {
      VersioningConfiguration: { Status: "Enabled" },
      LifecycleConfiguration: {
        Rules: Match.arrayWith([
          Match.objectLike({
            ExpirationInDays: 30,
            NoncurrentVersionExpiration: { NoncurrentDays: 30 },
            Status: "Enabled",
          }),
        ]),
      },
    });
  });

  test("import worker has durable-claim and SMUS catalog configuration", () => {
    // Without these the worker cannot fence duplicate writes or initialize
    // source lookup, so async imports would be unsafe or fail closed.
    template.hasResourceProperties("AWS::Lambda::Function", {
      Handler: "coa_metrics.api.import_worker.handler",
      Environment: Match.objectLike({
        Variables: Match.objectLike({
          IMPORT_OFFSET_LEASE_SECONDS: "960",
          DATA_SOURCES_TABLE: Match.anyValue(),
          NAMESPACES_TABLE: Match.anyValue(),
          SMUS_DOMAIN_ID: Match.anyValue(),
          PROJECT_ACCESS_ROLE_ARN: Match.anyValue(),
        }),
      }),
    });
  });

  test("DLQ recovery retries outside the VPC and can report terminal failure", () => {
    template.hasResourceProperties("AWS::SQS::Queue", {
      RedrivePolicy: Match.objectLike({ maxReceiveCount: 6 }),
    });
    template.hasResourceProperties("AWS::SQS::Queue", {
      MessageRetentionPeriod: 1209600,
      VisibilityTimeout: 180,
    });
    template.hasResourceProperties("AWS::Lambda::Function", {
      Handler: "coa_metrics.api.import_dlq_handler.handler",
      Timeout: 30,
      MemorySize: 256,
      Environment: Match.objectLike({
        Variables: Match.objectLike({
          IMPORT_QUEUE_URL: Match.anyValue(),
          IMPORT_JOBS_TABLE: Match.anyValue(),
          IMPORT_REDRIVE_DELAY_SECONDS: "60",
        }),
      }),
    });
    template.hasResourceProperties("AWS::Lambda::EventSourceMapping", {
      BatchSize: 1,
      EventSourceArn: {
        "Fn::GetAtt": [Match.stringLikeRegexp("^ImportDLQ"), "Arn"],
      },
      FunctionName: {
        Ref: Match.stringLikeRegexp("^ImportDlqRecoveryFn"),
      },
    });

    const recoveryFunctions = template.findResources("AWS::Lambda::Function");
    const recovery = Object.values(recoveryFunctions).find(
      (resource) =>
        resource.Properties?.Handler ===
        "coa_metrics.api.import_dlq_handler.handler",
    );
    expect(recovery).toBeDefined();
    expect(recovery?.Properties.VpcConfig).toBeUndefined();
    template.resourceCountIs("AWS::Lambda::EventSourceMapping", 2);
  });

  interface SynthesizedResource {
    readonly logicalId: string;
    readonly properties: Record<string, unknown>;
  }

  interface CustomAllowPermission {
    readonly action: string;
    readonly resourceLogicalId: string;
  }

  function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === "object" && value !== null && !Array.isArray(value);
  }

  function requireRecord(
    value: unknown,
    description: string,
  ): Record<string, unknown> {
    if (!isRecord(value)) {
      throw new Error(`Expected ${description} to be an object`);
    }
    return value;
  }

  function requireString(value: unknown, description: string): string {
    if (typeof value !== "string") {
      throw new Error(`Expected ${description} to be a string`);
    }
    return value;
  }

  function normalizeScalarOrArray(value: unknown): readonly unknown[] {
    if (value === undefined) {
      return [];
    }
    return Array.isArray(value) ? value : [value];
  }

  function synthesizedResources(resourceType: string): SynthesizedResource[] {
    const rawResources: unknown = template.findResources(resourceType);
    const resources = requireRecord(rawResources, `${resourceType} resources`);

    return Object.entries(resources).map(([logicalId, rawResource]) => {
      const resource = requireRecord(rawResource, `${logicalId} resource`);
      return {
        logicalId,
        properties: requireRecord(
          resource.Properties,
          `${logicalId} properties`,
        ),
      };
    });
  }

  function requireSingleResource(
    resources: readonly SynthesizedResource[],
    predicate: (resource: SynthesizedResource) => boolean,
    description: string,
  ): SynthesizedResource {
    const matches = resources.filter(predicate);
    if (matches.length !== 1) {
      throw new Error(
        `Expected exactly one ${description}, found ${matches.length}`,
      );
    }
    const [match] = matches;
    if (match === undefined) {
      throw new Error(`Expected ${description} to exist`);
    }
    return match;
  }

  function requireRefLogicalId(value: unknown, description: string): string {
    const reference = requireRecord(value, description);
    if (
      Object.keys(reference).length !== 1 ||
      typeof reference.Ref !== "string"
    ) {
      throw new Error(`Expected ${description} to contain exactly one Ref`);
    }
    return reference.Ref;
  }

  function isRefTo(value: unknown, logicalId: string): boolean {
    return (
      isRecord(value) &&
      Object.keys(value).length === 1 &&
      value.Ref === logicalId
    );
  }

  function requireGetAttLogicalId(
    value: unknown,
    attribute: string,
    description: string,
  ): string {
    const reference = requireRecord(value, description);
    const getAtt = reference["Fn::GetAtt"];
    if (
      Object.keys(reference).length !== 1 ||
      !Array.isArray(getAtt) ||
      getAtt.length !== 2 ||
      typeof getAtt[0] !== "string" ||
      getAtt[1] !== attribute
    ) {
      throw new Error(
        `Expected ${description} to contain exactly one Fn::GetAtt for ${attribute}`,
      );
    }
    return getAtt[0];
  }

  function sortPermissions(
    permissions: readonly CustomAllowPermission[],
  ): CustomAllowPermission[] {
    return [...permissions].sort((left, right) => {
      const leftKey = `${left.action}\u0000${left.resourceLogicalId}`;
      const rightKey = `${right.action}\u0000${right.resourceLogicalId}`;
      return leftKey < rightKey ? -1 : leftKey > rightKey ? 1 : 0;
    });
  }

  test("import worker can write only job checkpoint objects and read pinned versions", () => {
    const workerFunction = requireSingleResource(
      synthesizedResources("AWS::Lambda::Function"),
      ({ properties }) =>
        properties.Handler === "coa_metrics.api.import_worker.handler",
      "import worker function",
    );
    const workerRoleLogicalId = requireGetAttLogicalId(
      workerFunction.properties.Role,
      "Arn",
      "import worker function role",
    );
    const statements: Record<string, unknown>[] = [];
    for (const policy of synthesizedResources("AWS::IAM::Policy")) {
      const attached = normalizeScalarOrArray(policy.properties.Roles).some(
        (role) => isRefTo(role, workerRoleLogicalId),
      );
      if (!attached) {
        continue;
      }
      const document = requireRecord(
        policy.properties.PolicyDocument,
        `${policy.logicalId} policy document`,
      );
      for (const rawStatement of normalizeScalarOrArray(document.Statement)) {
        statements.push(
          requireRecord(rawStatement, `${policy.logicalId} statement`),
        );
      }
    }

    const checkpointWrites = statements.filter((statement) =>
      normalizeScalarOrArray(statement.Action).includes("s3:PutObject"),
    );
    expect(checkpointWrites).toHaveLength(1);
    const checkpointWrite = checkpointWrites[0];
    if (checkpointWrite === undefined) {
      throw new Error("Expected checkpoint write statement");
    }
    expect(checkpointWrite.Effect).toBe("Allow");
    const checkpointResources = normalizeScalarOrArray(
      checkpointWrite.Resource,
    );
    expect(checkpointResources).toHaveLength(1);
    expect(JSON.stringify(checkpointResources[0])).toContain(
      "/*/imports/checkpoints/*",
    );

    const objectReads = statements.filter((statement) => {
      const actions = normalizeScalarOrArray(statement.Action);
      return (
        actions.includes("s3:GetObject") ||
        actions.includes("s3:GetObjectVersion")
      );
    });
    expect(objectReads).toHaveLength(1);
    const objectRead = objectReads[0];
    if (objectRead === undefined) {
      throw new Error("Expected import object read statement");
    }
    expect(normalizeScalarOrArray(objectRead.Action)).toEqual([
      "s3:GetObject",
      "s3:GetObjectVersion",
    ]);
    const readResources = normalizeScalarOrArray(objectRead.Resource);
    expect(readResources).toHaveLength(1);
    expect(JSON.stringify(readResources[0])).toContain("/*/imports/*");
    for (const statement of statements) {
      for (const action of normalizeScalarOrArray(statement.Action)) {
        if (typeof action === "string" && action.startsWith("s3:")) {
          expect(action).not.toContain("*");
        }
      }
    }
  });

  test("DLQ recovery role has only the required custom permissions", () => {
    const recoveryFunction = requireSingleResource(
      synthesizedResources("AWS::Lambda::Function"),
      ({ properties }) =>
        properties.Handler === "coa_metrics.api.import_dlq_handler.handler",
      "DLQ recovery function",
    );
    const recoveryFunctionLogicalId = recoveryFunction.logicalId;
    const recoveryRoleLogicalId = requireGetAttLogicalId(
      recoveryFunction.properties.Role,
      "Arn",
      "DLQ recovery function role",
    );
    const environment = requireRecord(
      recoveryFunction.properties.Environment,
      "DLQ recovery function environment",
    );
    const variables = requireRecord(
      environment.Variables,
      "DLQ recovery function environment variables",
    );
    const importJobsTableLogicalId = requireRefLogicalId(
      variables.IMPORT_JOBS_TABLE,
      "IMPORT_JOBS_TABLE",
    );
    const importQueueLogicalId = requireRefLogicalId(
      variables.IMPORT_QUEUE_URL,
      "IMPORT_QUEUE_URL",
    );

    const recoveryEventSourceMapping = requireSingleResource(
      synthesizedResources("AWS::Lambda::EventSourceMapping"),
      ({ properties }) =>
        isRefTo(properties.FunctionName, recoveryFunctionLogicalId),
      "DLQ recovery event source mapping",
    );
    const importDlqLogicalId = requireGetAttLogicalId(
      recoveryEventSourceMapping.properties.EventSourceArn,
      "Arn",
      "DLQ recovery event source ARN",
    );

    const recoveryRole = requireSingleResource(
      synthesizedResources("AWS::IAM::Role"),
      ({ logicalId }) => logicalId === recoveryRoleLogicalId,
      "DLQ recovery role",
    );
    expect(recoveryRole.properties.ManagedPolicyArns).toEqual([
      {
        "Fn::Join": [
          "",
          [
            "arn:",
            { Ref: "AWS::Partition" },
            ":iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
          ],
        ],
      },
    ]);

    const policyDocuments: unknown[] = [];
    for (const policy of synthesizedResources("AWS::IAM::Policy")) {
      const attachedToRecoveryRole = normalizeScalarOrArray(
        policy.properties.Roles,
      ).some((role) => isRefTo(role, recoveryRoleLogicalId));
      if (attachedToRecoveryRole) {
        policyDocuments.push(policy.properties.PolicyDocument);
      }
    }

    for (const [index, rawInlinePolicy] of normalizeScalarOrArray(
      recoveryRole.properties.Policies,
    ).entries()) {
      const inlinePolicy = requireRecord(
        rawInlinePolicy,
        `DLQ recovery role inline policy ${index}`,
      );
      policyDocuments.push(inlinePolicy.PolicyDocument);
    }

    for (const managedPolicy of synthesizedResources(
      "AWS::IAM::ManagedPolicy",
    )) {
      const attachedToRecoveryRole = normalizeScalarOrArray(
        managedPolicy.properties.Roles,
      ).some((role) => isRefTo(role, recoveryRoleLogicalId));
      if (attachedToRecoveryRole) {
        policyDocuments.push(managedPolicy.properties.PolicyDocument);
      }
    }
    expect(policyDocuments.length).toBeGreaterThan(0);

    const actualPermissions: CustomAllowPermission[] = [];
    for (const [policyIndex, rawPolicyDocument] of policyDocuments.entries()) {
      const policyDocument = requireRecord(
        rawPolicyDocument,
        `DLQ recovery policy document ${policyIndex}`,
      );
      const statements = normalizeScalarOrArray(policyDocument.Statement);
      if (statements.length === 0) {
        throw new Error(
          `DLQ recovery policy document ${policyIndex} has no statements`,
        );
      }

      for (const [statementIndex, rawStatement] of statements.entries()) {
        const description = `DLQ recovery policy ${policyIndex} statement ${statementIndex}`;
        const statement = requireRecord(rawStatement, description);
        const effect = requireString(statement.Effect, `${description} Effect`);
        if (effect === "Deny") {
          continue;
        }
        if (effect !== "Allow") {
          throw new Error(`${description} has unsupported Effect ${effect}`);
        }
        if (Object.prototype.hasOwnProperty.call(statement, "NotAction")) {
          throw new Error(`${description} must not use NotAction`);
        }
        if (Object.prototype.hasOwnProperty.call(statement, "NotResource")) {
          throw new Error(`${description} must not use NotResource`);
        }

        const rawActions = normalizeScalarOrArray(statement.Action);
        if (rawActions.length === 0) {
          throw new Error(`${description} has no actions`);
        }
        const actions = rawActions.map((rawAction, actionIndex) => {
          const action = requireString(
            rawAction,
            `${description} Action ${actionIndex}`,
          );
          if (action.includes("*") || action.includes("?")) {
            throw new Error(
              `${description} contains wildcard action ${action}`,
            );
          }
          return action;
        });

        const rawResources = normalizeScalarOrArray(statement.Resource);
        if (rawResources.length === 0) {
          throw new Error(`${description} has no resources`);
        }
        const resourceLogicalIds = rawResources.map(
          (rawResource, resourceIndex) =>
            requireGetAttLogicalId(
              rawResource,
              "Arn",
              `${description} Resource ${resourceIndex}`,
            ),
        );

        for (const action of actions) {
          for (const resourceLogicalId of resourceLogicalIds) {
            actualPermissions.push({ action, resourceLogicalId });
          }
        }
      }
    }

    const expectedPermissions: CustomAllowPermission[] = [
      {
        action: "dynamodb:GetItem",
        resourceLogicalId: importJobsTableLogicalId,
      },
      {
        action: "dynamodb:UpdateItem",
        resourceLogicalId: importJobsTableLogicalId,
      },
      {
        action: "sqs:ChangeMessageVisibility",
        resourceLogicalId: importDlqLogicalId,
      },
      {
        action: "sqs:DeleteMessage",
        resourceLogicalId: importDlqLogicalId,
      },
      {
        action: "sqs:GetQueueAttributes",
        resourceLogicalId: importDlqLogicalId,
      },
      {
        action: "sqs:GetQueueUrl",
        resourceLogicalId: importDlqLogicalId,
      },
      {
        action: "sqs:ReceiveMessage",
        resourceLogicalId: importDlqLogicalId,
      },
      {
        action: "sqs:GetQueueAttributes",
        resourceLogicalId: importQueueLogicalId,
      },
      {
        action: "sqs:GetQueueUrl",
        resourceLogicalId: importQueueLogicalId,
      },
      {
        action: "sqs:SendMessage",
        resourceLogicalId: importQueueLogicalId,
      },
    ];

    expect(sortPermissions(actualPermissions)).toEqual(
      sortPermissions(expectedPermissions),
    );
  });

  test("Lambda has Neptune read/write/delete access", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: [
              "neptune-db:ReadDataViaQuery",
              "neptune-db:WriteDataViaQuery",
              "neptune-db:DeleteDataViaQuery",
            ],
            Effect: "Allow",
          }),
        ]),
      }),
    });
  });

  test("Lambda has OpenSearch Serverless access", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: "aoss:APIAccessAll",
            Effect: "Allow",
          }),
        ]),
      }),
    });
  });

  test("Lambda has Bedrock InvokeModel access", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: "bedrock:InvokeModel",
            Effect: "Allow",
          }),
        ]),
      }),
    });
  });

  test("Lambda has EventBridge PutEvents access", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: "events:PutEvents",
            Effect: "Allow",
          }),
        ]),
      }),
    });
  });

  test("creates AOSS data access policy", () => {
    template.hasResourceProperties("AWS::OpenSearchServerless::AccessPolicy", {
      Type: "data",
    });
  });

  test("creates OSI S3 bucket with encryption and block public access", () => {
    template.hasResourceProperties("AWS::S3::Bucket", {
      BucketEncryption: {
        ServerSideEncryptionConfiguration: [
          { ServerSideEncryptionByDefault: { SSEAlgorithm: "AES256" } },
        ],
      },
      PublicAccessBlockConfiguration: {
        BlockPublicAcls: true,
        BlockPublicPolicy: true,
        IgnorePublicAcls: true,
        RestrictPublicBuckets: true,
      },
    });
  });

  // ── allowedMetrics grant ────────────────────────────────────────

  test("metric reads look up the caller's grant, strict by default", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: Match.stringLikeRegexp("-metric-api$"),
      Environment: Match.objectLike({
        Variables: Match.objectLike({
          RRM_TABLE_NAME: "test-rrm",
          METRIC_GRANT_MODE: "strict",
        }),
      }),
    });
  });

  test("the metric API and import worker may only Query the ResourceRoleMappings PrincipalIndex", () => {
    const rrmStatements = Object.values(
      template.findResources("AWS::IAM::Policy"),
    )
      .flatMap((policy) => policy.Properties.PolicyDocument.Statement)
      .filter((statement) => JSON.stringify(statement).includes("test-rrm"));
    expect(rrmStatements).toEqual([
      {
        Action: "dynamodb:Query",
        Effect: "Allow",
        Resource: `${RRM_TABLE_ARN}/index/PrincipalIndex`,
      },
      {
        Action: "dynamodb:Query",
        Effect: "Allow",
        Resource: `${RRM_TABLE_ARN}/index/PrincipalIndex`,
      },
    ]);
  });

  test("the import worker can read its owner's current grant", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: Match.stringLikeRegexp("-metric-import-worker$"),
      Environment: Match.objectLike({
        Variables: Match.objectLike({
          RRM_TABLE_NAME: "test-rrm",
          ROLES_TABLE_NAME: "test-roles",
          METRIC_GRANT_MODE: "strict",
        }),
      }),
    });
    const worker = Object.entries(
      template.findResources("AWS::Lambda::Function"),
    ).find(
      ([, fn]) =>
        fn.Properties.Handler === "coa_metrics.api.import_worker.handler",
    )!;
    const roleId = worker[1].Properties.Role["Fn::GetAtt"][0];
    const statements = Object.values(template.findResources("AWS::IAM::Policy"))
      .filter((policy) =>
        policy.Properties.Roles.some((role: any) => role.Ref === roleId),
      )
      .flatMap((policy) => policy.Properties.PolicyDocument.Statement);
    expect(
      statements.filter((s) => JSON.stringify(s).includes("test-roles")),
    ).toEqual([
      { Action: "dynamodb:GetItem", Effect: "Allow", Resource: [ROLES_ARN] },
    ]);
    const mappingStatements = statements.filter((statement) =>
      JSON.stringify(statement).includes("test-rrm"),
    );
    expect(mappingStatements).toEqual([
      {
        Action: "dynamodb:Query",
        Effect: "Allow",
        Resource: `${RRM_TABLE_ARN}/index/PrincipalIndex`,
      },
    ]);
  });

  const REPORT_UNTIL = { metric_grant_report_until: "2026-11-30" };

  test("a deployment can choose the report window, until the date it names", () => {
    Template.fromStack(
      metricStack("report", REPORT_UNTIL),
    ).hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: Match.stringLikeRegexp("-metric-api$"),
      Environment: Match.objectLike({
        Variables: Match.objectLike({
          METRIC_GRANT_MODE: "report",
          METRIC_GRANT_REPORT_UNTIL: "2026-11-30",
        }),
      }),
    });
  });

  test("the async import worker enforces the same grant mode and report window as the metric API", () => {
    const worker = {
      FunctionName: Match.stringLikeRegexp("-metric-import-worker$"),
    };
    template.hasResourceProperties("AWS::Lambda::Function", {
      ...worker,
      Environment: Match.objectLike({
        Variables: Match.objectLike({ METRIC_GRANT_MODE: "strict" }),
      }),
    });
    Template.fromStack(
      metricStack("report", REPORT_UNTIL),
    ).hasResourceProperties("AWS::Lambda::Function", {
      ...worker,
      Environment: Match.objectLike({
        Variables: Match.objectLike({
          METRIC_GRANT_MODE: "report",
          METRIC_GRANT_REPORT_UNTIL: "2026-11-30",
        }),
      }),
    });
  });

  test("report mode without metric_grant_report_until fails the synth, naming the key and the docs", () => {
    expect(() => metricStack("report")).toThrow(
      /metric_grant_report_until.*deploying\.md/s,
    );
  });

  test.each(["2026-11-30", "2026-11-30T18:00:00Z"])(
    "report mode passes metric_grant_report_until %p on unchanged",
    (value) => {
      Template.fromStack(
        metricStack("report", { metric_grant_report_until: value }),
      ).hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("-metric-api$"),
        Environment: Match.objectLike({
          Variables: Match.objectLike({ METRIC_GRANT_REPORT_UNTIL: value }),
        }),
      });
    },
  );

  test.each([
    "tomorrow",
    "2026-13-01",
    "2026-11-31",
    "30/11/2026",
    "2026-11-30T18:00:00+02:00",
    "2026-11-30 18:00:00",
    "2026-11-30T18:00Z",
    "2026-11-30T25:00:00Z",
    "2026-02-30",
    "2026-11-30T24:00:00Z",
    "2026-11-30T18:00:00.000Z",
  ])("report mode refuses metric_grant_report_until %p at synth", (value) => {
    expect(() =>
      metricStack("report", { metric_grant_report_until: value }),
    ).toThrow(/metric_grant_report_until/);
  });

  test.each(["MetricGrantReportMode", "MetricGrantWouldHide"])(
    "report mode alarms on any %s",
    (metricName) => {
      Template.fromStack(
        metricStack("report", REPORT_UNTIL),
      ).hasResourceProperties("AWS::CloudWatch::Alarm", {
        Namespace: "COA/MetricService",
        MetricName: metricName,
        Statistic: "Sum",
        Period: 300,
        EvaluationPeriods: 1,
        Dimensions: Match.absent(),
        Threshold: 1,
        ComparisonOperator: "GreaterThanOrEqualToThreshold",
        TreatMissingData: "notBreaching",
      });
    },
  );

  test("strict mode sets no report date and no report-mode alarm", () => {
    const strict = Template.fromStack(metricStack("strict"));
    const fn = Object.values(
      strict.findResources("AWS::Lambda::Function", {
        Properties: { FunctionName: Match.stringLikeRegexp("-metric-api$") },
      }),
    )[0] as any;
    expect(fn.Properties.Environment.Variables).not.toHaveProperty(
      "METRIC_GRANT_REPORT_UNTIL",
    );
    for (const metricName of [
      "MetricGrantReportMode",
      "MetricGrantWouldHide",
    ]) {
      expect(
        Object.keys(
          strict.findResources("AWS::CloudWatch::Alarm", {
            Properties: { MetricName: metricName },
          }),
        ),
      ).toEqual([]);
    }
  });

  test("an unknown grant mode fails the synth", () => {
    expect(() => metricStack("Report")).toThrow(/metricGrantMode/);
  });

  // ── SSM Parameter ───────────────────────────────────────────────

  test("publishes Lambda ARN to SSM", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Type: "String",
    });
  });

  test("both import handlers wait for the deployment to verify the old queue is drained", () => {
    const [guard] = Object.keys(
      template.findResources("Custom::MetricImportOwnerFormat"),
    );
    for (const name of ["metric-api", "metric-import-worker"]) {
      const [handler] = Object.values(
        template.findResources("AWS::Lambda::Function", {
          Properties: { FunctionName: Match.stringLikeRegexp(`-${name}$`) },
        }),
      );
      expect(handler.DependsOn).toContain(guard);
    }
  });

  test("creates expected Lambda functions", () => {
    // MetricApiFn + ImportWorkerFn + ImportDlqRecoveryFn + CDK auto-delete
    // custom resource for the OSI S3 bucket + CDK log-retention custom resource,
    // which pre-creates MetricApiFn's log group for the grant-failure filter
    // The one-time import drain adds its handler and the CDK custom-resource provider.
    template.resourceCountIs("AWS::Lambda::Function", 7);
  });

  // ── OE Monitoring ────────────────────────────────────────────

  it("counts and alarms on failed grant reads in API and import-worker logs", () => {
    // A failed grant read answers 503 in every mode; the API's 5xx metrics do not say why.
    const filters = template.findResources("AWS::Logs::MetricFilter");
    const grant = Object.values(filters).filter(
      (f: any) =>
        f.Properties.FilterPattern ===
        '{ $.event = "metric_grant_read_failed" }',
    ) as any[];
    const logs = grant.map((f) => JSON.stringify(f.Properties.LogGroupName));
    expect(
      logs.map((log) => /MetricApiFn|ImportWorkerFn/.exec(log)?.[0]).sort(),
    ).toEqual(["ImportWorkerFn", "MetricApiFn"]);
    const [transformation] = grant[0].Properties.MetricTransformations;
    expect(grant.map((f) => f.Properties.MetricTransformations)).toEqual([
      [transformation],
      [transformation],
    ]);
    template.hasResourceProperties("AWS::CloudWatch::Alarm", {
      Namespace: transformation.MetricNamespace,
      MetricName: transformation.MetricName,
      Threshold: 1,
      ComparisonOperator: "GreaterThanOrEqualToThreshold",
      TreatMissingData: "notBreaching",
    });
  });

  it("says which grant reads its alarm counts, and that serve's EMF line is not shown to reach it", () => {
    const [alarm] = Object.values(
      template.findResources("AWS::CloudWatch::Alarm", {
        Properties: { MetricName: "MetricGrantReadFailed" },
      }),
    ) as any[];
    const description: string = alarm.Properties.AlarmDescription;
    expect(description).toContain(
      "Counts metric_grant_read_failed in the MetricApiFn and ImportWorkerFn logs.",
    );
    expect(description).toContain(
      "A failed grant read answers 503 in every mode; report mode relaxes only enforcement of a grant that was read.",
    );
    expect(description).not.toContain("unrestricted");
    expect(description).toMatch(
      /serve .*EMF.* reaches this alarm only if CloudWatch extracts EMF from that log group, which is not shown/,
    );
    // serve counts a failed grant read in three places; the hint names each one's log line or function.
    for (const site of [
      "metric_grant_read_failed",
      "namespace_authz_resolve_failed",
      "_resolve_unscoped_profile",
    ]) {
      expect(description).toContain(site);
    }
    // The MCP server counts its own failed grant reads on the same metric, logged as grant_resolution_failed.
    expect(description).toMatch(
      /MCP server .*EMF.*grant_resolution_failed.*same caveat/,
    );
  });

  it("emits a metric-service OE dashboard and alarms", () => {
    template.resourceCountIs("AWS::CloudWatch::Dashboard", 1);
    const alarms = template.findResources("AWS::CloudWatch::Alarm");
    expect(Object.keys(alarms).length).toBeGreaterThanOrEqual(2);
  });
});

describe("MetricServiceStack EvaluateMetrics SQL route (Athena)", () => {
  const RESULTS = "coa-dev-athena-results-123456789012";
  const athenaTemplate = (context: Record<string, string> = {}): Template => {
    const app = new cdk.App({
      context: { ...TEST_CONTEXT, ...context },
    });
    const network = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
    return Template.fromStack(
      new MetricServiceStack(app, "TestMetricServiceAthena", {
        vpc: network.vpc,
        lambdaSecurityGroup: network.lambdaSecurityGroup,
        sparqlSourceEgressSecurityGroup: network.sparqlSourceEgressSecurityGroup,
        aossSecurityGroup: network.aossSecurityGroup,
        neptuneEndpoint:
          "test-neptune.cluster-abc.us-east-1.neptune.amazonaws.com",
        neptuneClusterArn:
          "arn:aws:neptune-db:us-east-1:123456789012:cluster-abc123/*",
        athenaResultsBucketName: RESULTS,
        rolesTable: dynamodb.Table.fromTableArn(network, "Roles", ROLES_ARN),
        resourceRoleMappingsTable: dynamodb.Table.fromTableArn(
          network,
          "Rrm",
          RRM_TABLE_ARN,
        ),
        env: TEST_ENV,
      }),
    );
  };
  let template: Template;

  beforeAll(() => {
    template = athenaTemplate();
  });

  type Statement = {
    Effect: string;
    Action?: string | string[];
    NotAction?: unknown;
    Resource?: unknown;
    NotResource?: unknown;
  };
  const asList = <T>(value: T | T[]): T[] =>
    Array.isArray(value) ? value : [value];

  /** The Allow statements of the metric API Lambda's role. */
  const isApiRole = (r: unknown): boolean =>
    typeof (r as { Ref?: unknown })?.Ref === "string" &&
    (r as { Ref: string }).Ref.startsWith("MetricApiFnServiceRole");
  const apiRole = (t: Template): { Properties: Record<string, unknown> } => {
    const roles = Object.entries(t.findResources("AWS::IAM::Role")).filter(
      ([id]) => id.startsWith("MetricApiFnServiceRole"),
    );
    expect(roles).toHaveLength(1);
    return roles[0][1] as { Properties: Record<string, unknown> };
  };

  /**
   * The Allow statements of the metric API Lambda's role, from every place a template can grant them: a policy or a
   * customer managed policy naming the role, a customer managed policy the role lists, and the role's own inline
   * policies. (An AWS managed policy's statements are not in the template; the role's are pinned by name below.)
   */
  const apiStatements = (t: Template = template): Statement[] => {
    const role = apiRole(t).Properties;
    const listed = new Set(
      asList((role.ManagedPolicyArns as unknown[]) ?? [])
        .map((a) => (a as { Ref?: string })?.Ref)
        .filter((id): id is string => typeof id === "string"),
    );
    const documents = [
      ...Object.values(t.findResources("AWS::IAM::Policy")),
      ...Object.entries(t.findResources("AWS::IAM::ManagedPolicy"))
        .filter(
          ([id, p]) =>
            listed.has(id) || asList(p.Properties.Roles ?? []).some(isApiRole),
        )
        .map(([, p]) => ({
          ...p,
          Properties: {
            ...p.Properties,
            Roles: [{ Ref: "MetricApiFnServiceRole" }],
          },
        })),
    ]
      .filter((p) => asList(p.Properties.Roles ?? []).some(isApiRole))
      .map((p) => p.Properties.PolicyDocument);
    const inline = asList(
      (role.Policies as Array<{ PolicyDocument: unknown }>) ?? [],
    ).map((p) => p.PolicyDocument);
    return [...documents, ...inline]
      .flatMap((d) =>
        asList((d as { Statement: Statement | Statement[] }).Statement),
      )
      .filter((s) => s.Effect === "Allow");
  };

  /** The actions granted to the metric API Lambda's role. */
  const apiActions = (): string[] =>
    apiStatements().flatMap((s) => asList(s.Action ?? []));

  /** Whether an IAM action pattern ("athena:*", "s3:Get*", "*") covers `action`. */
  const covers = (pattern: string, action: string): boolean =>
    new RegExp(
      `^${pattern.replace(/[.+?^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*")}$`,
      "i",
    ).test(action);

  /**
   * A Ref or GetAtt to a resource this template creates. A pseudo-parameter (`AWS::Partition`, `AWS::AccountId`)
   * is not one, nor a parameter (an SSM-sourced value can hold any ARN, "*" included): either can stand for
   * anything, so a grant on it is not pinned to the stack's own resources.
   */
  const isOwnReference = (value: unknown, t: Template): boolean => {
    if (typeof value !== "object" || value === null) return false;
    if (Object.keys(value).length !== 1) return false;
    const ref = (value as { Ref?: unknown }).Ref;
    const getAtt = (value as { "Fn::GetAtt"?: unknown })["Fn::GetAtt"];
    const id =
      typeof ref === "string"
        ? ref
        : Array.isArray(getAtt) && typeof getAtt[0] === "string"
          ? getAtt[0]
          : undefined;
    if (id === undefined || id.startsWith("AWS::")) return false;
    const resources = t.toJSON().Resources as Record<string, { Type: string }>;
    // A custom resource's attribute, a nested stack's output or a wait condition's data, like an SSM-sourced value,
    // can return any ARN.
    const type = resources[id]?.Type ?? "";
    return (
      id in resources &&
      !type.startsWith("AWS::SSM::Parameter") &&
      !type.startsWith("Custom::") &&
      ![
        "AWS::CloudFormation::CustomResource",
        "AWS::CloudFormation::Stack",
        "AWS::CloudFormation::WaitCondition",
        "AWS::CloudFormation::WaitConditionHandle",
      ].includes(type)
    );
  };

  /** A reference to one of the stack's own resources, or one joined with a path ("<bucket ARN>/*"). */
  const isOwnResource = (value: unknown, t: Template): boolean => {
    if (isOwnReference(value, t)) return true;
    const join = (value as { "Fn::Join"?: [string, unknown[]] })["Fn::Join"];
    return (
      Array.isArray(join) &&
      join[0] === "" &&
      join[1].length > 0 &&
      isOwnReference(join[1][0], t) &&
      join[1].slice(1).every((part) => typeof part === "string") &&
      (join[1].length === 1 || (join[1][1] as string).startsWith("/"))
    );
  };

  /**
   * The resources the role may call `action` on that are named by ARN text, sorted. Any other resource must be a
   * reference to the stack's own resources, and no resource may be "*".
   */
  const namedResources = (action: string, t: Template = template): string[] => {
    const resources = apiStatements(t)
      .filter((s) => asList(s.Action ?? []).some((a) => covers(a, action)))
      .flatMap((s) => asList(s.Resource));
    expect(resources).not.toContain("*");
    const named = resources.filter((r): r is string => typeof r === "string");
    expect(
      resources.filter((r) => typeof r !== "string" && !isOwnResource(r, t)),
    ).toEqual([]);
    return [...new Set(named)].sort();
  };

  test("the role's AWS managed policies are only the Lambda execution ones", () => {
    const arns = asList(
      (apiRole(template).Properties.ManagedPolicyArns as unknown[]) ?? [],
    ).map((a) => JSON.stringify(a));
    expect(
      arns.filter(
        (a) =>
          !/arn:.*:iam::aws:policy\/service-role\/AWSLambda(BasicExecutionRole|VPCAccessExecutionRole)"/.test(
            a,
          ) && !/^\{"Ref":"/.test(a),
      ),
    ).toEqual([]);
  });

  test("no statement of the role reaches past its pins with NotAction or NotResource", () => {
    expect(
      apiStatements().filter((s) => "NotAction" in s || "NotResource" in s),
    ).toEqual([]);
  });

  test("the metric API Lambda writes Athena results to the stack's bucket", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: Match.stringLikeRegexp("metric-api$"),
      Environment: {
        Variables: Match.objectLike({ ATHENA_OUTPUT_S3: `s3://${RESULTS}/` }),
      },
    });
  });

  test.each([
    "athena:StartQueryExecution",
    "athena:StopQueryExecution",
    "athena:GetQueryExecution",
    "athena:StopQueryExecution",
    "athena:GetQueryResults",
    "athena:GetWorkGroup",
    "athena:GetDataCatalog",
    "glue:GetDatabase",
    "glue:GetTable",
    "glue:GetTables",
    "glue:GetPartitions",
    "lakeformation:GetDataAccess",
    "s3:PutObject",
    "s3:GetBucketLocation",
  ])("the metric API Lambda may call %s", (action) => {
    expect(apiActions()).toContain(action);
  });

  test("the Athena results bucket is readable and writable", () => {
    const resources = JSON.stringify(
      template.findResources("AWS::IAM::Policy"),
    );
    expect(resources).toContain(`arn:aws:s3:::${RESULTS}/*`);
  });

  const THIS_ENVIRONMENT = [
    "arn:aws:s3:::coa-dev-*",
    "arn:aws:s3:::coa-dev-*/*",
    `arn:aws:s3:::${RESULTS}`,
    `arn:aws:s3:::${RESULTS}/*`,
  ].sort();

  test.each(["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"])(
    "%s reaches exactly this environment's buckets",
    (action) => {
      expect(namedResources(action)).toEqual(THIS_ENVIRONMENT);
    },
  );

  test.each(["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"])(
    "%s also reaches each bucket metric_api_data_buckets names, and only those",
    (action) => {
      const t = athenaTemplate({
        metric_api_data_buckets:
          "scl-integ-dbs-structured-123456789012, coa-demo-dbs-123456789012-us-east-1-structured",
      });
      expect(namedResources(action, t)).toEqual(
        [
          ...THIS_ENVIRONMENT,
          "arn:aws:s3:::scl-integ-dbs-structured-123456789012",
          "arn:aws:s3:::scl-integ-dbs-structured-123456789012/*",
          "arn:aws:s3:::coa-demo-dbs-123456789012-us-east-1-structured",
          "arn:aws:s3:::coa-demo-dbs-123456789012-us-east-1-structured/*",
        ].sort(),
      );
    },
  );

  test.each(["*", "coa-*", "bucket/prefix", "Upper-Case", "ab"])(
    "metric_api_data_buckets refuses %p at synth",
    (value) => {
      expect(() =>
        athenaTemplate({ metric_api_data_buckets: `ok-bucket,${value},` }),
      ).toThrow(/metric_api_data_buckets/);
    },
  );

  const ATHENA_ACTIONS = [
    "athena:StartQueryExecution",
    "athena:StopQueryExecution",
    "athena:GetQueryExecution",
    "athena:StopQueryExecution",
    "athena:GetQueryResults",
    "athena:GetWorkGroup",
    "athena:GetDataCatalog",
  ];

  test.each(ATHENA_ACTIONS)(
    "%s reaches only this environment's Athena workgroups and the data catalogs",
    (action) => {
      expect(namedResources(action)).toEqual([
        "arn:aws:athena:us-east-1:123456789012:datacatalog/*",
        "arn:aws:athena:us-east-1:123456789012:workgroup/coa-dev-*",
      ]);
    },
  );

  const GLUE_ACTIONS = [
    "glue:GetCatalog",
    "glue:GetDatabase",
    "glue:GetTable",
    "glue:GetTables",
    "glue:GetPartitions",
    "glue:GetUnfilteredTableMetadata",
    "glue:GetUnfilteredPartitionMetadata",
  ];
  const GLUE_THIS_ENVIRONMENT = [
    "arn:aws:glue:us-east-1:123456789012:catalog",
    "arn:aws:glue:us-east-1:123456789012:database/coa_dev_*",
    "arn:aws:glue:us-east-1:123456789012:database/default",
    "arn:aws:glue:us-east-1:123456789012:table/coa_dev_*/*",
    // This deployment's federated catalogs, as the federation provisioner names them ({prefix}{env}ds_*).
    "arn:aws:glue:us-east-1:123456789012:catalog/coadevds_*",
    "arn:aws:glue:us-east-1:123456789012:database/coadevds_*/*",
    "arn:aws:glue:us-east-1:123456789012:table/coadevds_*/*/*",
  ].sort();

  test.each(GLUE_ACTIONS)(
    "%s reaches only the catalog, this environment's databases and their tables",
    (action) => {
      expect(namedResources(action)).toEqual(GLUE_THIS_ENVIRONMENT);
    },
  );

  test("the metric API Lambda is granted no Athena or Glue action beyond those pinned above", () => {
    const pinned = [...ATHENA_ACTIONS, ...GLUE_ACTIONS];
    const unpinned = apiActions().filter(
      (action) =>
        (action === "*" || /^(athena|glue):/i.test(action)) &&
        !pinned.includes(action),
    );
    expect(unpinned).toEqual([]);
  });

  test.each(GLUE_ACTIONS)(
    "%s also reaches each database metric_api_glue_databases names, and its tables, and only those",
    (action) => {
      const t = athenaTemplate({
        metric_api_glue_databases: "sales_db, crm",
      });
      expect(namedResources(action, t)).toEqual(
        [
          ...GLUE_THIS_ENVIRONMENT,
          "arn:aws:glue:us-east-1:123456789012:database/sales_db",
          "arn:aws:glue:us-east-1:123456789012:table/sales_db/*",
          "arn:aws:glue:us-east-1:123456789012:database/crm",
          "arn:aws:glue:us-east-1:123456789012:table/crm/*",
        ].sort(),
      );
    },
  );

  test.each(["*", "coa_*", "Sales", "sales-db", "db/x"])(
    "metric_api_glue_databases refuses %p at synth",
    (value) => {
      expect(() =>
        athenaTemplate({ metric_api_glue_databases: `ok_db,${value},x` }),
      ).toThrow(/metric_api_glue_databases/);
    },
  );

  test("a namespace with no recorded workgroup falls back to this environment's name for it", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: Match.stringLikeRegexp("metric-api$"),
      Environment: {
        Variables: Match.objectLike({ ATHENA_WORKGROUP_PREFIX: "coa-dev-" }),
      },
    });
  });
});

describe("MetricServiceStack with a long resource_prefix", () => {
  it("keeps every OpenSearch Serverless name valid", () => {
    const app = new cdk.App({
      context: { ...TEST_CONTEXT, ...LONG_PREFIX_CONTEXT },
    });
    const network = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
    const template = Template.fromStack(
      new MetricServiceStack(app, "TestMetricService", {
        vpc: network.vpc,
        lambdaSecurityGroup: network.lambdaSecurityGroup,
        sparqlSourceEgressSecurityGroup: network.sparqlSourceEgressSecurityGroup,
        aossSecurityGroup: network.aossSecurityGroup,
        neptuneEndpoint:
          "test-neptune.cluster-abc.us-east-1.neptune.amazonaws.com",
        neptuneClusterArn:
          "arn:aws:neptune-db:us-east-1:123456789012:cluster-abc123/*",
        rolesTable: dynamodb.Table.fromTableArn(network, "Roles", ROLES_ARN),
        resourceRoleMappingsTable: dynamodb.Table.fromTableArn(
          network,
          "Rrm",
          RRM_TABLE_ARN,
        ),
        env: TEST_ENV,
      }),
    );
    expectValidAossNames(template);
  });
});

// The metric API reaches a graph source's own cluster (in this VPC or a peered network) through the network stack's
// SPARQL source egress group; the shared Lambda group reaches only this deployment's Neptune.
describe("MetricServiceStack graph source egress", () => {
  const metricApiSecurityGroups = (template: Template): string => {
    const fn = Object.values(
      template.findResources("AWS::Lambda::Function"),
    ).find(
      (r) =>
        r.Properties?.Handler === "coa_metrics.api.metric_api_handler.handler",
    );
    if (!fn) throw new Error("Metric API Lambda missing from template");
    return JSON.stringify(fn.Properties.VpcConfig.SecurityGroupIds);
  };

  it("the metric API Lambda carries the SPARQL source egress group and the shared Lambda group", () => {
    const groups = metricApiSecurityGroups(Template.fromStack(metricStack()));
    expect(groups).toContain("SparqlSourceEgressSG");
    expect(groups).toContain("LambdaSG");
  });
});

// The graph metric planner's settings reach the metric API only when their context key is set.
describe("MetricServiceStack graph metric planner settings", () => {
  const apiEnv = (context: Record<string, string>): Record<string, unknown> => {
    const fn = Object.values(
      Template.fromStack(metricStack(undefined, context)).findResources(
        "AWS::Lambda::Function",
      ),
    ).find(
      (r) =>
        r.Properties?.Handler === "coa_metrics.api.metric_api_handler.handler",
    );
    if (!fn) throw new Error("Metric API Lambda missing from template");
    return fn.Properties.Environment.Variables;
  };
  const SETTINGS: Record<string, [string, string]> = {
    metric_graph_max_members: ["METRIC_GRAPH_MAX_MEMBERS", "4000"],
    metric_graph_anchor_segments: ["METRIC_GRAPH_ANCHOR_SEGMENTS", "false"],
    metric_graph_join_order: ["METRIC_GRAPH_JOIN_ORDER", "false"],
    metric_graph_flat_reads: ["METRIC_GRAPH_FLAT_READS", "false"],
    metric_graph_simple_reads: ["METRIC_GRAPH_SIMPLE_READS", "false"],
  };

  it("sets none of them by default", () => {
    const env = apiEnv({});
    for (const [name] of Object.values(SETTINGS)) {
      expect(env).not.toHaveProperty(name);
    }
  });

  it.each(Object.entries(SETTINGS))(
    "passes %s through as its variable",
    (key, [name, value]) => {
      expect(apiEnv({ [key]: value })[name]).toBe(value);
    },
  );
});
