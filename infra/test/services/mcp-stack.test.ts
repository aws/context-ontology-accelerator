// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Template, Match } from "aws-cdk-lib/assertions";
import { McpStack } from "../../lib/stacks/services/mcp-stack";
import { DEFAULT_RESOURCE_PREFIX, DEFAULT_ENV } from "../../lib/constants";

jest.mock("../../lib/utils/python-bundling", () => ({
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const TEST_CONTEXT = {
  resource_prefix: DEFAULT_RESOURCE_PREFIX,
  env: DEFAULT_ENV,
  context_manager_image_uri:
    "123456789012.dkr.ecr.us-east-1.amazonaws.com/coa-dev:latest",
  "aws:cdk:bundling-stacks": [],
};

const RUNTIME = "AWS::BedrockAgentCore::Runtime";

/** Read `key` from a synthesized template node, or undefined, without casts. */
function field(node: unknown, key: string): unknown {
  return typeof node === "object" && node !== null
    ? Object.entries(node).find(([k]) => k === key)?.[1]
    : undefined;
}

describe("McpStack", () => {
  let template: Template;

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });

    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc", { maxAzs: 2 });
    const mkTable = (id: string) =>
      new dynamodb.Table(depStack, id, {
        partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      });

    const stack = new McpStack(app, "TestMcp", {
      env: { account: "123456789012", region: "us-east-1" },
      vpc,
      rolesTable: mkTable("Roles"),
      resourceRoleMappingsTable: mkTable("RRM"),
    });

    template = Template.fromStack(stack);
  });

  it("creates an AgentCore Runtime with MCP protocol", () => {
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        ProtocolConfiguration: "MCP",
      }),
    );
  });

  it("sets the runtime name with correct pattern", () => {
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        AgentRuntimeName: "coa_dev_mcp_server",
      }),
    );
  });

  it("configures JWT authorizer", () => {
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        AuthorizerConfiguration: Match.objectLike({
          CustomJWTAuthorizer: Match.objectLike({}),
        }),
      }),
    );
  });

  it("passes Authorization in allowlisted headers", () => {
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        RequestHeaderConfiguration: {
          RequestHeaderAllowlist: ["Authorization"],
        },
      }),
    );
  });

  // The MCP runtime runs the serve image: it must never carry the local-run
  // switch that lets serve trust a caller named in the request body.
  it("never sets the ALLOW_BODY_IDENTITY local-run switch", () => {
    const runtimes = template.findResources("AWS::BedrockAgentCore::Runtime");
    expect(Object.keys(runtimes).length).toBeGreaterThan(0);
    for (const runtime of Object.values(runtimes)) {
      expect(runtime.Properties.EnvironmentVariables).not.toHaveProperty(
        "ALLOW_BODY_IDENTITY",
      );
    }
  });

  it("sets required environment variables (thin proxy)", () => {
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        EnvironmentVariables: Match.objectLike({
          ROLES_TABLE_NAME: Match.anyValue(),
          RRM_TABLE_NAME: Match.anyValue(),
          CM_RUNTIME_ARN: Match.anyValue(),
          NAMESPACE_API_LAMBDA_ARN: Match.anyValue(),
          SCL_MCP_MODE: "true",
          SCL_MCP_HOST: "0.0.0.0",
        }),
      }),
    );
  });

  it("pins MCP auth on in the deployed runtime", () => {
    // SCL_AUTH_ENABLED=false is a local-dev switch; the server refuses it under
    // SCL_MCP_MODE, and the template states the default.
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        EnvironmentVariables: Match.objectLike({
          SCL_MCP_MODE: "true",
          SCL_AUTH_ENABLED: "true",
        }),
      }),
    );
  });

  it("sets JWT issuer/client env vars for independent signature verification", () => {
    // Defense-in-depth: claims.py verifies signatures itself using the same
    // issuer/audience the AuthorizerConfiguration below trusts, rather than
    // assuming AgentCore's platform-level check is the only line of defense.
    // Values are SSM dynamic references (resolved from the auth stack's
    // /issuer and /mcp-client-id parameters at deploy time), not literals.
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        EnvironmentVariables: Match.objectLike({
          JWT_ISSUER_URL: Match.anyValue(),
          JWT_CLIENT_ID: Match.anyValue(),
        }),
      }),
    );
  });

  it("authorizer accepts exactly the audience the server's JWT check accepts", () => {
    // Both layers must accept the same ID-token audience, otherwise a
    // web-client token passes initialize and fails later tool calls.
    const runtimes = Object.values(
      template.findResources("AWS::BedrockAgentCore::Runtime"),
    );
    expect(runtimes).toHaveLength(1);
    const properties = field(runtimes[0], "Properties");
    const audience = field(
      field(
        field(properties, "AuthorizerConfiguration"),
        "CustomJWTAuthorizer",
      ),
      "AllowedAudience",
    );
    const jwtClientId = field(
      field(properties, "EnvironmentVariables"),
      "JWT_CLIENT_ID",
    );
    expect(audience).toEqual([jwtClientId]);

    // ...and that audience is the MCP client's id, not the web client's.
    const ref = field(jwtClientId, "Ref");
    expect(typeof ref).toBe("string");
    const parameter = field(
      field(template.toJSON(), "Parameters"),
      String(ref),
    );
    expect(field(parameter, "Default")).toBe(
      `/${DEFAULT_RESOURCE_PREFIX}/mcp-client-id`,
    );
  });

  it("resolves GROUP_CLAIM_NAME from SSM (not a hardcoded Cognito default)", () => {
    // External IdPs configure their own claim name (e.g. plain "groups"), so
    // this must be an SSM dynamic reference to /authentication-group-token-name
    // (written by idp-authentication-stack.ts on every path), not a literal.
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        EnvironmentVariables: Match.objectLike({
          GROUP_CLAIM_NAME: Match.anyValue(),
        }),
      }),
    );
  });

  it("does NOT set data-plane env vars (delegated to CM)", () => {
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        EnvironmentVariables: Match.not(
          Match.objectLike({
            NEPTUNE_ENDPOINT: Match.anyValue(),
          }),
        ),
      }),
    );
  });

  it("creates a minimal security group (HTTPS only)", () => {
    template.hasResourceProperties("AWS::EC2::SecurityGroup", {
      GroupDescription: "AgentCore Runtime - MCP Server (thin proxy)",
      SecurityGroupEgress: Match.arrayWith([
        Match.objectLike({
          IpProtocol: "tcp",
          FromPort: 443,
          ToPort: 443,
        }),
      ]),
    });
  });

  it("does NOT open Neptune port (delegated to CM)", () => {
    template.hasResourceProperties("AWS::EC2::SecurityGroup", {
      SecurityGroupEgress: Match.not(
        Match.arrayWith([
          Match.objectLike({
            FromPort: 8182,
          }),
        ]),
      ),
    });
  });

  it("does NOT open DB ports (no direct DB access)", () => {
    template.hasResourceProperties("AWS::EC2::SecurityGroup", {
      SecurityGroupEgress: Match.not(
        Match.arrayWith([
          Match.objectLike({
            FromPort: 5432,
          }),
        ]),
      ),
    });
  });

  it("does NOT grant Neptune access (delegated to CM)", () => {
    const policies = template.findResources("AWS::IAM::Policy");
    const allStatements = Object.values(policies).flatMap(
      (p: any) => p.Properties.PolicyDocument.Statement,
    );
    const neptuneActions = allStatements
      .flatMap((s: any) => (Array.isArray(s.Action) ? s.Action : [s.Action]))
      .filter((a: string) => a?.startsWith("neptune-db:"));
    expect(neptuneActions).toEqual([]);
  });

  it("grants InvokeAgentRuntime for CM delegation", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Effect: "Allow",
            Action: Match.arrayWith(["bedrock-agentcore:InvokeAgentRuntime"]),
          }),
        ]),
      },
    });
  });

  it("grants DynamoDB read for roles/RRM only", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Effect: "Allow",
            Action: Match.arrayWith([
              "dynamodb:GetItem",
              "dynamodb:Query",
              "dynamodb:BatchGetItem",
            ]),
          }),
        ]),
      },
    });
  });

  it("grants only GetItem on the namespaces table, for the metric-tool mutation guard", () => {
    interface Statement {
      readonly Action: unknown;
      readonly Resource: unknown;
    }
    const withMetricTools = synth({});
    const statements: Statement[] = Object.values(
      withMetricTools.findResources("AWS::IAM::Policy"),
    ).flatMap((p) => p.Properties.PolicyDocument.Statement);
    const namespaceReads = statements.filter((st) =>
      JSON.stringify(st.Resource).includes("namespacestablename"),
    );
    expect(namespaceReads).toHaveLength(1);
    expect(namespaceReads[0].Action).toEqual("dynamodb:GetItem");
    const params = JSON.stringify(withMetricTools.toJSON().Parameters ?? {});
    expect(params).toContain("/namespace/namespaces-table-name");
  });

  it("passes NAMESPACES_TABLE_NAME to the runtime", () => {
    const runtime = JSON.stringify(synth({}).findResources(RUNTIME));
    expect(runtime).toContain("NAMESPACES_TABLE_NAME");
  });

  it("does NOT grant Bedrock invoke (delegated to CM)", () => {
    const policies = template.findResources("AWS::IAM::Policy");
    const allStatements = Object.values(policies).flatMap(
      (p: any) => p.Properties.PolicyDocument.Statement,
    );
    const bedrockActions = allStatements
      .flatMap((s: any) => (Array.isArray(s.Action) ? s.Action : [s.Action]))
      .filter((a: string) => a?.startsWith("bedrock:"));
    expect(bedrockActions).toEqual([]);
  });

  it("does NOT grant Secrets Manager access (delegated to CM)", () => {
    const policies = template.findResources("AWS::IAM::Policy");
    const allStatements = Object.values(policies).flatMap(
      (p: any) => p.Properties.PolicyDocument.Statement,
    );
    const smActions = allStatements
      .flatMap((s: any) => (Array.isArray(s.Action) ? s.Action : [s.Action]))
      .filter((a: string) => a?.startsWith("secretsmanager:"));
    expect(smActions).toEqual([]);
  });
  it("publishes MCP runtime ARN to SSM", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/coa/mcp/runtime-arn",
    });
  });

  it("publishes MCP runtime role ARN to SSM", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/coa/mcp/runtime-role-arn",
    });
  });

  // Deliberately NOT narrowed: the role reads across the whole `${ssmPrefix}` tree
  // (`/issuer`, `/mcp-client-id`, the Context Manager runtime ARN), so scoping
  // it to a subtree presents as a runtime AccessDenied that reads as a config error.
  // Accepted residual: the Databricks connector parameters are readable here too,
  // a metadata side channel over non-secret values.
  it("keeps its broad ssm:GetParameter on the whole prefix tree", () => {
    const reads = Object.values(template.findResources("AWS::IAM::Policy"))
      .flatMap(
        (p: any) =>
          p.Properties.PolicyDocument.Statement as Record<string, unknown>[],
      )
      .filter((st) => {
        const actions = Array.isArray(st.Action) ? st.Action : [st.Action];
        return st.Effect === "Allow" && actions.includes("ssm:GetParameter");
      });
    expect(
      reads.some((st) => {
        const resources = Array.isArray(st.Resource)
          ? st.Resource
          : [st.Resource];
        return resources.includes(
          "arn:aws:ssm:us-east-1:123456789012:parameter/coa/*",
        );
      }),
    ).toBe(true);
  });

  it("targets the discovery Lambdas by fixed name, without deploy-time SSM reads", () => {
    // Reading these ARNs from SSM at deploy time made McpStack (and, through the
    // shared image asset, ServeStack) wait for the metric-service and ontology
    // stacks.
    const runtime = JSON.stringify(
      template.findResources("AWS::BedrockAgentCore::Runtime"),
    );
    for (const fn of ["metric-api", "ontology-api-proxy"]) {
      expect(runtime).toContain(
        `:lambda:us-east-1:123456789012:function:${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-${fn}`,
      );
    }
    // The partition comes from the stack, so GovCloud/China ARNs stay valid.
    expect(runtime).toContain("AWS::Partition");
    const params = JSON.stringify(template.toJSON().Parameters ?? {});
    expect(params).not.toContain("/metric/api-fn-arn");
    expect(params).not.toContain("/ontology-engine/api-fn-arn");
  });

  it("grants namespace discovery invoke only to the published namespace API Lambda", () => {
    const policies = JSON.stringify(template.findResources("AWS::IAM::Policy"));
    expect(policies).toContain("lambda:InvokeFunction");
    expect(policies).toContain("SsmParameterValuecoanamespaceapifnarn");
    expect(JSON.stringify(template.toJSON().Parameters ?? {})).toContain(
      "/coa/namespace/api-fn-arn",
    );
  });
});

