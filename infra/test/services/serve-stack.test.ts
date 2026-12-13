// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as fs from "fs";
import * as path from "path";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Template, Match } from "aws-cdk-lib/assertions";
import {
  ServeStack,
  type ServeStackProps,
  docSignalMinScore,
  docSignalStandoutMargin,
} from "../../lib/stacks/services/serve-stack";
import {
  DEFAULT_BEDROCK_LLM_MODEL_ID,
  DEFAULT_BEDROCK_ROUTER_MODEL_ID,
  DEFAULT_DOC_SIGNAL_MIN_SCORE,
  DEFAULT_DOC_SIGNAL_STANDOUT_MARGIN,
  DEFAULT_RESOURCE_PREFIX,
  DEFAULT_ENV,
  DEFAULT_GRAPH_URI_BASE,
} from "../../lib/constants";
import { expectValidAossNames } from "../utils/aoss-name-assertions";
import { expectAossGrantsCoveredByDataPolicies } from "../utils/aoss-access-assertions";
import { expectNoVendoredPipSbom } from "../utils/pip-sbom-assertions";

jest.mock("../../lib/utils/python-bundling", () => ({
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const BASE_CONTEXT = {
  resource_prefix: DEFAULT_RESOURCE_PREFIX,
  env: DEFAULT_ENV,
  context_manager_image_uri:
    "123456789012.dkr.ecr.us-east-1.amazonaws.com/coa-dev:latest",
  "aws:cdk:bundling-stacks": [],
};

function createStack(
  contextOverrides: Record<string, unknown> = {},
  props: Partial<ServeStackProps> = {},
): Template {
  return Template.fromStack(createServeStack(contextOverrides, props));
}

function createServeStack(
  contextOverrides: Record<string, unknown> = {},
  props: Partial<ServeStackProps> = {},
): ServeStack {
  const app = new cdk.App({
    context: { ...BASE_CONTEXT, ...contextOverrides },
  });

  const depStack = new cdk.Stack(app, "DepStack", {
    env: { account: "123456789012", region: "us-east-1" },
  });
  const vpc = new ec2.Vpc(depStack, "Vpc", { maxAzs: 2 });
  const aossSg = new ec2.SecurityGroup(depStack, "AossSG", { vpc });
  const neptuneSg = new ec2.SecurityGroup(depStack, "NeptuneSG", { vpc });
  const vkgSg = new ec2.SecurityGroup(depStack, "VkgSG", { vpc });
  const lambdaSg = new ec2.SecurityGroup(depStack, "LambdaSG", { vpc });
  const mkTable = (id: string) =>
    new dynamodb.Table(depStack, id, {
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    });

  const stack = new ServeStack(app, "TestServe", {
    env: { account: "123456789012", region: "us-east-1" },
    vpc,
    aossSecurityGroup: aossSg,
    neptuneSecurityGroup: neptuneSg,
    vkgSecurityGroup: vkgSg,
    lambdaSecurityGroup: lambdaSg,
    neptuneClusterArn:
      "arn:aws:neptune-db:us-east-1:123456789012:cluster:test-cluster/*",
    neptuneEndpoint: "test-cluster.cluster-abc.us-east-1.neptune.amazonaws.com",
    ontologyBucketArn: "arn:aws:s3:::coa-dev-ontology-artifacts",
    ontologyBucketName: "coa-dev-ontology-artifacts",
    vkgEndpoint: "http://vkg.coa-dev-services.local:8080",
    rolesTable: mkTable("Roles"),
    resourceRoleMappingsTable: mkTable("RRM"),
    ...props,
  });

  return stack;
}

describe("ServeStack - SHACL runtime validation env", () => {
  let template: Template;
  beforeAll(() => {
    template = createStack();
  });

  it("sets SHACL_ARTIFACTS_BUCKET on the AgentCore runtime so the SHACL validator is built", () => {
    template.hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        SHACL_ARTIFACTS_BUCKET: Match.anyValue(),
      }),
    });
  });

  it("does not set ONTOLOGY_BUCKET, which would also turn on the few-shot example loader", () => {
    expect(runtimeEnv(template)).not.toHaveProperty("ONTOLOGY_BUCKET");
  });

  function runtimeEnv(t: Template): Record<string, unknown> {
    const runtimes = t.findResources("AWS::BedrockAgentCore::Runtime");
    const [runtime] = Object.values(runtimes);
    const env: unknown = runtime?.Properties?.EnvironmentVariables;
    return typeof env === "object" && env !== null ? { ...env } : {};
  }

  it("leaves the SHACL switches to the code defaults when no context is set", () => {
    const env = runtimeEnv(template);
    for (const name of [
      "SHACL_VALIDATION_ENABLED",
      "SHACL_BLOCKING",
      "SHACL_GRAPH_VALIDATION_ENABLED",
      "SHACL_DR_VALIDATION_ENABLED",
      "SHACL_TIMEOUT_S",
    ])
      expect(env).not.toHaveProperty(name);
  });

  it("passes each SHACL switch through when its context key is set", () => {
    const env = runtimeEnv(
      createStack({
        shacl_validation_enabled: "false",
        shacl_blocking: "true",
        shacl_graph_validation_enabled: "false",
        shacl_dr_validation_enabled: "FALSE",
      }),
    );
    expect(env).toMatchObject({
      SHACL_VALIDATION_ENABLED: "false",
      SHACL_BLOCKING: "true",
      SHACL_GRAPH_VALIDATION_ENABLED: "false",
      SHACL_DR_VALIDATION_ENABLED: "false",
    });
  });

  it.each([
    ["1", "true"],
    ["yes", "true"],
    [" True ", "true"],
    ["0", "false"],
    ["no", "false"],
  ])("reads the switch value %p as %p", (raw, expected) => {
    const env = runtimeEnv(createStack({ shacl_validation_enabled: raw }));
    expect(env.SHACL_VALIDATION_ENABLED).toBe(expected);
  });

  it("fails synth on a switch value that is not a boolean", () => {
    expect(() =>
      createServeStack({ shacl_validation_enabled: "ture" }),
    ).toThrow(/shacl_validation_enabled=ture is not a boolean/);
  });

  it("stays within the AgentCore runtime's 50 environment variables", () => {
    expect(Object.keys(runtimeEnv(template)).length).toBeLessThanOrEqual(50);
  });

  it("fits the defaults plus every SHACL switch within the 50 variables", () => {
    const env = runtimeEnv(
      createStack({
        shacl_validation_enabled: "false",
        shacl_blocking: "true",
        shacl_graph_validation_enabled: "false",
        shacl_dr_validation_enabled: "false",
      }),
    );
    expect(Object.keys(env).length).toBeLessThanOrEqual(50);
  });
});

describe("ServeStack - Security Group egress", () => {
  describe("COA-owned peers", () => {
    let template: Template;
    beforeAll(() => {
      template = createStack();
    });

    /** Inline egress rules on the AgentCore security group. */
    function agentCoreInlineEgress(): Record<string, unknown>[] {
      const sgs = template.findResources("AWS::EC2::SecurityGroup", {
        Properties: {
          GroupDescription: "AgentCore Runtime - Context Manager",
        },
      });
      return Object.values(sgs).flatMap(
        (sg) => sg.Properties.SecurityGroupEgress ?? [],
      );
    }

    it.each([
      [8182, "NeptuneSG"],
      [8080, "VkgSG"],
    ])("reaches port %d by security-group reference", (port, peer) => {
      template.hasResourceProperties("AWS::EC2::SecurityGroupEgress", {
        GroupId: {
          "Fn::GetAtt": [Match.stringLikeRegexp("^AgentCoreSG"), "GroupId"],
        },
        FromPort: port,
        ToPort: port,
        DestinationSecurityGroupId: {
          "Fn::ImportValue": Match.stringLikeRegexp(peer),
        },
      });
    });

    // Graph sources have a CIDR-based 8182 rule for customer clusters in the VPC; COA's own peers never need one.
    it("has no CIDR-based rule for Neptune or VKG", () => {
      const ports = agentCoreInlineEgress()
        .filter(
          (rule) =>
            !String(rule.Description).startsWith("SPARQL (graph source)"),
        )
        .map((rule) => rule.FromPort);
      expect(ports).not.toContain(8182);
      expect(ports).not.toContain(8080);
    });

    it("has a single HTTPS egress rule, to 0.0.0.0/0", () => {
      const https = agentCoreInlineEgress().filter((r) => r.FromPort === 443);
      expect(https).toEqual([
        expect.objectContaining({ CidrIp: "0.0.0.0/0", ToPort: 443 }),
      ]);
    });

    it("opens the VKG security group to the AgentCore security group", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroupIngress", {
        GroupId: { "Fn::ImportValue": Match.stringLikeRegexp("VkgSG") },
        IpProtocol: "tcp",
        FromPort: 8080,
        ToPort: 8080,
        SourceSecurityGroupId: {
          "Fn::GetAtt": [Match.stringLikeRegexp("^AgentCoreSG"), "GroupId"],
        },
      });
    });
  });

  describe("without JDBC peer CIDRs", () => {
    let template: Template;
    beforeAll(() => {
      template = createStack();
    });

    it("has local-VPC PostgreSQL egress on port 5432", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5432,
            ToPort: 5432,
            Description: Match.stringLikeRegexp("PostgreSQL.*within VPC"),
          }),
        ]),
      });
    });

    it("has local-VPC MySQL egress on port 3306", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 3306,
            ToPort: 3306,
            Description: Match.stringLikeRegexp("MySQL.*within VPC"),
          }),
        ]),
      });
    });

    it("has local-VPC MSSQL egress on port 1433", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 1433,
            ToPort: 1433,
            Description: Match.stringLikeRegexp("MSSQL.*within VPC"),
          }),
        ]),
      });
    });

    it("has local-VPC Redshift egress on port 5439", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5439,
            ToPort: 5439,
            Description: Match.stringLikeRegexp("Redshift.*within VPC"),
          }),
        ]),
      });
    });

    it("does NOT have peer-CIDR egress rules when no peering configured", () => {
      // No rule should reference a CIDR outside the VPC
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.not(
          Match.arrayWith([
            Match.objectLike({
              Description: Match.stringLikeRegexp("peer network"),
            }),
          ]),
        ),
      });
    });
  });

  describe("with JDBC peer CIDRs configured", () => {
    let template: Template;
    beforeAll(() => {
      template = createStack({
        jdbc_peer_vpc_id: "vpc-peer123",
        jdbc_peer_cidrs: "10.20.0.0/16,10.30.0.0/16",
      });
    });

    it("adds PostgreSQL egress to each peer CIDR", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5432,
            ToPort: 5432,
            CidrIp: "10.20.0.0/16",
          }),
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5432,
            ToPort: 5432,
            CidrIp: "10.30.0.0/16",
          }),
        ]),
      });
    });

    it("adds MySQL egress to each peer CIDR", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 3306,
            ToPort: 3306,
            CidrIp: "10.20.0.0/16",
          }),
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 3306,
            ToPort: 3306,
            CidrIp: "10.30.0.0/16",
          }),
        ]),
      });
    });

    it("adds MSSQL egress to each peer CIDR", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 1433,
            ToPort: 1433,
            CidrIp: "10.20.0.0/16",
          }),
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 1433,
            ToPort: 1433,
            CidrIp: "10.30.0.0/16",
          }),
        ]),
      });
    });

    it("adds Redshift egress to each peer CIDR", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5439,
            ToPort: 5439,
            CidrIp: "10.20.0.0/16",
          }),
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5439,
            ToPort: 5439,
            CidrIp: "10.30.0.0/16",
          }),
        ]),
      });
    });
  });

  describe("with JDBC TGW CIDRs configured", () => {
    let template: Template;
    beforeAll(() => {
      template = createStack({
        jdbc_tgw_id: "tgw-abc123",
        jdbc_tgw_cidrs: "172.16.0.0/12",
      });
    });

    it("adds DB port egress to TGW CIDRs", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5432,
            ToPort: 5432,
            CidrIp: "172.16.0.0/12",
          }),
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 3306,
            ToPort: 3306,
            CidrIp: "172.16.0.0/12",
          }),
        ]),
      });
    });
  });
});

