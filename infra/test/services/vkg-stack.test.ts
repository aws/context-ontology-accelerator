// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Template, Match } from "aws-cdk-lib/assertions";
import { VkgStack } from "../../lib/stacks/services/vkg-stack";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { DEFAULT_RESOURCE_PREFIX, DEFAULT_ENV } from "../../lib/constants";
import { expectEveryTaskCanPullGuardDutyAgent } from "../utils/guardduty-agent-assertions";

const TEST_CONTEXT = {
  resource_prefix: DEFAULT_RESOURCE_PREFIX,
  env: DEFAULT_ENV,
  "aws:cdk:bundling-stacks": [],
};

const PREFIX = `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}`;

/** Every IAM statement with a `logs:` action: its role's logical id, actions and ARNs. */
function logsGrants(t: Template) {
  const flat = (v: unknown): string => {
    if (typeof v === "string") return v;
    const o = v as { "Fn::Join"?: [string, unknown[]]; Ref?: string };
    if (o["Fn::Join"]) return o["Fn::Join"][1].map(flat).join(o["Fn::Join"][0]);
    return o.Ref ? `\${${o.Ref}}` : JSON.stringify(v);
  };
  type Statement = { Action: string | string[]; Resource: unknown };
  type Policy = {
    Properties: {
      Roles: { Ref: string }[];
      PolicyDocument: { Statement: Statement[] };
    };
  };
  return Object.values(t.findResources("AWS::IAM::Policy")).flatMap((p) => {
    const { Roles, PolicyDocument } = (p as Policy).Properties;
    return PolicyDocument.Statement.filter((st) =>
      [st.Action].flat().some((a) => a.startsWith("logs:")),
    ).map((st) => ({
      role: Roles.map((r) => r.Ref).join(","),
      actions: [st.Action].flat(),
      resources: [st.Resource].flat().map(flat),
    }));
  });
}

/**
 * Render a VkgStack template with additional CDK context merged over the
 * defaults. Each call gets its own App so context does not leak between tests.
 */
function renderVkgWithContext(
  extraContext: Record<string, unknown>,
): Template {
  const app = new cdk.App({ context: { ...TEST_CONTEXT, ...extraContext } });
  const network = new NetworkStack(app, "CtxNetwork");
  const bucketStack = new cdk.Stack(app, "CtxBucketStack");
  const bucket = new s3.Bucket(bucketStack, "OntologyBucket", {
    bucketName: `${PREFIX}-ontology-artifacts`,
  });
  return Template.fromStack(
    new VkgStack(app, "CtxVkg", {
      network,
      serviceNamespace: network.serviceNamespace,
      ontologyBucket: bucket,
    }),
  );
}