/** The MCP stack synthesized with `context` added to the test context. */
function synth(
  context: Record<string, string>,
  props: { agentCoreVpcEndpointId?: string } = {},
): Template {
  const app = new cdk.App({ context: { ...TEST_CONTEXT, ...context } });
  const depStack = new cdk.Stack(app, "DepStack", {
    env: { account: "123456789012", region: "us-east-1" },
  });
  const mkTable = (id: string) =>
    new dynamodb.Table(depStack, id, {
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    });
  const stack = new McpStack(app, "TestMcp", {
    env: { account: "123456789012", region: "us-east-1" },
    vpc: new ec2.Vpc(depStack, "Vpc", { maxAzs: 2 }),
    rolesTable: mkTable("Roles"),
    resourceRoleMappingsTable: mkTable("RRM"),
    ...props,
  });
  return Template.fromStack(stack);
}

/** The MCP runtime's environment variable `name`, synthesized with `context` added to the test context. */
function runtimeVar(context: Record<string, string>, name: string): unknown {
  const [runtime] = Object.values(synth(context).findResources(RUNTIME));
  const env = field(field(runtime, "Properties"), "EnvironmentVariables");
  return field(env, name);
}

type TableAccess = { reads: unknown[]; parameter: boolean };

/** The policy statements on the namespaces table, and whether its name is read from SSM. */
function namespacesTableAccess(template: Template): TableAccess {
  const statements: { Resource: unknown }[] = Object.values(
    template.findResources("AWS::IAM::Policy"),
  ).flatMap((p) => p.Properties.PolicyDocument.Statement);
  return {
    reads: statements.filter((st) =>
      JSON.stringify(st.Resource).includes("namespacestablename"),
    ),
    parameter: JSON.stringify(template.toJSON().Parameters ?? {}).includes(
      "/namespace/namespaces-table-name",
    ),
  };
}