describe("ServeStack - OE Monitoring", () => {
  let template: Template;

  beforeAll(() => {
    template = createStack();
  });

  it("emits a serve OE dashboard and Lambda alarms", () => {
    template.resourceCountIs("AWS::CloudWatch::Dashboard", 1);
    const alarms = template.findResources("AWS::CloudWatch::Alarm");
    expect(Object.keys(alarms).length).toBeGreaterThanOrEqual(1);
  });

  it.each(["SourceInventoryUnavailable", "StatementSourceFilterFailed"])(
    "alarms on any %s in five minutes, quiet without data",
    (metricName) => {
      template.hasResourceProperties("AWS::CloudWatch::Alarm", {
        Namespace: "COA/Serve",
        MetricName: metricName,
        Statistic: "Sum",
        Period: 300,
        Threshold: 1,
        ComparisonOperator: "GreaterThanOrEqualToThreshold",
        EvaluationPeriods: 1,
        TreatMissingData: "notBreaching",
      });
    },
  );

  it("emits a SHACL validation-errors alarm summing the three validator error reasons", () => {
    // MathExpression alarm: sum of validator_error + validator_timeout +
    // validator_saturated over one 5-minute period, >= 5, missing = OK.
    template.hasResourceProperties("AWS::CloudWatch::Alarm", {
      ComparisonOperator: "GreaterThanOrEqualToThreshold",
      Threshold: 5,
      EvaluationPeriods: 1,
      DatapointsToAlarm: 1,
      TreatMissingData: "notBreaching",
      Metrics: Match.arrayWith([
        // The expression component summing the three error metrics, each wrapped
        // in FILL(...,0) so a sparse series contributes 0 (else metric-math can go
        // NO-DATA and the alarm silently fails to fire on a single-reason error).
        Match.objectLike({
          Expression: Match.stringLikeRegexp(
            "FILL\\(err.*FILL\\(timeouts.*FILL\\(saturated",
          ),
        }),
        // Each error reason is a COA/Serve ShaclValidations metric with SUM
        // statistic and a Reason dimension.
        Match.objectLike({
          MetricStat: Match.objectLike({
            Stat: "Sum",
            Period: 300,
            Metric: Match.objectLike({
              Namespace: "COA/Serve",
              MetricName: "ShaclValidations",
              Dimensions: Match.arrayWith([
                Match.objectLike({
                  Name: "Reason",
                  Value: "validator_error",
                }),
              ]),
            }),
          }),
        }),
      ]),
    });
  });

  it("covers all three SHACL validator error reasons in the alarm expression", () => {
    const alarms = template.findResources("AWS::CloudWatch::Alarm");
    const shaclAlarm = Object.values(alarms).find((alarm) => {
      const serialized = JSON.stringify(alarm.Properties?.Metrics ?? "");
      return (
        serialized.includes("validator_error") &&
        serialized.includes("validator_timeout") &&
        serialized.includes("validator_saturated")
      );
    });
    expect(shaclAlarm).toBeDefined();
  });
});

describe("ServeStack - Athena S3 permissions", () => {
  let template: Template;

  beforeAll(() => {
    template = createStack();
  });

  /**
   * Collect every action string granted across all IAM policy statements whose
   * resource list mentions the given substring. Statements are keyed on the
   * bucket name rather than a policy logical id so the assertions survive
   * refactors that move statements between policies.
   */
  function actionsForResource(resourceSubstring: string): string[] {
    const policies = template.findResources("AWS::IAM::Policy");
    const actions: string[] = [];
    for (const policy of Object.values(policies)) {
      const statements = policy.Properties?.PolicyDocument?.Statement ?? [];
      for (const statement of statements) {
        const serialized = JSON.stringify(statement.Resource ?? "");
        if (!serialized.includes(resourceSubstring)) continue;
        const stmtActions = Array.isArray(statement.Action)
          ? statement.Action
          : [statement.Action];
        for (const action of stmtActions) {
          if (typeof action === "string") actions.push(action);
        }
      }
    }
    return actions;
  }

  // Athena writes result files with a multipart upload once they exceed the
  // single-PutObject threshold, and aborts the upload on failure. Small result
  // sets never exercise this, which is why the gap only surfaced against real
  // data — assert the actions explicitly so it cannot regress silently.
  it("grants multipart and delete actions on the Athena results bucket", () => {
    const actions = actionsForResource("athena-results");
    expect(actions).toContain("s3:AbortMultipartUpload");
    expect(actions).toContain("s3:ListMultipartUploadParts");
    expect(actions).toContain("s3:DeleteObject");
    expect(actions).toContain("s3:PutObject");
  });

  // The managed federated connector WRITES spill data here when results exceed
  // Lambda memory; a read-only policy fails only on large queries.
  it("grants write access on the Athena spill bucket", () => {
    // Account-suffixed on purpose: the bare "athena-spill" substring also matches
    // the cross-account wildcard spill-READ resource, which would let this test
    // pass on statements that say nothing about this stack's own bucket.
    const actions = actionsForResource("athena-spill-123456789012");
    expect(actions).toContain("s3:PutObject");
    expect(actions).toContain("s3:GetObject");
    expect(actions).toContain("s3:AbortMultipartUpload");
    expect(actions).toContain("s3:ListMultipartUploadParts");
    expect(actions).toContain("s3:DeleteObject");
  });

  // Serve stops an Athena query its wait gave up on (deadline or cancelled
  // request), so the query does not keep scanning unseen.
  it("may stop its own Athena queries", () => {
    expect(actionsForResource(":workgroup/")).toContain(
      "athena:StopQueryExecution",
    );
  });

  // Least privilege: the broadened S3 grants must stay scoped to the Athena
  // buckets and must not become a wildcard on all of S3.
  it("does not grant S3 wildcard actions", () => {
    const policies = template.findResources("AWS::IAM::Policy");
    for (const policy of Object.values(policies)) {
      const statements = policy.Properties?.PolicyDocument?.Statement ?? [];
      for (const statement of statements) {
        const stmtActions = Array.isArray(statement.Action)
          ? statement.Action
          : [statement.Action];
        expect(stmtActions).not.toContain("s3:*");
      }
    }
  });
});