describe("VkgStack", () => {
  let template: Template;

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const network = new NetworkStack(app, "TestNetwork");
    const bucketStack = new cdk.Stack(app, "BucketStack");
    const bucket = new s3.Bucket(bucketStack, "OntologyBucket", {
      bucketName: `${PREFIX}-ontology-artifacts`,
    });

    template = Template.fromStack(
      new VkgStack(app, "TestVkg", {
        network,
        serviceNamespace: network.serviceNamespace,
        ontologyBucket: bucket,
      }),
    );
  });

  test("lets the task execution role pull the GuardDuty Fargate agent", () => {
    expectEveryTaskCanPullGuardDutyAgent(template, 1, "${AWS::Region}");
  });

  test("creates ECS cluster for VKG service", () => {
    template.hasResourceProperties("AWS::ECS::Cluster", {
      ClusterName: `${PREFIX}-vkg-cluster`,
    });
  });

  test("does not create its own Cloud Map namespace (uses shared from NetworkStack)", () => {
    const namespaces = template.findResources(
      "AWS::ServiceDiscovery::PrivateDnsNamespace",
    );
    expect(Object.keys(namespaces).length).toBe(0);
  });

  test("creates Fargate task definition with correct sizing", () => {
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      Family: `${PREFIX}-vkg-service`,
      Cpu: "1024",
      Memory: "2048",
      RequiresCompatibilities: ["FARGATE"],
      NetworkMode: "awsvpc",
    });
  });

  test("task definition has container with port mapping", () => {
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({
          Name: `${PREFIX}-ontop`,
          PortMappings: Match.arrayWith([
            Match.objectLike({
              ContainerPort: 8080,
              Protocol: "tcp",
            }),
          ]),
        }),
      ]),
    });
  });

  test("container has health check configured", () => {
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({
          HealthCheck: Match.objectLike({
            Command: Match.arrayWith(["CMD-SHELL"]),
          }),
        }),
      ]),
    });
  });

  test("container has required environment variables", () => {
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({
          Environment: Match.arrayWith([
            Match.objectLike({ Name: "ONTOLOGY_BUCKET" }),
            Match.objectLike({ Name: "ONTOLOGY_PREFIX", Value: "ontologies/" }),
            Match.objectLike({ Name: "ENDPOINT_PORT", Value: "8080" }),
          ]),
        }),
      ]),
    });
  });

  test("container sets Ontop heap via ONTOP_JAVA_ARGS, not the dead JAVA_OPTS", () => {
    // The Ontop launcher ignores JAVA_OPTS, which would leave the heap unbounded.
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({
          Environment: Match.arrayWith([
            Match.objectLike({ Name: "ONTOP_JAVA_ARGS", Value: "-Xmx1536m -Xms512m -Dserver.address=127.0.0.1" }),
          ]),
        }),
      ]),
    });
    // Guard: JAVA_OPTS must NOT appear in any container environment.
    const taskDefs = template.findResources("AWS::ECS::TaskDefinition");
    for (const td of Object.values(taskDefs)) {
      for (const container of td.Properties.ContainerDefinitions ?? []) {
        for (const envVar of container.Environment ?? []) {
          expect(envVar.Name).not.toBe("JAVA_OPTS");
        }
      }
    }
  });

  test("reload Lambda carries the task-sizing env as the single source of truth", () => {
    // The reload Lambda re-registers the per-namespace task def from these env vars, so
    // they must match the CDK-provisioned service.
    template.hasResourceProperties("AWS::Lambda::Function", {
      Environment: {
        Variables: Match.objectLike({
          VKG_TASK_CPU: Match.anyValue(),
          VKG_TASK_MEMORY: Match.anyValue(),
          VKG_ONTOP_JAVA_ARGS: "-Xmx1536m -Xms512m -Dserver.address=127.0.0.1",
        }),
      },
    });
  });

  test("Ontop heap scales with memoryLimitMiB when ontopJavaArgs is not overridden", () => {
    // With a larger task memory and no explicit ontopJavaArgs, the heap derives
    // from memory (max ~=75%, initial ~=25%) so raising memory alone scales the
    // heap in step — 8192 -> -Xmx6144m -Xms2048m. Both the container and the
    // reload Lambda must carry the derived value so they stay in lockstep.
    const app = new cdk.App({ context: TEST_CONTEXT });
    const network = new NetworkStack(app, "ScaleNetwork");
    const bucketStack = new cdk.Stack(app, "ScaleBucketStack");
    const bucket = new s3.Bucket(bucketStack, "OntologyBucket", {
      bucketName: `${PREFIX}-ontology-artifacts`,
    });
    const scaled = Template.fromStack(
      new VkgStack(app, "ScaleVkg", {
        network,
        serviceNamespace: network.serviceNamespace,
        ontologyBucket: bucket,
        memoryLimitMiB: 8192,
      }),
    );
    scaled.hasResourceProperties("AWS::ECS::TaskDefinition", {
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({
          Environment: Match.arrayWith([
            Match.objectLike({ Name: "ONTOP_JAVA_ARGS", Value: "-Xmx6144m -Xms2048m -Dserver.address=127.0.0.1" }),
          ]),
        }),
      ]),
    });
    scaled.hasResourceProperties("AWS::Lambda::Function", {
      Environment: {
        Variables: Match.objectLike({
          VKG_TASK_MEMORY: "8192",
          VKG_ONTOP_JAVA_ARGS: "-Xmx6144m -Xms2048m -Dserver.address=127.0.0.1",
        }),
      },
    });
  });

  test("Ontop binds to loopback even when ontopJavaArgs is overridden", () => {
    // Only translate-server talks to Ontop, over localhost:8081, and the task
    // maps only port 8080. Binding Spring Boot to 127.0.0.1 keeps Ontop's
    // endpoint unreachable from outside the task even if the security group
    // or port mappings change. An override sets the other JVM args; the
    // stack appends its loopback flag after them.
    const app = new cdk.App({ context: TEST_CONTEXT });
    const network = new NetworkStack(app, "OverrideNetwork");
    const bucketStack = new cdk.Stack(app, "OverrideBucketStack");
    const bucket = new s3.Bucket(bucketStack, "OntologyBucket", {
      bucketName: `${PREFIX}-ontology-artifacts`,
    });
    const overridden = Template.fromStack(
      new VkgStack(app, "OverrideVkg", {
        network,
        serviceNamespace: network.serviceNamespace,
        ontologyBucket: bucket,
        ontopJavaArgs: "-Xmx2g",
      }),
    );
    overridden.hasResourceProperties("AWS::ECS::TaskDefinition", {
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({
          Environment: Match.arrayWith([
            Match.objectLike({
              Name: "ONTOP_JAVA_ARGS",
              Value: "-Xmx2g -Dserver.address=127.0.0.1",
            }),
          ]),
        }),
      ]),
    });
    overridden.hasResourceProperties("AWS::Lambda::Function", {
      Environment: {
        Variables: Match.objectLike({
          VKG_ONTOP_JAVA_ARGS: "-Xmx2g -Dserver.address=127.0.0.1",
        }),
      },
    });
  });

  test.each([
    ["blank", ""],
    ["whitespace-only", "   "],
  ])("a %s ontopJavaArgs is treated as unset", (_label, value) => {
    // A blank override must not replace the derived heap: the reload Lambda
    // uses any non-blank VKG_ONTOP_JAVA_ARGS as the heap args, and without
    // -Xmx the launcher would fall back to its 512m default.
    const app = new cdk.App({ context: TEST_CONTEXT });
    const network = new NetworkStack(app, "BlankNetwork");
    const bucketStack = new cdk.Stack(app, "BlankBucketStack");
    const bucket = new s3.Bucket(bucketStack, "OntologyBucket", {
      bucketName: `${PREFIX}-ontology-artifacts`,
    });
    const blank = Template.fromStack(
      new VkgStack(app, "BlankVkg", {
        network,
        serviceNamespace: network.serviceNamespace,
        ontologyBucket: bucket,
        ontopJavaArgs: value,
      }),
    );
    blank.hasResourceProperties("AWS::Lambda::Function", {
      Environment: {
        Variables: Match.objectLike({
          VKG_ONTOP_JAVA_ARGS: "-Xmx1536m -Xms512m -Dserver.address=127.0.0.1",
        }),
      },
    });
  });

  test("an override's own -Dserver.address is superseded by the loopback flag", () => {
    // Java keeps the last -D value for a property, so the stack's flag, which
    // comes last, wins over one in the override.
    const app = new cdk.App({ context: TEST_CONTEXT });
    const network = new NetworkStack(app, "ConflictNetwork");
    const bucketStack = new cdk.Stack(app, "ConflictBucketStack");
    const bucket = new s3.Bucket(bucketStack, "OntologyBucket", {
      bucketName: `${PREFIX}-ontology-artifacts`,
    });
    const conflicting = Template.fromStack(
      new VkgStack(app, "ConflictVkg", {
        network,
        serviceNamespace: network.serviceNamespace,
        ontologyBucket: bucket,
        ontopJavaArgs: "-Xmx2g -Dserver.address=0.0.0.0",
      }),
    );
    conflicting.hasResourceProperties("AWS::Lambda::Function", {
      Environment: {
        Variables: Match.objectLike({
          VKG_ONTOP_JAVA_ARGS: Match.stringLikeRegexp(" -Dserver\\.address=127\\.0\\.0\\.1$"),
        }),
      },
    });
  });

  test("container has CloudWatch logging configured", () => {
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({
          LogConfiguration: Match.objectLike({
            LogDriver: "awslogs",
            Options: Match.objectLike({
              "awslogs-stream-prefix": "vkg",
            }),
          }),
        }),
      ]),
    });
  });

  test("does not create a static VKG service (per-namespace only)", () => {
    const services = template.findResources("AWS::ECS::Service");
    expect(Object.keys(services).length).toBe(0);
  });

  test("no shared task role reads the ontology bucket (per-namespace roles only)", () => {
    // The old shared grant — ontologyBucket.grantRead(taskRole, "ontologies/*")
    // — let every namespace's task read every namespace's prefix. It is gone:
    // no inline IAM policy in the stack references the ontology prefix at all,
    // except the reload Lambda's own s3:ListBucket on ontologies/*/latest/*,
    // which reads no object.
    const policies = template.findResources("AWS::IAM::Policy");
    for (const [id, policy] of Object.entries(policies)) {
      if (id.startsWith("VkgReloadFnServiceRoleDefaultPolicy")) continue;
      const doc = (
        policy as { Properties: { PolicyDocument: unknown } }
      ).Properties.PolicyDocument;
      expect(JSON.stringify(doc)).not.toContain("ontologies/");
    }
    const reloadOnPrefix = reloadStatements(template).filter((st) =>
      JSON.stringify(st).includes("ontologies/"),
    );
    expect(reloadOnPrefix.map((st) => st.Action)).toEqual(["s3:ListBucket"]);
  });

  test("caps per-namespace task roles with a read-only ontology permissions boundary", () => {
    template.hasResourceProperties("AWS::IAM::ManagedPolicy", {
      ManagedPolicyName: `${PREFIX}-vkg-task-boundary`,
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Sid: "OntologyObjectRead",
            Action: "s3:GetObject",
            Effect: "Allow",
          }),
          Match.objectLike({
            Sid: "OntologyBucketList",
            Action: "s3:ListBucket",
            Effect: "Allow",
            Condition: { StringLike: { "s3:prefix": ["ontologies/*"] } },
          }),
        ]),
      },
    });
  });

  test("reload Lambda creates per-namespace task roles only under the strict prefix and only with the boundary", () => {
    // The boundary managed policy's logical id, so the CreateRole condition and
    // the Lambda env var can be asserted to reference exactly this policy.
    const boundaryIds = Object.keys(
      template.findResources("AWS::IAM::ManagedPolicy", {
        Properties: { ManagedPolicyName: `${PREFIX}-vkg-task-boundary` },
      }),
    );
    expect(boundaryIds).toHaveLength(1);
    const boundaryRef = { Ref: boundaryIds[0] };

    const createRole = reloadStatements(template).filter((st) =>
      JSON.stringify(st.Action).includes("iam:CreateRole"),
    );
    expect(createRole).toHaveLength(1);
    const st = createRole[0];
    const resource = JSON.stringify(st.Resource);
    expect(resource).toContain(":role/");
    expect(resource).toContain("-vkg-task-*");
    const cond = st.Condition as { StringEquals: Record<string, unknown> };
    // The condition must name the boundary policy itself, not merely exist: every
    // role the Lambda creates is capped by the read-only ontology boundary.
    expect(cond.StringEquals["iam:PermissionsBoundary"]).toEqual(boundaryRef);
    // CreateRole with tags is also authorized as iam:TagRole, whose request has
    // no iam:PermissionsBoundary key: in the boundary statement every CreateRole
    // was denied. TagRole has its own statement, on the same roles, for the two
    // tag keys the Lambda writes.
    expect(st.Action).toEqual("iam:CreateRole");
    const tagRole = reloadStatements(template).filter((s) =>
      JSON.stringify(s.Action).includes("iam:TagRole"),
    );
    expect(tagRole).toHaveLength(1);
    expect(tagRole[0].Action).toEqual("iam:TagRole");
    expect(JSON.stringify(tagRole[0].Resource)).toEqual(resource);
    expect(tagRole[0].Condition).toEqual({
      "ForAllValues:StringEquals": { "aws:TagKeys": ["component", "namespace"] },
    });

    // The Lambda sends that same policy as PermissionsBoundary at runtime. If the
    // gating condition and the env value ever named different policies, every
    // CreateRole would be denied; pin them to the one Ref.
    const reloadFns = Object.values(
      template.findResources("AWS::Lambda::Function"),
    ).filter(
      (fn) =>
        (
          fn as {
            Properties: {
              Environment?: { Variables?: Record<string, unknown> };
            };
          }
        ).Properties.Environment?.Variables?.VKG_TASK_ROLE_BOUNDARY_ARN !==
        undefined,
    );
    expect(reloadFns).toHaveLength(1);
    const envValue = (
      reloadFns[0] as {
        Properties: { Environment: { Variables: Record<string, unknown> } };
      }
    ).Properties.Environment.Variables.VKG_TASK_ROLE_BOUNDARY_ARN;
    expect(envValue).toEqual(boundaryRef);
  });

  test("reload Lambda passes only the per-namespace task role prefix (not a shared role) to ECS tasks", () => {
    const passRole = reloadStatements(template).filter((st) =>
      JSON.stringify(st.Action).includes("iam:PassRole"),
    );
    expect(passRole).toHaveLength(1);
    const resource = JSON.stringify(passRole[0].Resource);
    expect(resource).toContain("-vkg-task-*");
    const cond = passRole[0].Condition as {
      StringEquals: Record<string, string>;
    };
    expect(cond.StringEquals["iam:PassedToService"]).toBe(
      "ecs-tasks.amazonaws.com",
    );
  });

  test("reload Lambda may attach the namespace-scoped inline policy only to those roles", () => {
    const putPolicy = reloadStatements(template).filter((st) =>
      JSON.stringify(st.Action).includes("iam:PutRolePolicy"),
    );
    expect(putPolicy).toHaveLength(1);
    expect(JSON.stringify(putPolicy[0].Resource)).toContain("-vkg-task-*");
  });

  test("creates a reload-failure alarm on the undimensioned ReloadFailed roll-up metric", () => {
    // The reload Lambda emits ReloadFailed both per-Namespace and as an
    // undimensioned cluster-wide roll-up. The alarm must evaluate the roll-up
    // (a plain Metric), NOT a SUM(SEARCH(...)) expression: CloudWatch metric
    // alarms reject SEARCH() at deploy time ("SEARCH is not supported on Metric
    // Alarms"). The undimensioned series receives data from every namespace, so
    // a single plain-metric alarm still fires on any namespace's reload failure.
    template.hasResourceProperties("AWS::CloudWatch::Alarm", {
      AlarmName: `${PREFIX}-vkg-reload-failed`,
      Namespace: "COA/VKG",
      MetricName: "ReloadFailed",
      Statistic: "Sum",
      Threshold: 1,
      ComparisonOperator: "GreaterThanOrEqualToThreshold",
    });
  });

  test("reload-failure alarm is NOT backed by a SEARCH/MathExpression (deploy-time invalid)", () => {
    const alarms = template.findResources("AWS::CloudWatch::Alarm");
    const reloadAlarm = Object.values(alarms).find(
      (r) => r.Properties?.AlarmName === `${PREFIX}-vkg-reload-failed`,
    );
    expect(reloadAlarm).toBeDefined();
    expect(reloadAlarm?.Properties?.Metrics).toBeUndefined();
    expect(JSON.stringify(reloadAlarm?.Properties)).not.toContain("SEARCH");
  });

  test("reload Lambda may publish only COA/VKG metrics", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: "cloudwatch:PutMetricData",
            Condition: {
              StringEquals: { "cloudwatch:namespace": "COA/VKG" },
            },
          }),
        ]),
      },
    });
  });

  test("publishes VKG container image URI to SSM for reload Lambda", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/vkg/container-image`,
    });
  });

  test("publishes VKG cluster ARN to SSM", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/vkg/cluster-arn`,
    });
  });

  test("publishes VKG endpoint pattern to SSM", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: `/${DEFAULT_RESOURCE_PREFIX}/vkg/endpoint`,
    });
  });

  test("exports VkgClusterArn output", () => {
    template.hasOutput("VkgClusterArn", {});
  });

  test("exports VkgEndpointPattern output", () => {
    template.hasOutput("VkgEndpointPattern", {});
  });

  test("does not create an ontology bucket", () => {
    const buckets = template.findResources("AWS::S3::Bucket");
    expect(Object.keys(buckets).length).toBe(0);
  });

  test("VkgReloadFn is deployed in VPC (security baseline)", () => {
    // Per .kiro/steering/cdk-infrastructure.md, all Lambda functions must be
    // deployed inside a VPC. VkgReloadFn manipulates ECS resources that are
    // themselves VPC-bound.
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: `${PREFIX}-vkg-reload`,
      VpcConfig: Match.objectLike({
        SubnetIds: Match.anyValue(),
        SecurityGroupIds: Match.anyValue(),
      }),
    });
  });

  test("VkgReloadFn reserves the default concurrency (5) when unset", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: `${PREFIX}-vkg-reload`,
      ReservedConcurrentExecutions: 5,
    });
  });

  test("VkgReloadFn honours a custom lambda_reserved_concurrency value", () => {
    const t = renderVkgWithContext({ lambda_reserved_concurrency: 3 });
    t.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: `${PREFIX}-vkg-reload`,
      ReservedConcurrentExecutions: 3,
    });
  });

  test("VkgReloadFn omits the reservation when lambda_reserved_concurrency=0", () => {
    // On reduced-quota accounts (Lambda concurrent-executions = 10) any
    // reservation is rejected; 0 must drop the property entirely, not set 0.
    const t = renderVkgWithContext({ lambda_reserved_concurrency: 0 });
    t.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: `${PREFIX}-vkg-reload`,
      ReservedConcurrentExecutions: Match.absent(),
    });
  });

  test("synth fails fast on an invalid lambda_reserved_concurrency", () => {
    expect(() => renderVkgWithContext({ lambda_reserved_concurrency: -1 })).toThrow(
      /lambda_reserved_concurrency must be a non-negative integer/,
    );
    expect(() =>
      renderVkgWithContext({ lambda_reserved_concurrency: "abc" }),
    ).toThrow(/lambda_reserved_concurrency must be a non-negative integer/);
  });

  test("emits facade cluster CPU/memory alarms and a vkg dashboard", () => {
    template.resourceCountIs("AWS::CloudWatch::Dashboard", 1);
    const alarms = template.findResources("AWS::CloudWatch::Alarm");
    expect(Object.keys(alarms).length).toBeGreaterThanOrEqual(2);
  });

  test("reload rule of a non-default prefix does not match the default deployment's source", () => {
    // `coa.ontology` is what a default-prefix deployment emits. Matching it in
    // another deployment provisions VKG services there for namespaces it does
    // not own, and its namespace teardown never deletes them.
    const app = new cdk.App({
      context: { ...TEST_CONTEXT, resource_prefix: "sclz" },
    });
    const network = new NetworkStack(app, "IsoNetwork");
    const isoBucketStack = new cdk.Stack(app, "IsoBucketStack");
    const isoBucket = new s3.Bucket(isoBucketStack, "OntologyBucket", {
      bucketName: "sclz-dev-ontology-artifacts",
    });
    const stack = new VkgStack(app, "IsoVkg", {
      network,
      serviceNamespace: network.serviceNamespace,
      ontologyBucket: isoBucket,
    });
    Template.fromStack(stack).hasResourceProperties("AWS::Events::Rule", {
      EventPattern: {
        source: ["sclz.ontology"],
        "detail-type": ["ontology.deployed", "ontology.published"],
      },
    });
  });

  test("schedules a weekly VKG reload sweep invoking the reload Lambda with {sweep:true}", () => {
    template.hasResourceProperties("AWS::Events::Rule", {
      Name: `${PREFIX}-vkg-reload-sweep`,
      ScheduleExpression: "rate(7 days)",
      Targets: Match.arrayWith([
        Match.objectLike({ Input: '{"sweep":true}' }),
      ]),
    });
  });

  test("reload Lambda may list services in the cluster (for the sweep)", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          // ecs:ListServices has no resource type — must be Resource:"*",
          // scoped to this cluster via the ecs:cluster condition key.
          Match.objectLike({
            Action: "ecs:ListServices",
            Effect: "Allow",
            Resource: "*",
            Condition: {
              ArnEquals: { "ecs:cluster": Match.anyValue() },
            },
          }),
        ]),
      },
    });
  });

  test("reload Lambda may invoke only itself (sweep fan-out)", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      Roles: [{ Ref: Match.stringLikeRegexp("VkgReloadFn") }],
      PolicyDocument: {
        Statement: Match.arrayWith([
          // The sweep invokes the function once per namespace. The ARN is built
          // from the function's literal name: its own GetAtt Arn in the policy
          // of the role it runs as would be a circular dependency.
          Match.objectLike({
            Action: "lambda:InvokeFunction",
            Effect: "Allow",
            Resource: {
              "Fn::Join": [
                "",
                Match.arrayWith([`:function:${PREFIX}-vkg-reload`]),
              ],
            },
          }),
        ]),
      },
    });
  });

  test("reload Lambda may list only the latest/ prefixes of the ontology bucket", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      Roles: [{ Ref: Match.stringLikeRegexp("VkgReloadFn") }],
      PolicyDocument: {
        Statement: Match.arrayWith([
          // The handler decides reload vs scale-to-zero from the files in
          // ontologies/{ns}/latest/ (ListObjectsV2 is authorized as s3:ListBucket).
          Match.objectLike({
            Action: "s3:ListBucket",
            Effect: "Allow",
            // The ontology bucket's own ARN (exported from its stack), not "*"
            // or an object ARN.
            Resource: {
              "Fn::ImportValue": Match.stringLikeRegexp(
                "OntologyBucket\\w*Arn",
              ),
            },
            Condition: {
              StringLike: { "s3:prefix": ["ontologies/*/latest/*"] },
            },
          }),
        ]),
      },
    });
  });

  test("reload rule fires on ontology.deployed and the legacy ontology.published", () => {
    renderVkgWithContext({}).hasResourceProperties("AWS::Events::Rule", {
      EventPattern: Match.objectLike({
        "detail-type": ["ontology.deployed", "ontology.published"],
      }),
    });
  });

  /** The single deploy-time rollout custom resource in a template. */
  function rolloutResource(t: Template): {
    id: string;
    res: { Properties: Record<string, unknown>; DependsOn?: string[] };
  } {
    const found = t.findResources("Custom::AWS");
    const entries = Object.entries(found).filter(([id]) =>
      id.startsWith("VkgImageRollout"),
    );
    expect(entries).toHaveLength(1);
    const [id, res] = entries[0];
    return {
      id,
      res: res as {
        Properties: Record<string, unknown>;
        DependsOn?: string[];
      },
    };
  }

  function logicalIdOf(t: Template, type: string, prefix: string): string {
    const ids = Object.keys(t.findResources(type)).filter((id) =>
      id.startsWith(prefix),
    );
    expect(ids).toHaveLength(1);
    return ids[0];
  }

  test("a deploy invokes the reload Lambda's sweep asynchronously", () => {
    const { res } = rolloutResource(template);
    const create = JSON.stringify(res.Properties.Create);
    const update = JSON.stringify(res.Properties.Update);
    expect(create).toEqual(update);
    expect(create).toContain('\\"service\\":\\"Lambda\\"');
    expect(create).toContain('\\"action\\":\\"invoke\\"');
    // Async: a slow or failing ECS rollout must never block or fail the deploy.
    expect(create).toContain('\\"InvocationType\\":\\"Event\\"');
    expect(create).toContain("sweep");
    expect(create).toContain("deploy");
    // No onDelete: tearing the stack down must not restart services.
    expect(res.Properties.Delete).toBeUndefined();
  });

  const ECR_CONTEXT = {
    ecr_repository_arn:
      "arn:aws:ecr:us-east-1:111111111111:repository/coa-images",
    ecr_repository_name: "coa-images",
  };

  const updateProps = (r: { res: { Properties: Record<string, unknown> } }) =>
    JSON.stringify(r.res.Properties.Update);

  test("an asset-built image rolls out only when its content-hash URI changes", () => {
    // The asset tag is the content hash: same build -> same URI -> identical
    // properties -> CloudFormation makes no call.
    const a1 = rolloutResource(renderVkgWithContext({}));
    const a2 = rolloutResource(renderVkgWithContext({}));
    expect(updateProps(a1)).toEqual(updateProps(a2));
    expect(updateProps(a1)).not.toContain("deployId");
  });

  test("the rollout payload carries a reconcile revision, so an upgrade re-runs the sweep once", () => {
    // Bumping it changes the custom resource's properties on the first deploy of
    // a version even when the image is unchanged. At 2 that sweep moves each
    // service still on the shared template role, which no longer reads the
    // ontology bucket, onto its own task role.
    expect(updateProps(rolloutResource(template))).toMatch(
      /reconcile\W+:2[,}]/,
    );
  });

  test("a CI image tag runs the rollout on every deploy, since the tag may be reused", () => {
    // `{repo}:{name}-latest` is pushed again for each build, so the URI does
    // not change when the image does. A per-synth deploy id changes the
    // properties every time; the handler's digest check keeps it cheap.
    const a1 = rolloutResource(
      renderVkgWithContext({
        ...ECR_CONTEXT,
        vkg_image_uri: "repo:vkg-latest",
      }),
    );
    const a2 = rolloutResource(
      renderVkgWithContext({
        ...ECR_CONTEXT,
        vkg_image_uri: "repo:vkg-latest",
      }),
    );
    expect(updateProps(a1)).toContain("vkg-latest");
    expect(updateProps(a1)).toContain("deployId");
    expect(updateProps(a1)).not.toEqual(updateProps(a2));
  });

  /** Every statement attached to the reload Lambda's role. */
  function reloadStatements(t: Template): Record<string, unknown>[] {
    const policies = Object.entries(t.findResources("AWS::IAM::Policy")).filter(
      ([id]) => id.startsWith("VkgReloadFnServiceRoleDefaultPolicy"),
    );
    expect(policies).toHaveLength(1);
    return (
      policies[0][1] as {
        Properties: {
          PolicyDocument: { Statement: Record<string, unknown>[] };
        };
      }
    ).Properties.PolicyDocument.Statement;
  }

  test("the reload Lambda may read image digests only from the VKG image repository", () => {
    const ctxTemplate = renderVkgWithContext({
      ...ECR_CONTEXT,
      vkg_image_uri: "repo:vkg-latest",
    });
    const ecrStatements = reloadStatements(ctxTemplate).filter((st) =>
      JSON.stringify(st.Action).includes("ecr:"),
    );
    expect(ecrStatements).toEqual([
      {
        Action: "ecr:DescribeImages",
        Effect: "Allow",
        Resource: ECR_CONTEXT.ecr_repository_arn,
      },
    ]);
  });

  test("an asset-built image scopes ecr:DescribeImages to the asset repository", () => {
    const ecrStatements = reloadStatements(template).filter((st) =>
      JSON.stringify(st.Action).includes("ecr:"),
    );
    expect(ecrStatements).toHaveLength(1);
    expect(ecrStatements[0].Action).toEqual("ecr:DescribeImages");
    const resource = JSON.stringify(ecrStatements[0].Resource);
    expect(resource).toContain("container-assets");
    expect(resource).not.toContain('"*"');
  });

  // ── Per-namespace auto-scaling ────────────────────────────────────

  test("the reload Lambda may create only the ECS auto-scaling service-linked role", () => {
    // Application Auto Scaling creates the role on the first RegisterScalableTarget
    // in an account, with the caller's permissions (fresh accounts failed without it).
    const slr = reloadStatements(template).filter((st) =>
      JSON.stringify(st.Action).includes("iam:CreateServiceLinkedRole"),
    );
    expect(slr).toEqual([
      {
        Action: "iam:CreateServiceLinkedRole",
        Effect: "Allow",
        Resource: {
          "Fn::Join": [
            "",
            [
              "arn:aws:iam::",
              { Ref: "AWS::AccountId" },
              ":role/aws-service-role/ecs.application-autoscaling.amazonaws.com/AWSServiceRoleForApplicationAutoScaling_ECSService",
            ],
          ],
        },
        Condition: {
          StringEquals: {
            "iam:AWSServiceName": "ecs.application-autoscaling.amazonaws.com",
          },
        },
      },
    ]);
  });

  test("the stack does not create the service-linked role itself (it may already exist)", () => {
    template.resourceCountIs("AWS::IAM::ServiceLinkedRole", 0);
  });

  test("the reload Lambda may manage only its services' target-tracking alarms", () => {
    const alarmStatements = reloadStatements(template).filter((st) =>
      JSON.stringify(st.Action).includes("Alarm"),
    );
    expect(alarmStatements).toEqual([
      {
        Action: [
          "cloudwatch:PutMetricAlarm",
          "cloudwatch:DescribeAlarms",
          "cloudwatch:DeleteAlarms",
        ],
        Effect: "Allow",
        Resource: {
          "Fn::Join": [
            "",
            [
              "arn:aws:cloudwatch:",
              { Ref: "AWS::Region" },
              ":",
              { Ref: "AWS::AccountId" },
              ":alarm:TargetTracking-service/",
              { Ref: logicalIdOf(template, "AWS::ECS::Cluster", "VkgCluster") },
              `/${PREFIX}-vkg-*`,
            ],
          ],
        },
      },
    ]);
  });

  test("the reload Lambda may look up existing scaling (no resource type, so *)", () => {
    const describe = reloadStatements(template).filter((st) =>
      JSON.stringify(st.Action).includes("application-autoscaling:Describe"),
    );
    expect(describe).toEqual([
      {
        Action: [
          "application-autoscaling:DescribeScalableTargets",
          "application-autoscaling:DescribeScalingPolicies",
        ],
        Effect: "Allow",
        Resource: "*",
      },
    ]);
  });

  test("alarms when a namespace's auto-scaling could not be configured", () => {
    template.hasResourceProperties("AWS::CloudWatch::Alarm", {
      AlarmName: `${PREFIX}-vkg-autoscaling-failed`,
      Namespace: "COA/VKG",
      MetricName: "AutoScalingFailed",
      Statistic: "Sum",
      Threshold: 1,
      ComparisonOperator: "GreaterThanOrEqualToThreshold",
      TreatMissingData: "notBreaching",
    });
  });

  test("the reload Lambda may list and describe tasks only in the VKG cluster", () => {
    const statements = reloadStatements(template);
    const list = statements.find((st) => st.Action === "ecs:ListTasks");
    expect(list).toBeDefined();
    expect(list!.Resource).toEqual("*");
    expect(JSON.stringify(list!.Condition)).toContain("ecs:cluster");
    const describe = statements.find((st) => st.Action === "ecs:DescribeTasks");
    expect(describe).toBeDefined();
    expect(JSON.stringify(describe!.Resource)).toContain(":task/");
  });

  test("the reload Lambda may deregister the task-definition revisions it replaced", () => {
    const statement = reloadStatements(template).find((st) =>
      JSON.stringify(st.Action).includes("ecs:RegisterTaskDefinition"),
    );
    expect(statement?.Action).toEqual(
      expect.arrayContaining([
        "ecs:ListTaskDefinitions",
        "ecs:DeregisterTaskDefinition",
      ]),
    );
  });

  test("the reload and execution roles may touch only the per-namespace VKG log groups, on this deployment's prefix", () => {
    const groups = (name: string) => [
      `arn:aws:logs:\${AWS::Region}:\${AWS::AccountId}:log-group:${name}`,
      `arn:aws:logs:\${AWS::Region}:\${AWS::AccountId}:log-group:${name}:*`,
    ];
    const writeLogs = [
      "logs:CreateLogGroup",
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ];
    // The execution role's grant on the static task definition's own log group
    // is not a per-namespace one.
    const grants = logsGrants(template).filter(
      (g) =>
        /^(VkgReloadFnServiceRole|VkgTaskDefExecutionRole)/.test(g.role) &&
        !(
          g.resources.length === 1 &&
          g.resources[0].includes("VkgTaskDefOntopContainerLogGroup")
        ),
    );
    expect(grants).toEqual(
      expect.arrayContaining([
        {
          role: expect.stringMatching(/^VkgReloadFnServiceRole/),
          actions: ["logs:CreateLogGroup", "logs:PutRetentionPolicy"],
          resources: groups(`/ecs/${PREFIX}-vkg-*`),
        },
        {
          role: expect.stringMatching(/ExecutionRole/),
          actions: writeLogs,
          resources: groups(`/ecs/${PREFIX}-vkg-*`),
        },
        {
          role: expect.stringMatching(/ExecutionRole/),
          actions: writeLogs,
          resources: groups("/ecs/vkg-*"),
        },
        {
          role: expect.stringMatching(/^VkgReloadFnServiceRole/),
          actions: ["logs:PutRetentionPolicy"],
          resources: [groups("/ecs/vkg-*")[0]],
        },
      ]),
    );
    expect(grants).toHaveLength(4);
  });

  test("the rollout runs after the execution role can write the logs of the revisions it registers", () => {
    const { res } = rolloutResource(template);
    const execPolicies = Object.keys(
      template.findResources("AWS::IAM::Policy"),
    ).filter((id) => id.includes("ExecutionRoleDefaultPolicy"));
    expect(execPolicies).toHaveLength(1);
    expect(res.DependsOn).toEqual(expect.arrayContaining(execPolicies));
  });

  test("the rollout runs after the SSM image parameter and the reload Lambda exist", () => {
    const { res } = rolloutResource(template);
    const ssmId = logicalIdOf(
      template,
      "AWS::SSM::Parameter",
      "SsmVkgContainerImage",
    );
    const fnId = logicalIdOf(template, "AWS::Lambda::Function", "VkgReloadFn");
    expect(res.DependsOn).toEqual(expect.arrayContaining([ssmId, fnId]));
  });

  test("the rollout may only invoke the reload Lambda", () => {
    const fnId = logicalIdOf(template, "AWS::Lambda::Function", "VkgReloadFn");
    const policies = template.findResources("AWS::IAM::Policy");
    const rolloutPolicies = Object.entries(policies).filter(([id]) =>
      id.startsWith("VkgImageRolloutCustomResourcePolicy"),
    );
    expect(rolloutPolicies).toHaveLength(1);
    const doc = (
      rolloutPolicies[0][1] as {
        Properties: { PolicyDocument: { Statement: unknown[] } };
      }
    ).Properties.PolicyDocument;
    expect(doc.Statement).toEqual([
      {
        Action: "lambda:InvokeFunction",
        Effect: "Allow",
        Resource: { "Fn::GetAtt": [fnId, "Arn"] },
      },
    ]);
  });

  test("the rollout handler function is named with the deployment prefix", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: `${PREFIX}-vkg-image-rollout`,
    });
  });
});