describe("McpStack - governed-metrics tools", () => {
  it("grants GetItem on the namespaces table and passes its name", () => {
    const { reads, parameter } = namespacesTableAccess(synth({}));
    expect(reads).toHaveLength(1);
    expect(parameter).toBe(true);
    expect(runtimeVar({}, "NAMESPACES_TABLE_NAME")).toBeDefined();
  });

  it("bounds the direct metric Lambda invoke", () => {
    // Past the metric API function's own 150 s timeout, so its answer arrives before this client gives up.
    expect(runtimeVar({}, "METRIC_LAMBDA_INVOKE_TIMEOUT_S")).toBe("155");
  });
});

describe("McpStack - metric write tools", () => {
  it("leaves the write tools unregistered by default", () => {
    expect(runtimeVar({}, "MCP_METRIC_WRITE_TOOLS_ENABLED")).toBeUndefined();
  });

  it("registers them only with mcp_metric_write_tools=true", () => {
    expect(
      runtimeVar(
        { mcp_metric_write_tools: "true" },
        "MCP_METRIC_WRITE_TOOLS_ENABLED",
      ),
    ).toBe("true");
    expect(
      runtimeVar(
        { mcp_metric_write_tools: "false" },
        "MCP_METRIC_WRITE_TOOLS_ENABLED",
      ),
    ).toBeUndefined();
  });

  it("refuses a value that is neither true nor false", () => {
    expect(() => synth({ mcp_metric_write_tools: "on" })).toThrow(
      /mcp_metric_write_tools must be true or false/,
    );
  });

  it("follows a changed metric API timeout with its read timeout", () => {
    expect(
      runtimeVar(
        { metric_api_timeout_s: "200" },
        "METRIC_LAMBDA_INVOKE_TIMEOUT_S",
      ),
    ).toBe("205");
  });

  // MCP invoke 210 > serve resolve 200 > route 130 <= metric budget 140 < metric Lambda 150 (utils/metric-timeouts.ts)
  it("waits for Context Manager 210 s, over serve's 200 s request cap", () => {
    expect(runtimeVar({}, "CM_INVOKE_TIMEOUT_S")).toBe("210");
    expect(
      runtimeVar({ mcp_cm_invoke_timeout_s: "300" }, "CM_INVOKE_TIMEOUT_S"),
    ).toBe("300");
  });

  it("refuses an MCP wait that is not a whole number of seconds", () => {
    expect(() =>
      runtimeVar({ mcp_cm_invoke_timeout_s: "soon" }, "CM_INVOKE_TIMEOUT_S"),
    ).toThrow(/mcp_cm_invoke_timeout_s=soon/);
  });
});