describe("ServeStack - Redshift execution engine IAM", () => {
  let template: Template;

  beforeAll(() => {
    template = createStack();
  });

  it("grants the serve runtime the Redshift Data API actions", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Effect: "Allow",
            Action: Match.arrayWith([
              "redshift-data:ExecuteStatement",
              "redshift-data:DescribeStatement",
              "redshift-data:GetStatementResult",
            ]),
          }),
        ]),
      },
    });
  });

  /**
   * Every statement in the template's IAM policies that grants `action`. Managed
   * policies count too: CDK moves the statements of an oversized role policy
   * into OverflowPolicy managed policies.
   */
  function statementsGranting(tpl: Template, action: string): unknown[] {
    const found: unknown[] = [];
    const policies = [
      ...Object.values(tpl.findResources("AWS::IAM::Policy")),
      ...Object.values(tpl.findResources("AWS::IAM::ManagedPolicy")),
    ];
    for (const policy of policies) {
      for (const statement of policy.Properties?.PolicyDocument?.Statement ??
        []) {
        if ([statement.Action].flat().includes(action)) found.push(statement);
      }
    }
    return found;
  }

  const workgroupPrefixOf = (tpl: Template): unknown =>
    Object.values(tpl.findResources("AWS::BedrockAgentCore::Runtime"))[0]
      .Properties.EnvironmentVariables.ATHENA_WORKGROUP_PREFIX;

  // Serve stops a query when its caller stops waiting. Stopping is disruptive, so
  // the grant covers only the workgroups serve runs in: each namespace's own,
  // which the namespace API names `{prefix}-{env}-{namespaceId}`, and the
  // ATHENA_WORKGROUP_PREFIX fallback, which uses the same prefix.
  it("stops Athena queries only in this deployment's workgroups", () => {
    const prefix = `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-`;
    expect(workgroupPrefixOf(template)).toBe(prefix);
    expect(statementsGranting(template, "athena:StopQueryExecution")).toEqual([
      {
        Sid: "ServeAthenaStopOwnQueries",
        Effect: "Allow",
        Action: "athena:StopQueryExecution",
        Resource: `arn:aws:athena:us-east-1:123456789012:workgroup/${prefix}*`,
      },
    ]);
  });

  it("follows the deployment prefix when scoping the Athena stop", () => {
    const tpl = createStack({ resource_prefix: "acme", env: "qa" });
    expect(workgroupPrefixOf(tpl)).toBe("acme-qa-");
    expect(statementsGranting(tpl, "athena:StopQueryExecution")).toEqual([
      expect.objectContaining({
        Resource: "arn:aws:athena:us-east-1:123456789012:workgroup/acme-qa-*",
      }),
    ]);
  });

  // Redshift Data API statement ids have no ARN, so the cancel is scoped by the
  // statement's owner instead: only the role session that ran it, which is the
  // serve process that cancels it.
  it("cancels only the Redshift statements its own role session ran", () => {
    expect(
      statementsGranting(template, "redshift-data:CancelStatement"),
    ).toEqual([
      {
        Sid: "ServeRedshiftCancelOwnStatements",
        Effect: "Allow",
        Action: "redshift-data:CancelStatement",
        Resource: "*",
        Condition: {
          StringEquals: {
            "redshift-data:statement-owner-iam-userid": "${aws:userid}",
          },
        },
      },
    ]);
  });

  it("grants redshift-serverless:GetCredentials scoped to workgroups", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Effect: "Allow",
            Action: "redshift-serverless:GetCredentials",
            Resource: Match.stringLikeRegexp(
              "arn:aws:redshift-serverless:.*:workgroup/\\*",
            ),
          }),
        ]),
      },
    });
  });

  it("sets the REDSHIFT_SERVE_DATABASE env var on the runtime", () => {
    template.hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        REDSHIFT_SERVE_DATABASE: "dev",
      }),
    });
  });

  it("resolves GROUP_CLAIM_NAME from SSM (not a hardcoded Cognito default)", () => {
    // GROUP_CLAIM_NAME must be an SSM dynamic reference: external IdPs use their own claim name.
    template.hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        GROUP_CLAIM_NAME: Match.anyValue(),
      }),
    });
  });
});

describe("ServeStack - custom Athena federation connector IAM", () => {
  let template: Template;
  /** Statements attached to the AgentCore runtime's execution role only. */
  let runtimeStatements: any[];
  /** Every statement in the stack, for the negative guards below. */
  let allStatements: any[];

  const actionsOf = (s: any): string[] =>
    Array.isArray(s.Action) ? s.Action : [s.Action];

  beforeAll(() => {
    template = createStack();
    const policies = Object.values(template.findResources("AWS::IAM::Policy"));
    allStatements = policies.flatMap(
      (p: any) => p.Properties?.PolicyDocument?.Statement ?? [],
    );
    // Scope to the runtime's own role: collecting across every policy in the
    // stack would let a statement mistakenly attached to the AOSS proxy Lambda
    // satisfy all of these assertions.
    const runtimeRolePolicy = policies.find((p: any) =>
      String(p.Properties?.PolicyName ?? "").includes(
        "AgentCoreRuntimeExecutionRole",
      ),
    );
    expect(runtimeRolePolicy).toBeDefined();
    runtimeStatements = (runtimeRolePolicy as any).Properties.PolicyDocument
      .Statement;
  });

  const bySid = (sid: string) =>
    runtimeStatements.find((s: any) => s.Sid === sid);

  // Two controls, each covering what the other cannot. `aws:CalledVia` makes this an
  // Athena-only capability rather than a general invoke primitive; the resource TAG is
  // what scopes WHICH functions, since the account must stay a wildcard (the connector
  // lives in the customer's) and Athena exposes no condition key naming the catalog a
  // forward-access-session invoke serves.
  it("grants connector invoke only when Athena is the caller, and only for tagged functions", () => {
    expect(bySid("AthenaFederationConnectorInvoke")).toEqual({
      Sid: "AthenaFederationConnectorInvoke",
      Effect: "Allow",
      Action: "lambda:InvokeFunction",
      Resource: "arn:aws:lambda:us-east-1:*:function:*",
      Condition: {
        "ForAnyValue:StringEquals": {
          "aws:CalledVia": "athena.amazonaws.com",
        },
        StringEquals: { "aws:ResourceTag/coa:connector": "true" },
      },
    });
  });

  // Without this, an Athena UDF (`USING EXTERNAL FUNCTION ... LAMBDA '<arn>'`) —
  // which needs only StartQueryExecution, already held, plus InvokeFunction —
  // reaches every Lambda in OUR account, including the Lake-Formation-admin
  // federation provisioner. Same-account invokes need no resource policy, so
  // nothing else would stop it.
  //
  // Account-wide and region-wide, NOT scoped to our name prefix. The prefix form
  // made a naming convention load-bearing for security and silently refused any
  // connector deployed into this account under the prefix — which is exactly what
  // scripts/deploy-example-connector.sh does.
  it("denies Athena-mediated invoke of every untagged function in this account", () => {
    expect(bySid("DenyAthenaInvokeOfUntaggedFunctions")).toEqual({
      Sid: "DenyAthenaInvokeOfUntaggedFunctions",
      Effect: "Deny",
      Action: "lambda:InvokeFunction",
      Resource: "arn:aws:lambda:*:123456789012:function:*",
      // Conditioned on CalledVia, so it cannot touch the direct invokes this role
      // makes legitimately — the AOSS proxy gets an unconditioned grantInvoke.
      // Conditioned on the tag's ABSENCE, so a connector deployed alongside this
      // stack is reachable while everything of ours stays denied.
      Condition: {
        "ForAnyValue:StringEquals": {
          "aws:CalledVia": "athena.amazonaws.com",
        },
        StringNotEquals: { "aws:ResourceTag/coa:connector": "true" },
      },
    });
  });

  // The KEY PREFIX is what bounds this grant, not the account: the bucket belongs to
  // the customer, so it cannot be pinned, and every connector is required to spill
  // under `connectors/{connectorId}/spills/`. That is what lets the statement span
  // every account INCLUDING this one without becoming a general S3 read — a bucket
  // here is reachable only at that path, which nothing else of ours writes to.
  // aws:RequestedRegion stands in for the region S3 ARNs do not carry.
  it("scopes the spill read to the connector spill prefix and this region", () => {
    expect(bySid("AthenaFederationSpillRead")).toEqual({
      Sid: "AthenaFederationSpillRead",
      Effect: "Allow",
      Action: "s3:GetObject",
      Resource: "arn:aws:s3:::*/connectors/*/spills/*",
      Condition: {
        "ForAnyValue:StringEquals": {
          "aws:CalledVia": "athena.amazonaws.com",
        },
        StringEquals: { "aws:RequestedRegion": "us-east-1" },
      },
    });
  });

  // The bucket-level actions DID prove necessary — a cross-account spill read
  // returned 403 with the bucket policy granting all three, and simulating the
  // role showed GetObject `allowed` while the other two were `implicitDeny`.
  // They went into their own statements as planned, so this assertion still
  // holds and now guards against them being folded back in: on a wildcard
  // object resource they would be unscopable, since `s3:prefix` gates ListBucket
  // only and the path patterns cannot apply to a bucket ARN.
  it("does not grant bucket-level S3 actions on the wildcard spill resource", () => {
    const actions = actionsOf(bySid("AthenaFederationSpillRead"));
    expect(actions).not.toContain("s3:ListBucket");
    expect(actions).not.toContain("s3:GetBucketLocation");
  });

  // GetBucketLocation has no `s3:prefix` key, so it cannot share a statement with
  // ListBucket: a StringLike against the absent key evaluates false and would deny
  // the call. Hence two statements for two actions. It also cannot be prefix-scoped
  // at all — it takes a bucket ARN — and reveals only a bucket's region, which is
  // the least sensitive thing S3 will answer.
  it("grants spill GetBucketLocation via Athena in this region", () => {
    expect(bySid("AthenaFederationSpillBucketLocation")).toEqual({
      Sid: "AthenaFederationSpillBucketLocation",
      Effect: "Allow",
      Action: "s3:GetBucketLocation",
      Resource: "arn:aws:s3:::*",
      Condition: {
        "ForAnyValue:StringEquals": {
          "aws:CalledVia": "athena.amazonaws.com",
        },
        StringEquals: { "aws:RequestedRegion": "us-east-1" },
      },
    });
  });

  // The s3:prefix condition is the only thing keeping a wildcard-bucket ListBucket
  // from being an enumeration primitive, and it matters more now that the statement
  // spans this account: without it, this would list any bucket this account owns.
  it("scopes spill ListBucket to the connector spill prefix", () => {
    expect(bySid("AthenaFederationSpillList")).toEqual({
      Sid: "AthenaFederationSpillList",
      Effect: "Allow",
      Action: "s3:ListBucket",
      Resource: "arn:aws:s3:::*",
      Condition: {
        "ForAnyValue:StringEquals": {
          "aws:CalledVia": "athena.amazonaws.com",
        },
        StringEquals: { "aws:RequestedRegion": "us-east-1" },
        StringLike: { "s3:prefix": "connectors/*/spills/*" },
      },
    });
  });

  // The KMS grant is scoped by a tag on the KEY, not by excluding this account — a
  // spill path is not expressible for kms:Decrypt (S3 Bucket Keys put the BUCKET arn
  // in kms:EncryptionContext, not the object's), so a tag is the only per-resource
  // handle KMS offers. Tighter than the exclusion in BOTH directions: it keeps this
  // off this deployment's own keys and off arbitrary foreign keys, which the exclusion allowed.
  it("scopes the spill KMS decrypt to tagged keys, in any account", () => {
    const condition = bySid("AthenaFederationSpillDecryptViaS3").Condition;
    expect(condition.StringEquals).toEqual({
      "kms:ViaService": "s3.us-east-1.amazonaws.com",
      "aws:ResourceTag/coa:connector-spill": "true",
    });
    // Spanning this account lets a connector deployed alongside this stack spill.
    expect(condition).not.toHaveProperty("StringNotEquals");
  });

  // kms:ViaService, NOT aws:CalledVia: under bucket-level SSE-KMS, S3 is the
  // immediate KMS caller. Conditions within a statement are ANDed, so adding
  // aws:CalledVia would make the grant depend on whether S3 appends itself to
  // the chain — undocumented, and it would fail closed on every spilled query.
  it("conditions spill decrypt on S3 as the KMS caller, for a tagged key", () => {
    expect(bySid("AthenaFederationSpillDecryptViaS3")).toEqual({
      Sid: "AthenaFederationSpillDecryptViaS3",
      Effect: "Allow",
      Action: "kms:Decrypt",
      Resource: "arn:aws:kms:us-east-1:*:key/*",
      Condition: {
        StringEquals: {
          "kms:ViaService": "s3.us-east-1.amazonaws.com",
          "aws:ResourceTag/coa:connector-spill": "true",
        },
      },
    });
  });

  // Positive guard over EVERY statement in the stack, not just the sid'd ones:
  // an unconditioned kms:Decrypt is exactly what a future `key.grantDecrypt()`
  // or `bucket.grantRead()` renders, and CDK-generated statements carry no Sid.
  it("grants no kms:Decrypt anywhere without a kms:ViaService condition", () => {
    const unguarded = allStatements.filter(
      (s: any) =>
        actionsOf(s).includes("kms:Decrypt") &&
        s.Condition?.StringEquals?.["kms:ViaService"] === undefined,
    );
    expect(unguarded).toEqual([]);
  });
});

describe("ServeStack - query LLM model", () => {
  it("emits BEDROCK_MODEL_ID with the shared default when bedrockLlmModelId is unset", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        BEDROCK_MODEL_ID: DEFAULT_BEDROCK_LLM_MODEL_ID,
      }),
    });
  });

  it("emits ROUTER_MODEL_ID with the Haiku default when routerModelId is unset", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        ROUTER_MODEL_ID: DEFAULT_BEDROCK_ROUTER_MODEL_ID,
      }),
    });
  });
});

describe("ServeStack - router model IAM", () => {
  // The router calls Converse on ROUTER_MODEL_ID through an inference profile, and
  // the profile invokes the foundation model in whichever region it routes to.
  // Converse is authorized as bedrock:InvokeModel, granted on serve's Bedrock role;
  // the grant must cover both, so tightening that statement later cannot silently
  // break routing.
  type Json = string | { [k: string]: unknown } | unknown[];
  function render(value: Json): string {
    if (typeof value === "string") return value;
    if (!Array.isArray(value) && value.Ref === "AWS::AccountId")
      return "123456789012";
    if (!Array.isArray(value) && Array.isArray(value["Fn::Join"])) {
      const [sep, parts] = value["Fn::Join"] as [string, Json[]];
      return parts.map(render).join(sep);
    }
    return JSON.stringify(value);
  }
  function converseResources(template: Template): string[] {
    const out: string[] = [];
    for (const policy of Object.values(
      template.findResources("AWS::IAM::Policy"),
    )) {
      for (const st of policy.Properties?.PolicyDocument?.Statement ?? []) {
        const actions = [st.Action].flat();
        if (st.Effect !== "Allow" || !actions.includes("bedrock:InvokeModel"))
          continue;
        out.push(...[st.Resource].flat().map((r: Json) => render(r)));
      }
    }
    return out;
  }
  const covers = (pattern: string, arn: string) =>
    new RegExp(
      `^${pattern
        .split("*")
        .map((p) => p.replace(/[.?+^$()[\]{}|\\/]/g, "\\$&"))
        .join(".*")}$`,
    ).test(arn);

  it("grants it with allowedOverrideModels set, when the role may invoke only named models", () => {
    const resources = converseResources(
      createStack(
        {},
        { allowedOverrideModels: ["us.anthropic.claude-sonnet-5"] },
      ),
    );
    const modelId = DEFAULT_BEDROCK_ROUTER_MODEL_ID;
    const profileArn = `arn:aws:bedrock:us-east-1:123456789012:inference-profile/${modelId}`;
    expect(resources.some((r) => covers(r, profileArn))).toBe(true);
  });

  it("grants Converse on the router's inference profile and its foundation model", () => {
    const resources = converseResources(createStack());
    const modelId = DEFAULT_BEDROCK_ROUTER_MODEL_ID;
    const profileArn = `arn:aws:bedrock:us-east-1:123456789012:inference-profile/${modelId}`;
    const foundationArn = `arn:aws:bedrock:us-west-2::foundation-model/${modelId.replace(/^(us|eu|apac|jp|global)\./, "")}`;
    expect(resources.some((r) => covers(r, profileArn))).toBe(true);
    expect(resources.some((r) => covers(r, foundationArn))).toBe(true);
  });
});

describe("ServeStack - router rollback switch", () => {
  it("sets no ROUTER_ENABLED variable unless the context key is passed", () => {
    const runtimes = createStack().findResources(
      "AWS::BedrockAgentCore::Runtime",
    );
    for (const runtime of Object.values(runtimes)) {
      expect(runtime.Properties.EnvironmentVariables).not.toHaveProperty(
        "ROUTER_ENABLED",
      );
    }
  });

  it("passes router_enabled through to the runtime when set", () => {
    createStack({ router_enabled: "false" }).hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      { EnvironmentVariables: Match.objectLike({ ROUTER_ENABLED: "false" }) },
    );
  });
});

describe("ServeStack - guardrail off switch", () => {
  it("sets no SERVE_GUARDRAILS_DISABLED variable unless the context key is passed", () => {
    // The switch removes the prompt-attack boundary, so the default deployment
    // must not carry the variable at all — not even set to "false", which invites
    // someone to flip it in the console.
    const runtimes = createStack().findResources(
      "AWS::BedrockAgentCore::Runtime",
    );
    for (const runtime of Object.values(runtimes)) {
      expect(runtime.Properties.EnvironmentVariables).not.toHaveProperty(
        "SERVE_GUARDRAILS_DISABLED",
      );
    }
  });

  it("passes the context value through to the runtime when set", () => {
    createStack({ serve_guardrails_disabled: "true" }).hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      {
        EnvironmentVariables: Match.objectLike({
          SERVE_GUARDRAILS_DISABLED: "true",
        }),
      },
    );
  });

  it("refuses to synthesize a prod stack with guardrails disabled", () => {
    expect(() =>
      createStack({ env: "prod", serve_guardrails_disabled: "true" }),
    ).toThrow(/SERVE_GUARDRAILS_DISABLED cannot be enabled in prod/);
  });

  it("refuses every spelling serve itself honours", () => {
    // The guard parses the same truthy set as config._guardrails_disabled(), so
    // "yes" cannot slip past a check that only looked for "true".
    for (const value of ["1", "on", "yes", "TRUE", " true "]) {
      expect(() =>
        createStack({ env: "prod", serve_guardrails_disabled: value }),
      ).toThrow(/cannot be enabled in prod/);
    }
  });

  it("leaves a prod stack alone for values serve treats as off", () => {
    // Not just permissiveness: a benchmark script that templates the key in
    // unconditionally as "false" must not break prod deployments.
    expect(() =>
      createStack({ env: "prod", serve_guardrails_disabled: "false" }),
    ).not.toThrow();
  });
});

describe("ServeStack - deep-reasoning budget variables", () => {
  // serve reads these budgets by name, so a missed rename silently falls back to the code defaults.
  it("passes the DEEP_REASONING_* budgets to the runtime", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        DEEP_REASONING_TIME_BUDGET_S: "110",
        DEEP_REASONING_PER_TOOL_TIMEOUT_S: "45",
        DEEP_REASONING_SYNTHESIS_RESERVE_S: "25",
      }),
    });
  });

  it("passes the ontology-lookup and Neptune read timeouts, overridable by context", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        DEEP_REASONING_ONTOLOGY_TIMEOUT_S: "6",
        NEPTUNE_TIMEOUT: "8",
      }),
    });
    createStack({
      deep_reasoning_ontology_timeout_s: 20,
      neptune_timeout_s: "25",
    }).hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        DEEP_REASONING_ONTOLOGY_TIMEOUT_S: "20",
        NEPTUNE_TIMEOUT: "25",
      }),
    });
  });

  it.each([
    [
      { neptune_timeout_s: "8s" },
      /neptune_timeout_s must be a positive number/,
    ],
    [{ neptune_timeout_s: "0" }, /neptune_timeout_s must be a positive number/],
    [
      { deep_reasoning_ontology_timeout_s: "45" },
      /deep_reasoning_ontology_timeout_s \(45\) must be below deep_reasoning_per_tool_timeout_s \(45\)/,
    ],
  ])("refuses timeout context %o at synth", (context, message) => {
    expect(() => createStack(context)).toThrow(message);
  });

  it("defaults the stop signals to off when no context is set", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE: "0",
        DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD: "0",
        DEEP_REASONING_STABILITY_STEPS: "2",
        DEEP_REASONING_STOP_TELEMETRY: "false",
      }),
    });
  });

  it("stringifies non-string stop-signal context values", () => {
    // cdk.json or a programmatic context can hand over a JSON number/boolean;
    // the runtime env var must still be a string.
    createStack({
      deep_reasoning_sufficiency_min_confidence: 0.7,
      deep_reasoning_progress_similarity_threshold: 0.95,
      deep_reasoning_stability_steps: 3,
      deep_reasoning_stop_telemetry: true,
    }).hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE: "0.7",
        DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD: "0.95",
        DEEP_REASONING_STABILITY_STEPS: "3",
        DEEP_REASONING_STOP_TELEMETRY: "true",
      }),
    });
  });

  it("sets no pre-rename AGENTIC_* budget variables", () => {
    // Both spellings present would be ambiguous: config.py prefers the new name,
    // so a stale AGENTIC_* would look effective while being ignored.
    const runtimes = createStack().findResources(
      "AWS::BedrockAgentCore::Runtime",
    );
    for (const runtime of Object.values(runtimes)) {
      for (const stale of [
        "AGENTIC_TIME_BUDGET_S",
        "AGENTIC_PER_TOOL_TIMEOUT_S",
        "AGENTIC_SYNTHESIS_RESERVE_S",
      ]) {
        expect(runtime.Properties.EnvironmentVariables).not.toHaveProperty(
          stale,
        );
      }
    }
  });

  it("honours the deep_reasoning_* CDK context overrides", () => {
    createStack({
      deep_reasoning_time_budget_s: "150",
      deep_reasoning_per_tool_timeout_s: "60",
      deep_reasoning_synthesis_reserve_s: "30",
      deep_reasoning_sufficiency_min_confidence: "0.7",
      deep_reasoning_progress_similarity_threshold: "0.95",
      deep_reasoning_stability_steps: "3",
      deep_reasoning_stop_telemetry: "true",
    }).hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        DEEP_REASONING_TIME_BUDGET_S: "150",
        DEEP_REASONING_PER_TOOL_TIMEOUT_S: "60",
        DEEP_REASONING_SYNTHESIS_RESERVE_S: "30",
        DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE: "0.7",
        DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD: "0.95",
        DEEP_REASONING_STABILITY_STEPS: "3",
        DEEP_REASONING_STOP_TELEMETRY: "true",
      }),
    });
  });
});