describe("McpStack - teardown", () => {
  // AgentCore's ENIs keep McpSG in use for hours after the runtime is deleted.
  // Retained, the stack deletes at once instead of failing on the group and
  // keeping every stack it imports from alive; destroy.sh deletes the group.
  it("retains the runtime security group and tags it for destroy.sh", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const depStack = new cdk.Stack(app, "DepStack", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    const vpc = new ec2.Vpc(depStack, "Vpc", { maxAzs: 2 });
    const mkTable = (id: string) =>
      new dynamodb.Table(depStack, id, {
        partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      });
    const template = Template.fromStack(
      new McpStack(app, "TestMcpTeardown", {
        env: { account: "123456789012", region: "us-east-1" },
        vpc,
        rolesTable: mkTable("Roles"),
        resourceRoleMappingsTable: mkTable("RRM"),
      }),
    );

    template.hasResource("AWS::EC2::SecurityGroup", {
      DeletionPolicy: "Retain",
      UpdateReplacePolicy: "Retain",
      Properties: Match.objectLike({
        GroupDescription: "AgentCore Runtime - MCP Server (thin proxy)",
        Tags: Match.arrayWith([
          {
            Key: `${DEFAULT_RESOURCE_PREFIX}:teardown`,
            Value: "delete-after-eni-release",
          },
        ]),
      }),
    });
  });
});

describe("McpStack private deployment mode lock (#1769)", () => {
  const POLICY = "AWS::BedrockAgentCore::ResourcePolicy";

  it("adds no resource policy without agentCoreVpcEndpointId (public mode)", () => {
    synth({}).resourceCountIs(POLICY, 0);
  });

  it("locks the runtime and its DEFAULT endpoint to the endpoint", () => {
    const t = synth({}, { agentCoreVpcEndpointId: "vpce-0123456789abcdef0" });
    t.resourceCountIs(POLICY, 2);
    const arns = Object.values(t.findResources(POLICY)).map((r) =>
      JSON.stringify(field(field(r, "Properties"), "ResourceArn")),
    );
    expect(
      arns.filter((a) => a.includes("/runtime-endpoint/DEFAULT")),
    ).toHaveLength(1);
    for (const r of Object.values(t.findResources(POLICY))) {
      const policy = JSON.stringify(field(field(r, "Properties"), "Policy"));
      expect(policy).toContain("vpce-0123456789abcdef0");
      expect(policy).toContain("DenyOutsideCoaVpce");
    }
  });
});