describe("ServeStack metric integration timeout", () => {
  it("keeps the default logging slot when the metric timeout is implicit", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        LOG_LEVEL: "INFO",
        QUERY_INTEGRATION_TIMEOUT_S: Match.absent(),
      }),
    });
  });

  it("uses the default logging behavior and passes an extended metric timeout", () => {
    createStack({
      api_endpoint_type: "REGIONAL",
      query_integration_timeout_s: "120",
    }).hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        LOG_LEVEL: Match.absent(),
        QUERY_INTEGRATION_TIMEOUT_S: "120",
      }),
    });
  });
});

describe("ServeStack - Tier-1 metric timeout", () => {
  it("passes the explicit default to the runtime", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        TIER1_METRIC_TIMEOUT_S: "35",
      }),
    });
  });

  it("honours the tier1_metric_timeout_s CDK context override", () => {
    createStack({
      tier1_metric_timeout_s: "75",
    }).hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        TIER1_METRIC_TIMEOUT_S: "75",
      }),
    });
  });
});

describe("ServeStack - Tier-1 matcher mode", () => {
  it("defaults to the spacy matcher, which makes no model call", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({ TIER1_MATCHER_MODE: "spacy" }),
    });
  });
});

describe("ServeStack - document-search threshold", () => {
  it("always emits DOC_SIGNAL_MIN_SCORE, with the calibrated default when unset", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        DOC_SIGNAL_MIN_SCORE: String(DEFAULT_DOC_SIGNAL_MIN_SCORE),
      }),
    });
    expect(DEFAULT_DOC_SIGNAL_MIN_SCORE).toBe(0.41);
  });

  it("passes the docSignalMinScore deploy-config value to the runtime", () => {
    createStack({}, { docSignalMinScore: 0.45 }).hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      {
        EnvironmentVariables: Match.objectLike({
          DOC_SIGNAL_MIN_SCORE: "0.45",
        }),
      },
    );
  });

  it.each([-0.1, 1.5, Number.NaN, "0.4" as unknown as number])(
    "rejects %p at synth",
    (value) => {
      expect(() => docSignalMinScore(value)).toThrow(
        /docSignalMinScore must be a number from 0 to 1/,
      );
    },
  );
});

describe("ServeStack - document standout margin", () => {
  it("always emits DOC_SIGNAL_STANDOUT_MARGIN, with the calibrated default when unset", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        DOC_SIGNAL_STANDOUT_MARGIN: String(DEFAULT_DOC_SIGNAL_STANDOUT_MARGIN),
      }),
    });
    expect(DEFAULT_DOC_SIGNAL_STANDOUT_MARGIN).toBe(0.02);
  });

  it("passes the docSignalStandoutMargin deploy-config value to the runtime", () => {
    createStack({}, { docSignalStandoutMargin: 0.05 }).hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      {
        EnvironmentVariables: Match.objectLike({
          DOC_SIGNAL_STANDOUT_MARGIN: "0.05",
        }),
      },
    );
  });

  it.each([-0.1, 1.5, Number.NaN, "0.4" as unknown as number])(
    "rejects %p at synth",
    (value) => {
      expect(() => docSignalStandoutMargin(value)).toThrow(
        /docSignalStandoutMargin must be a number from 0 to 1/,
      );
    },
  );
});

describe("ServeStack - credential-secret namespace binding", () => {
  // The serve runtime reads no platform secret by identity: this deployment creates
  // no Secrets Manager secret of its own, and coa_serve calls GetSecretValue only on
  // a JDBC source's credential secret (coa_serve.clients.source_db). That credential
  // secret is reached ONLY through its own resource policy — written per secret by the
  // federation handler with a StringLike condition matching the namespace as a whole
  // entry in the secret's `<prefix>:namespace` tag. Same-account access is the UNION of
  // identity and resource policy, so ANY identity GetSecretValue grant on the runtime
  // would make that tag condition bypassable: the former `{prefix}-*` grant also matched
  // the platform's own `{prefix}-{env}-datasource-*` credential naming, and a credential
  // secret whose tag was removed ENTIRELY was then identity-readable for any namespace.
  // The runtime therefore holds NO identity GetSecretValue statement at all.
  const getSecretValueStatements = (template: Template) =>
    Object.values(template.findResources("AWS::IAM::Policy"))
      .flatMap((p: any) => p.Properties.PolicyDocument.Statement)
      .filter((s: any) => {
        if (s.Effect !== "Allow") return false;
        const actions = Array.isArray(s.Action) ? s.Action : [s.Action];
        return actions.includes("secretsmanager:GetSecretValue");
      });

  it("grants the runtime no identity GetSecretValue — credential secrets reach it only via each secret's resource policy", () => {
    expect(getSecretValueStatements(createStack())).toEqual([]);
  });

  // Prefix-independent: a non-`coa` deployment must not regain an identity read path
  // either — the former grant was `{prefix}-*`, so a prefix regression could reopen it.
  it("grants no identity GetSecretValue on a non-coa deployment either", () => {
    expect(
      getSecretValueStatements(createStack({ resource_prefix: "scl" })),
    ).toEqual([]);
  });

  // Pins the specific residual path the finding called out, independently of the first
  // test: NO Allow statement — under ANY action, not only GetSecretValue — may name the
  // account-wide `secret:{prefix}-*` resource that overlapped the
  // `{prefix}-{env}-datasource-*` credential-secret naming. Filtering every Allow
  // statement by resource (rather than reusing getSecretValueStatements) makes this fail
  // on a broad grant such as `secretsmanager:*` on `secret:coa-*` even when the first test
  // still passes. On the default (`coa`) deployment the synthesized ARN is a plain string,
  // so a substring check is exact.
  it("no Allow statement names the account-wide {prefix}- secret resource under any action", () => {
    const template = createStack();
    const offending = Object.values(template.findResources("AWS::IAM::Policy"))
      .flatMap((p: any) => p.Properties.PolicyDocument.Statement)
      .filter((s: any) => s.Effect === "Allow")
      .filter((s: any) => {
        const resources = Array.isArray(s.Resource) ? s.Resource : [s.Resource];
        return resources.some(
          (r: any) => typeof r === "string" && r.includes(":secret:coa-"),
        );
      });
    expect(offending).toEqual([]);
  });

  // The direct-JDBC binding re-check (coa_common.secret_binding) reads the
  // secret's TAGS only (DescribeSecret) before GetSecretValue. The runtime must
  // hold that in-account grant, and it must NOT be GetSecretValue — with no
  // identity GetSecretValue grant, the value stays gated by the per-secret
  // tag-conditioned resource policy alone. Mirrors the sources roles' statement.
  it("grants the runtime in-account DescribeSecret for the binding check, and not GetSecretValue on it", () => {
    const template = createStack();
    const statements = Object.values(
      template.findResources("AWS::IAM::Policy"),
    ).flatMap((p: any) => p.Properties.PolicyDocument.Statement);
    const describe = statements.find(
      (s: any) => s.Sid === "DescribeSecretForNamespaceBinding",
    );
    expect(describe).toMatchObject({
      Effect: "Allow",
      Action: "secretsmanager:DescribeSecret",
      Resource: "arn:aws:secretsmanager:*:123456789012:secret:*",
    });
    const actions = Array.isArray(describe.Action)
      ? describe.Action
      : [describe.Action];
    expect(actions).not.toContain("secretsmanager:GetSecretValue");
  });

  // The runtime derives the same `<prefix>:namespace` tag key the secret carries
  // from SSM_PREFIX (`/<prefix>`); without it namespace_tag_key() falls back to the
  // "coa" brand and the check reads the wrong key on a non-coa deployment.
  it("sets SSM_PREFIX on the runtime to the deployment prefix", () => {
    createStack({ resource_prefix: "scl" }).hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      { EnvironmentVariables: Match.objectLike({ SSM_PREFIX: "/scl" }) },
    );
  });
});

describe("ServeStack - GRAPH_URI_TEMPLATE reader/writer alignment", () => {
  // Serve reads the named graphs that metric-service and ontology-engine write.
  // If its prefix stops matching their base, it matches zero graphs and the
  // symptom is "no metrics published", not an error. These pin that invariant.
  it("derives the template from DEFAULT_GRAPH_URI_BASE, the writers' base", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        GRAPH_URI_TEMPLATE: `${DEFAULT_GRAPH_URI_BASE}/{namespace}`,
      }),
    });
  });

  it("keeps the {namespace} placeholder query_utils requires", () => {
    // query_utils.resolve_graph_uri_template() raises ValueError without it.
    const runtimes = createStack().findResources(
      "AWS::BedrockAgentCore::Runtime",
    );
    const values = Object.values(runtimes);
    expect(values.length).toBeGreaterThan(0);
    for (const runtime of values) {
      const template = runtime.Properties.EnvironmentVariables
        .GRAPH_URI_TEMPLATE as string;
      expect(template).toContain("{namespace}");
      expect(template.split("{namespace}")[0]).toBe(
        `${DEFAULT_GRAPH_URI_BASE}/`,
      );
    }
  });

  it("throws on a graph_uri_template context override instead of ignoring it", () => {
    expect(() =>
      createStack({
        graph_uri_template: "https://someone-elses-base.example/{namespace}",
      }),
    ).toThrow(/graph_uri_template.*was removed/s);
  });

  it("names DEFAULT_GRAPH_URI_BASE in that error so the fix is actionable", () => {
    expect(() =>
      createStack({ graph_uri_template: "https://x.example/{namespace}" }),
    ).toThrow(/DEFAULT_GRAPH_URI_BASE/);
  });
});

describe("ServeStack - SERVE_VKG_TRANSLATION_TIMEOUT_S wiring", () => {
  const envOf = (template: Template): Record<string, unknown> => {
    const runtimes = template.findResources("AWS::BedrockAgentCore::Runtime");
    return Object.values(runtimes)[0].Properties.EnvironmentVariables;
  };

  it("omits the var when the context key is unset", () => {
    expect(envOf(createStack())).not.toHaveProperty(
      "SERVE_VKG_TRANSLATION_TIMEOUT_S",
    );
  });

  it("passes an explicit 0 through as a string (presence-checked, not truthy)", () => {
    // The load-bearing case: a numeric 0 in cdk.json context is falsy in JS, so a
    // truthiness check would drop it. serve-stack uses `!== undefined`, so it must
    // survive as "0" and be clamped downstream rather than silently ignored.
    expect(
      envOf(createStack({ serve_vkg_translation_timeout_s: 0 })),
    ).toMatchObject({ SERVE_VKG_TRANSLATION_TIMEOUT_S: "0" });
  });

  it("passes a set value through verbatim", () => {
    expect(
      envOf(createStack({ serve_vkg_translation_timeout_s: 120 })),
    ).toMatchObject({ SERVE_VKG_TRANSLATION_TIMEOUT_S: "120" });
  });
});

describe("ServeStack - parameter read is deliberately broad", () => {
  // Asserted so a well-meaning tightening cannot break serve silently. The serve
  // runtime legitimately reads across the whole `${ssmPrefix}` tree — `/issuer`,
  // `/userpool-client-id`, `/serve/*`, `/opensearch/*` — and scoping it to a subtree
  // presents as a runtime AccessDenied that reads as a config error.
  //
  // The consequence, accepted rather than fixed: the Databricks connector parameters
  // are readable here too, making them a metadata side channel for workspace host,
  // credential-secret ARN and role ARN. Nothing in that payload is secret, and the
  // ExternalId's property that matters is that COA derives it server-side, not that it
  // is secret. Closing it needs an explicit Deny here and on the MCP role.
  it("keeps ssm:GetParameter on the whole prefix tree, not a connectors subtree", () => {
    const template = createStack();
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
});

// The image is an arm64 OCI index, which ECR BASIC scanning silently refuses, so CVE regressions go unnoticed.
// The Dockerfile pins the base digest and runs `dnf upgrade --releasever=latest` to pull in AL2023 security updates.
describe("context-manager Dockerfile CVE hygiene", () => {
  const dockerfile = fs.readFileSync(
    path.join(
      __dirname,
      "..",
      "..",
      "..",
      "packages",
      "context-manager",
      "Dockerfile",
    ),
    "utf8",
  );

  test("pins the base image to a digest, not a mutable tag", () => {
    const from = dockerfile.match(
      /^FROM .*amazonlinux:2023-minimal(@sha256:[a-f0-9]{64})?/m,
    );
    expect(from).not.toBeNull();
    expect(from?.[1]).toMatch(/@sha256:[a-f0-9]{64}/);
    expect(dockerfile).not.toMatch(/amazonlinux:2023-minimal\s*$/m);
  });

  test("runs dnf upgrade against the latest AL2023 release so OS security updates are applied", () => {
    // AL2023 locks dnf to the base image's repo snapshot; without
    // --releasever=latest a stale digest pin freezes the OS patch level.
    expect(dockerfile).toMatch(/dnf upgrade -y --releasever=latest/);
  });

  test("never ships a pip with a vendored SBOM", () => {
    expectNoVendoredPipSbom(dockerfile);
  });
});

describe("ServeStack - Cedar policy source", () => {
  // Serve denies every query when it has no Roles table, and uses the shipped
  // seed policies only under the dev/test opt-in ALLOW_WITHOUT_ROLES. The
  // deployed runtime must therefore always carry the table (and the region the
  // shared policy loader needs), and must never carry the opt-in.
  it("passes ROLES_TABLE_NAME and AWS_REGION to the runtime", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        ROLES_TABLE_NAME: Match.anyValue(),
        AWS_REGION: Match.anyValue(),
      }),
    });
  });

  it("never sets the ALLOW_WITHOUT_ROLES seed-policy opt-in", () => {
    const runtimes = createStack().findResources(
      "AWS::BedrockAgentCore::Runtime",
    );
    expect(Object.keys(runtimes).length).toBeGreaterThan(0);
    for (const runtime of Object.values(runtimes)) {
      expect(runtime.Properties.EnvironmentVariables).not.toHaveProperty(
        "ALLOW_WITHOUT_ROLES",
      );
    }
  });

  // Serve trusts a caller named in the request body only under the local-run
  // switch ALLOW_BODY_IDENTITY; the deployed runtime must never carry it.
  it("never sets the ALLOW_BODY_IDENTITY local-run switch", () => {
    const runtimes = createStack().findResources(
      "AWS::BedrockAgentCore::Runtime",
    );
    expect(Object.keys(runtimes).length).toBeGreaterThan(0);
    for (const runtime of Object.values(runtimes)) {
      expect(runtime.Properties.EnvironmentVariables).not.toHaveProperty(
        "ALLOW_BODY_IDENTITY",
      );
    }
  });
});

// Graph Tier 1 is dark unless `serve_graph_tier1` is passed, and serve reaches the
// EvaluateMetrics route only through `serve_evaluate_api_url` (structured requests and graph Tier 1 fail closed without it).
describe("ServeStack - graph Tier 1 and the EvaluateMetrics route", () => {
  // The test stack is in us-east-1 (createStack), so its route is too.
  const ROUTE = "https://abc123def4.execute-api.us-east-1.amazonaws.com/prod/";

  it("sets neither SERVE_GRAPH_TIER1 nor COA_EVALUATE_API_URL unless the context keys are passed", () => {
    const runtimes = createStack().findResources(
      "AWS::BedrockAgentCore::Runtime",
    );
    for (const runtime of Object.values(runtimes)) {
      expect(runtime.Properties.EnvironmentVariables).not.toHaveProperty(
        "SERVE_GRAPH_TIER1",
      );
      expect(runtime.Properties.EnvironmentVariables).not.toHaveProperty(
        "COA_EVALUATE_API_URL",
      );
    }
  });

  it("passes serve_graph_tier1 and serve_evaluate_api_url through to the runtime", () => {
    createStack({
      serve_graph_tier1: "true",
      serve_evaluate_api_url: ROUTE,
    }).hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        SERVE_GRAPH_TIER1: "true",
        COA_EVALUATE_API_URL: ROUTE,
      }),
    });
  });

  it.each([
    ["not execute-api", "https://example.test/prod/"],
    [
      "not https",
      "http://abc123def4.execute-api.us-east-1.amazonaws.com/prod/",
    ],
    [
      "a look-alike host",
      "https://abc123def4.execute-api.us-east-1.amazonaws.com.example.test/prod/",
    ],
    [
      "another region",
      "https://abc123def4.execute-api.us-west-2.amazonaws.com/prod/",
    ],
    ["no stage", "https://abc123def4.execute-api.us-east-1.amazonaws.com/"],
    [
      "more than a stage",
      "https://abc123def4.execute-api.us-east-1.amazonaws.com/prod/namespaces/",
    ],
    [
      "a port",
      "https://abc123def4.execute-api.us-east-1.amazonaws.com:8443/prod/",
    ],
    [
      "a query",
      "https://abc123def4.execute-api.us-east-1.amazonaws.com/prod/?x=1",
    ],
  ])("refuses an EvaluateMetrics route with %s", (_, url) => {
    expect(() => createStack({ serve_evaluate_api_url: url })).toThrow(
      /serve_evaluate_api_url/,
    );
  });
});

// The Tier 1 metric refresh interval. The runtime keeps its hourly default unless
// `serve_tier1_refresh_interval_s` is passed; coa-dev passes 60 so a console-created metric answers within a minute.
describe("ServeStack - the Tier 1 refresh interval", () => {
  it("sets no SERVE_TIER1_REFRESH_INTERVAL_S unless the context key is passed", () => {
    const runtimes = createStack().findResources(
      "AWS::BedrockAgentCore::Runtime",
    );
    for (const runtime of Object.values(runtimes)) {
      expect(runtime.Properties.EnvironmentVariables).not.toHaveProperty(
        "SERVE_TIER1_REFRESH_INTERVAL_S",
      );
    }
  });

  it("passes serve_tier1_refresh_interval_s through to the runtime", () => {
    createStack({
      serve_tier1_refresh_interval_s: "60",
    }).hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        SERVE_TIER1_REFRESH_INTERVAL_S: "60",
      }),
    });
  });

  it.each(["", "59", "0", "-60", "86401", "60.5", "abc", "1e3"])(
    "refuses a refresh interval of %p (whole seconds in [60, 86400] only)",
    (value) => {
      expect(() =>
        createStack({ serve_tier1_refresh_interval_s: value }),
      ).toThrow(/serve_tier1_refresh_interval_s/);
    },
  );
});

describe("ServeStack with a long resource_prefix", () => {
  it("keeps every OpenSearch Serverless name valid", () => {
    // Long enough to shorten the proxy and serve read-only access policy names
    // (prefix + env over 15 characters), short enough for the AgentCore memory
    // name's own 48-character limit, which LONG_PREFIX_CONTEXT exceeds.
    const template = createStack({
      resource_prefix: "coa-demo-long",
      env: "staging",
    });
    expectValidAossNames(template, 2);
  });
});

describe("ServeStack - AOSS data access", () => {
  it("names every aoss:APIAccessAll role in an AOSS data-access policy", () => {
    expectAossGrantsCoveredByDataPolicies(createStack());
  });
});

describe("ServeStack - RDF_SPARQL graph sources", () => {
  const runtimeEnv = (template: Template): Record<string, unknown> => {
    const runtimes = Object.values(
      template.findResources("AWS::BedrockAgentCore::Runtime"),
    ) as any[];
    expect(runtimes).toHaveLength(1);
    return runtimes[0].Properties.EnvironmentVariables ?? {};
  };
  const neptuneStatements = (template: Template) =>
    Object.values(template.findResources("AWS::IAM::Policy"))
      .flatMap((p: any) => p.Properties.PolicyDocument.Statement)
      .filter((s: any) => JSON.stringify(s.Action).includes("neptune-db:"));
  /** 8182 egress to the VPC CIDR (an import from the VPC's stack). */
  const cidr8182Egress = (template: Template) =>
    Object.values(template.findResources("AWS::EC2::SecurityGroup"))
      .flatMap((sg: any) => sg.Properties.SecurityGroupEgress ?? [])
      .filter((e: any) => e.FromPort === 8182 && typeof e.CidrIp === "object");
  const PEER = {
    jdbc_peer_vpc_id: "vpc-peer123",
    jdbc_peer_cidrs: "10.20.0.0/16",
  };

  it("reaches a graph source in the VPC by CIDR", () => {
    // A graph source is a customer cluster outside the platform Neptune SG.
    expect(cidr8182Egress(createStack())).toEqual([
      expect.objectContaining({
        Description: "SPARQL (graph source) within VPC",
        CidrIp: { "Fn::ImportValue": expect.stringMatching(/CidrBlock/) },
      }),
    ]);
  });

  it("no longer reads the retired serve_sparql_strategy context", () => {
    const env = runtimeEnv(createStack({ serve_sparql_strategy: "true" }));
    expect(env).not.toHaveProperty("SERVE_SPARQL_STRATEGY");
  });

  const PLATFORM =
    "arn:aws:neptune-db:us-east-1:123456789012:cluster:test-cluster/*";
  const bySid = (template: Template) =>
    Object.fromEntries(neptuneStatements(template).map((s: any) => [s.Sid, s]));
  /** The clusters a graph source's data may be read on: each a cluster resource id's data ARN. */
  const sourceDataClusters = (template: Template): string[] =>
    [bySid(template).ServeNeptuneSourceDataRead.Resource]
      .flat()
      .map((r: unknown) => JSON.stringify(r));

  it("reads the ontology (T-Box) on the platform cluster only, and reads nothing else", () => {
    const statements = neptuneStatements(createStack());
    expect(bySid(createStack()).ServeNeptuneOntologyRead.Resource).toBe(
      PLATFORM,
    );
    for (const s of statements) {
      expect(s.Action).toBe("neptune-db:ReadDataViaQuery");
    }
  });

  it("reads a graph source's data only on this deployment's own cluster", () => {
    expect(sourceDataClusters(createStack())).toEqual([
      JSON.stringify(PLATFORM),
    ]);
    const policies = bySid(createStack());
    expect(policies.ServeNeptuneSourceDataRead.Condition).toEqual({
      StringEquals: { "neptune-db:QueryLanguage": "Sparql" },
    });
    expect(policies.ServeNeptuneOntologyRead.Condition).toBeUndefined();
  });

  it("also reads it on each cluster graph_source_neptune_clusters names, and only those", () => {
    const clusters = sourceDataClusters(
      createStack({
        graph_source_neptune_clusters:
          "cluster-AAAAAAAAAAAAAAAAAAAAAAAAAA, cluster-BBBBBBBBBBBBBBBBBBBBBBBBBB",
      }),
    );
    expect(clusters).toHaveLength(3);
    expect(clusters[0]).toBe(JSON.stringify(PLATFORM));
    expect(clusters[1]).toMatch(
      /neptune-db:us-east-1:123456789012:cluster-AAAAAAAAAAAAAAAAAAAAAAAAAA\/\*/,
    );
    expect(clusters[2]).toMatch(
      /neptune-db:us-east-1:123456789012:cluster-BBBBBBBBBBBBBBBBBBBBBBBBBB\/\*/,
    );
    expect(clusters.join()).not.toContain(":*/*");
  });

  it.each([
    "*",
    "cluster-*",
    "coa-dev-demo-graph",
    "arn:aws:neptune-db:us-east-1:123456789012:cluster-AAAA/*",
    "cluster-lowercase",
  ])("graph_source_neptune_clusters refuses %p at synth", (value) => {
    expect(() =>
      createStack({
        graph_source_neptune_clusters: `cluster-OK,${value}`,
      }),
    ).toThrow(/graph_source_neptune_clusters/);
  });

  it("adds SPARQL egress to each peer network", () => {
    const template = createStack(PEER);
    template.hasResourceProperties("AWS::EC2::SecurityGroup", {
      SecurityGroupEgress: Match.arrayWith([
        Match.objectLike({
          IpProtocol: "tcp",
          FromPort: 8182,
          ToPort: 8182,
          CidrIp: "10.20.0.0/16",
        }),
      ]),
    });
  });
});

// Every model, embedding and memory call of serve goes through ONE dedicated role,
// coa-dev-serve-bedrock, assumed by the serve runtime role alone; the runtime role keeps no Bedrock grant.
describe("ServeStack - the dedicated Bedrock role", () => {
  const template = createStack();
  const roles = template.findResources("AWS::IAM::Role");
  const [bedrockId, bedrock]: [string | undefined, any] = Object.entries(
    roles,
  ).find(
    ([, r]) =>
      r.Properties?.RoleName ===
      `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-serve-bedrock`,
  ) ?? [undefined, undefined];
  const runtimeId = Object.keys(roles).find((id) =>
    id.includes("AgentCoreRuntimeExecutionRole"),
  );
  const policiesOf = (roleId: string | undefined) =>
    Object.values(template.findResources("AWS::IAM::Policy"))
      .filter((p: any) =>
        (p.Properties?.Roles ?? []).some((r: any) => r?.Ref === roleId),
      )
      .flatMap((p: any) => p.Properties.PolicyDocument.Statement as any[]);
  const list = (v: unknown) => (Array.isArray(v) ? v : [v]);
  const profile = (id: string) =>
    `arn:aws:bedrock:*:123456789012:inference-profile/${id}`;
  const model = (id: string) => `arn:aws:bedrock:*::foundation-model/${id}`;
  const queryModel = DEFAULT_BEDROCK_LLM_MODEL_ID;
  const routed = queryModel.slice(queryModel.indexOf(".") + 1);
  const guardrails = "arn:aws:bedrock:us-east-1:123456789012:guardrail/*";

  it("exists once, named coa-dev-serve-bedrock, with a 1 h maximum session", () => {
    expect(bedrockId).toBeDefined();
    expect(bedrock.Properties.MaxSessionDuration).toBe(3600);
  });

  it("trusts exactly the serve runtime role, in this account", () => {
    expect(bedrock.Properties.AssumeRolePolicyDocument.Statement).toEqual([
      {
        Action: "sts:AssumeRole",
        Effect: "Allow",
        Principal: { AWS: { "Fn::GetAtt": [runtimeId, "Arn"] } },
        Condition: { StringEquals: { "aws:PrincipalAccount": "123456789012" } },
      },
    ]);
  });

  // Development retains unrestricted model selection by default.
  const anyModel = [
    "arn:aws:bedrock:*:123456789012:inference-profile/*",
    "arn:aws:bedrock:*::foundation-model/*",
  ];

  it("allows any model (main's scope), the embeddings, the memory actions on this runtime's memory and ApplyGuardrail", () => {
    const statements = policiesOf(bedrockId).map((s: any) => ({
      Effect: s.Effect,
      Action: list(s.Action).sort(),
      Resource: list(s.Resource)
        .map((r: any) => (typeof r === "string" ? r : JSON.stringify(r)))
        .sort(),
    }));
    const memoryArn = JSON.stringify({
      "Fn::GetAtt": [
        Object.keys(template.findResources("AWS::BedrockAgentCore::Memory"))[0],
        "MemoryArn",
      ],
    });
    expect(statements).toEqual(
      expect.arrayContaining([
        {
          Effect: "Allow",
          Action: [
            "bedrock:InvokeModel",
            "bedrock:InvokeModelWithResponseStream",
          ],
          Resource: [...anyModel].sort(),
        },
        {
          Effect: "Allow",
          Action: ["bedrock:InvokeModel"],
          Resource: [
            model("amazon.titan-embed-text-v2:0"),
            model("cohere.embed-v4:0"),
            profile("us.cohere.embed-v4:0"),
          ].sort(),
        },
        {
          Effect: "Allow",
          Action: [
            "bedrock-agentcore:CreateEvent",
            "bedrock-agentcore:DeleteEvent",
            "bedrock-agentcore:GetEvent",
            "bedrock-agentcore:ListActors",
            "bedrock-agentcore:ListEvents",
            "bedrock-agentcore:ListSessions",
          ],
          Resource: [memoryArn],
        },
        {
          Effect: "Allow",
          Action: ["bedrock:ApplyGuardrail"],
          Resource: [guardrails],
        },
      ]),
    );
    expect(statements).toHaveLength(4);
    const narrow = statements.filter(
      (s) =>
        s.Resource[0] !== guardrails &&
        s.Resource.join() !== [...anyModel].sort().join(),
    );
    expect(narrow).toHaveLength(2);
    for (const s of narrow) {
      for (const r of s.Resource) expect(r).not.toMatch(/\/\*$|^\*$/);
    }
  });

  // Serve screens retrieved chunks with ApplyGuardrail and sends guardrailConfig on Converse; both are authorized
  // against the guardrail, so without this grant every screen is denied (and the chunk screener lets the chunk through).
  it("may apply this account's guardrails in this region, and no other Bedrock action on them", () => {
    const onGuardrails = policiesOf(bedrockId).filter((s: any) =>
      list(s.Resource).includes(guardrails),
    );
    expect(onGuardrails).toEqual([
      expect.objectContaining({
        Effect: "Allow",
        Action: "bedrock:ApplyGuardrail",
      }),
    ]);
  });

  const invokeResources = (t: Template, roleName: string, action: string) => {
    const [roleId] = Object.entries(t.findResources("AWS::IAM::Role")).find(
      ([, r]: [string, any]) => r.Properties?.RoleName === roleName,
    )!;
    return Object.values(t.findResources("AWS::IAM::Policy"))
      .filter((p: any) =>
        (p.Properties?.Roles ?? []).some((r: any) => r?.Ref === roleId),
      )
      .flatMap((p: any) => p.Properties.PolicyDocument.Statement as any[])
      .filter((st: any) => list(st.Action).includes(action))
      .flatMap((st: any) => list(st.Resource));
  };
  const roleName = `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-serve-bedrock`;

  // With a guardrail profile (the Standard tier), ApplyGuardrail must also be allowed on the profile in every
  // destination Region. The runtime role held that grant on main; the Bedrock calls now run on this role.
  it("may apply the guardrail profile in every Region when guardrail_profile is set, and only then", () => {
    const profileArn =
      "arn:aws:bedrock:*:123456789012:guardrail-profile/apac.guardrail.v1:0";
    expect(
      invokeResources(
        createStack({ guardrail_profile: "apac.guardrail.v1:0" }),
        roleName,
        "bedrock:ApplyGuardrail",
      ),
    ).toEqual([guardrails, profileArn]);
    expect(
      invokeResources(createStack(), roleName, "bedrock:ApplyGuardrail"),
    ).toEqual([guardrails]);
  });

  it.each([
    ["prod", undefined],
    ["staging", []],
    ["prod", ["us.anthropic.claude-haiku-4-5"]],
    ["dev", ["us.anthropic.claude-haiku-4-5"]],
  ] as const)("scopes %s query model overrides to %j", (env, configured) => {
    const llm = "us.example.query-v1:0";
    const overrides = configured?.length ? [...configured] : [llm];
    const stack = createStack(
      { env },
      {
        bedrockLlmModelId: llm,
        allowedOverrideModels: configured && [...configured],
      },
    );
    stack.hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        BEDROCK_MODEL_ID: llm,
        ALLOWED_OVERRIDE_MODELS: overrides.join(","),
      }),
    });
    const role = `${DEFAULT_RESOURCE_PREFIX}-${env}-serve-bedrock`;
    // The router's model runs on this role too, so it is always granted.
    const modelResources = [
      ...new Set([llm, DEFAULT_BEDROCK_ROUTER_MODEL_ID, ...overrides]),
    ].flatMap((id) => [profile(id), model(id.slice(id.indexOf(".") + 1))]);
    expect(
      invokeResources(
        stack,
        role,
        "bedrock:InvokeModelWithResponseStream",
      ).sort(),
    ).toEqual(modelResources.sort());
    const sync = invokeResources(stack, role, "bedrock:InvokeModel");
    expect(sync).toEqual(
      expect.arrayContaining([...modelResources, model("cohere.embed-v4:0")]),
    );
    for (const resource of anyModel) expect(sync).not.toContain(resource);
  });

  it.each([
    { bedrockLlmModelId: "*" },
    { allowedOverrideModels: ["us.example.model-?"] },
    { bedrockEmbedModelId: "example.*" },
  ])("rejects IAM patterns in configured model IDs %j", (props) => {
    expect(() => createStack({ env: "prod" }, props)).toThrow(/model id/i);
  });

  // Serve embeds every query with the configured embedding model, on this role.
  it("may invoke the configured embedding model", () => {
    const resources = invokeResources(
      createStack({}, { bedrockEmbedModelId: "eu.cohere.embed-v4:0" }),
      roleName,
      "bedrock:InvokeModel",
    );
    expect(resources).toEqual(
      expect.arrayContaining([
        profile("eu.cohere.embed-v4:0"),
        model("cohere.embed-v4:0"),
      ]),
    );
  });

  it("leaves the serve runtime role no Bedrock or memory Allow, and sts:AssumeRole only on that role and the DataZone project-access role", () => {
    const allows = policiesOf(runtimeId).filter(
      (s: any) => s.Effect === "Allow",
    );
    const bedrockAllows = allows.filter((s: any) =>
      list(s.Action).some(
        (a: string) =>
          a.startsWith("bedrock:") ||
          /^bedrock-agentcore:(CreateEvent|DeleteEvent|ListEvents|GetEvent|ListSessions|ListActors|\*)$/.test(
            a,
          ),
      ),
    );
    expect(bedrockAllows).toEqual([]);
    const assume = allows.filter((s: any) =>
      list(s.Action).includes("sts:AssumeRole"),
    );
    expect(assume).toEqual([
      expect.objectContaining({
        Action: "sts:AssumeRole",
        Resource: { "Fn::GetAtt": [bedrockId, "Arn"] },
      }),
      expect.objectContaining({
        Action: "sts:AssumeRole",
        Sid: "ServeDataZoneProjectAccessAssume",
        Resource: { Ref: expect.stringMatching(/dzprojectaccessrolearn/) },
      }),
    ]);
  });

  it("grants serve no DataZone action of its own: it reads scan columns only through the project-access role", () => {
    const datazone = policiesOf(runtimeId).filter((s: any) =>
      list(s.Action).some((a: string) => a.startsWith("datazone:")),
    );
    expect(datazone).toEqual([]);
  });

  it("tells serve which role to assume (COA_BEDROCK_ROLE_ARN)", () => {
    template.hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        COA_BEDROCK_ROLE_ARN: { "Fn::GetAtt": [bedrockId, "Arn"] },
      }),
    });
  });
});

describe("ServeStack - teardown", () => {
  // AgentCore's ENIs keep AgentCoreSG in use for hours after the runtime is
  // deleted. Retained, the stack deletes at once instead of failing on the group
  // and keeping storage, authnz and network alive; destroy.sh deletes the group.
  it("retains the runtime security group and tags it for destroy.sh", () => {
    createStack().hasResource("AWS::EC2::SecurityGroup", {
      DeletionPolicy: "Retain",
      UpdateReplacePolicy: "Retain",
      Properties: Match.objectLike({
        GroupDescription: "AgentCore Runtime - Context Manager",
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

// The one Tier 1 LLM switch (`serve_tier1_llm_matcher`): off by default; on, the matcher uses the query model.
describe("ServeStack - Tier 1 LLM matcher switch", () => {
  const runtimeEnv = (template: Template): Record<string, unknown> => {
    const runtimes = Object.values(
      template.findResources("AWS::BedrockAgentCore::Runtime"),
    ) as any[];
    return runtimes[0].Properties.EnvironmentVariables ?? {};
  };

  it("is off by default: spaCy only, no matcher model", () => {
    const env = runtimeEnv(createStack());
    expect(env.TIER1_MATCHER_MODE).toBe("spacy");
    expect(env).not.toHaveProperty("TIER1_MATCHER_MODEL_ID");
    expect(env).not.toHaveProperty("TIER1_PLUGINS");
  });

  it.each(["true", "True", true])(
    "turns on with %p, with the query model",
    (value) => {
      const env = runtimeEnv(createStack({ serve_tier1_llm_matcher: value }));
      expect(env.TIER1_MATCHER_MODE).toBe("cascade");
      expect(env.TIER1_MATCHER_MODEL_ID).toBe(DEFAULT_BEDROCK_LLM_MODEL_ID);
      expect(env.TIER1_MATCHER_MODEL_ID).toBe(env.BEDROCK_MODEL_ID);
    },
  );

  it.each(["false", " false ", false])(
    "stays off with %p: spaCy only, no matcher model",
    (value) => {
      const env = runtimeEnv(createStack({ serve_tier1_llm_matcher: value }));
      expect(env.TIER1_MATCHER_MODE).toBe("spacy");
      expect(env).not.toHaveProperty("TIER1_MATCHER_MODEL_ID");
    },
  );

  it.each(["llm", "yes", "maybe", ""])("refuses %p at synth", (value) => {
    expect(() => createStack({ serve_tier1_llm_matcher: value })).toThrow(
      /serve_tier1_llm_matcher must be true or false/,
    );
  });

  // The key this switch replaced must not be ignored silently: -c tier1_matcher_mode=cascade would otherwise
  // leave the LLM matcher off.
  it.each(["spacy", "cascade", "llm"])(
    "refuses the replaced tier1_matcher_mode=%p at synth, naming its replacement",
    (value) => {
      expect(() => createStack({ tier1_matcher_mode: value })).toThrow(
        /tier1_matcher_mode is replaced by serve_tier1_llm_matcher/,
      );
    },
  );
});

describe("ServeStack private deployment mode lock (#1769)", () => {
  const POLICY = "AWS::BedrockAgentCore::ResourcePolicy";

  it("adds no resource policy without agentCoreVpcEndpointId (public mode)", () => {
    createStack().resourceCountIs(POLICY, 0);
  });

  it("locks the runtime and its DEFAULT endpoint to the endpoint", () => {
    const t = createStack(
      {},
      { agentCoreVpcEndpointId: "vpce-0123456789abcdef0" },
    );
    t.resourceCountIs(POLICY, 2);
    const policies = JSON.stringify(t.findResources(POLICY));
    expect(policies).toContain("vpce-0123456789abcdef0");
    expect(policies).toContain("DenyOutsideCoaVpce");
    expect(policies).toContain("/runtime-endpoint/DEFAULT");
  });
});
