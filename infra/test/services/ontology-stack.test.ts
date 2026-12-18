// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as fs from "fs";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import { Template, Match } from "aws-cdk-lib/assertions";
import { expectIdempotencyWiring } from "../utils/idempotency-assertions";
import { OntologyStack } from "../../lib/stacks/services/ontology-stack";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import {
  DEFAULT_RESOURCE_PREFIX,
  DEFAULT_ENV,
  DEFAULT_BEDROCK_RULE_MODEL_ID,
} from "../../lib/constants";
import { effectiveRuleModelId } from "../../lib/utils/model-region";
import {
  LONG_PREFIX_CONTEXT,
  expectValidAossNames,
} from "../utils/aoss-name-assertions";
import { expectAossGrantsCoveredByDataPolicies } from "../utils/aoss-access-assertions";
import { matchesEventPattern } from "../utils/event-pattern";
import { expectEveryTaskCanPullGuardDutyAgent } from "../utils/guardduty-agent-assertions";
import { expectNoVendoredPipSbom } from "../utils/pip-sbom-assertions";

const TEST_CONTEXT = {
  resource_prefix: DEFAULT_RESOURCE_PREFIX,
  env: DEFAULT_ENV,
  ecr_repository_arn: "arn:aws:ecr:us-east-1:123456789012:repository/coa-test",
  ecr_repository_name: "coa-test",
  ontology_engine_image_uri:
    "123456789012.dkr.ecr.us-east-1.amazonaws.com/coa-test:ontology-engine-test",
  "aws:cdk:bundling-stacks": [],
};

const PREFIX = `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}`;

/** Render an OntologyStack with the given model-ID props. */
function renderOntology(
  props: {
    bedrockEmbedModelId?: string;
    bedrockEmbedDimensions?: number;
    bedrockInductionLlmModelId?: string;
    bedrockChatModelId?: string;
    bedrockGroundingLlmModelId?: string;
    bedrockRuleModelId?: string;
  },
  id: string,
  extraContext: Record<string, unknown> = {},
): Template {
  const app = new cdk.App({ context: { ...TEST_CONTEXT, ...extraContext } });
  const network = new NetworkStack(app, `${id}Network`);
  return Template.fromStack(
    new OntologyStack(app, id, {
      network,
      serviceNamespace: network.serviceNamespace,
      neptuneClusterArn:
        "arn:aws:neptune-db:us-east-1:123456789012:cluster-abc123/*",
      neptuneClusterEndpoint:
        "test-neptune.cluster-abc.us-east-1.neptune.amazonaws.com",
      ontologyArtifactsBucket: cdk.aws_s3.Bucket.fromBucketName(
        network,
        `${id}ArtifactsBucket`,
        "coa-dev-ontology-artifacts-123456789012",
      ),
      smusDomainId: "dzd-test123",
      allowedOrigin: "https://test.example.com",
      resourceRoleMappingsTable: cdk.aws_dynamodb.Table.fromTableName(
        network,
        `${id}Rrm`,
        "coa-dev-resource-role-mappings",
      ),
      ...props,
    }),
  );
}

/** Environment array of the ontology-engine container in a rendered template. */
function containerEnv(t: Template): Array<{ Name: string; Value: unknown }> {
  const taskDefs = t.findResources("AWS::ECS::TaskDefinition");
  const def = Object.values(taskDefs).find((d) =>
    d.Properties?.ContainerDefinitions?.some(
      (c: { Environment?: unknown }) => c.Environment,
    ),
  );
  const container = def!.Properties.ContainerDefinitions.find(
    (c: { Environment?: unknown }) => c.Environment,
  );
  return container.Environment;
}

function envValue(t: Template, name: string): unknown {
  return containerEnv(t).find((e) => e.Name === name)?.Value;
}

/**
 * USD that the induction dashboard's "Est. cost (USD)" MathExpression reports
 * for the given token count per series id (si/so, hi/ho, gi/go, ei). A series
 * left out counts as 0 tokens. Evaluating the expression keeps the assertions
 * about prices instead of about how the expression is spelled.
 */
function estimatedRunCost(t: Template, tokens: Record<string, number>): number {
  const dashboard = Object.values(
    t.findResources("AWS::CloudWatch::Dashboard"),
  ).find((d) =>
    JSON.stringify(d.Properties.DashboardName).includes("ontology-induction"),
  );
  const raw = dashboard!.Properties.DashboardBody;
  // DashboardBody is a string or an Fn::Join over string fragments and tokens;
  // the tokens only appear inside JSON string values, so a placeholder keeps
  // the joined text parseable.
  const text =
    typeof raw === "string"
      ? raw
      : (raw["Fn::Join"][1] as unknown[])
          .map((f) => (typeof f === "string" ? f : "TOKEN"))
          .join("");
  const found: string[] = [];
  const walk = (node: unknown): void => {
    if (Array.isArray(node)) node.forEach(walk);
    else if (node && typeof node === "object") {
      const o = node as Record<string, unknown>;
      if (o.label === "Est. cost (USD)" && typeof o.expression === "string") {
        found.push(o.expression);
      }
      Object.values(o).forEach(walk);
    }
  };
  walk(JSON.parse(text));
  expect(found).toHaveLength(1);
  return found[0].split("+").reduce((sum, rawTerm) => {
    const term = rawTerm.trim();
    const m = term.match(/^(\w+)\*([0-9.]+)\/([0-9]+)$/);
    if (!m) throw new Error(`unexpected cost term: ${term}`);
    return sum + ((tokens[m[1]] ?? 0) * Number(m[2])) / Number(m[3]);
  }, 0);
}

describe("OntologyStack model IDs from deploy config", () => {
  test("configured model IDs reach the container environment", () => {
    const t = renderOntology(
      {
        bedrockEmbedModelId: "cohere.embed-v4:0",
        bedrockEmbedDimensions: 512,
        bedrockInductionLlmModelId: "jp.anthropic.claude-sonnet-4-6",
        bedrockChatModelId: "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
        bedrockGroundingLlmModelId:
          "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
      },
      "CfgOntology",
    );
    expect(envValue(t, "BEDROCK_EMBED_MODEL_ID")).toBe("cohere.embed-v4:0");
    expect(envValue(t, "BEDROCK_EMBED_DIMENSIONS")).toBe("512");
    // Dimension is also the OpenSearch index dimension — both must follow config.
    expect(envValue(t, "OSS_DIMENSIONS")).toBe("512");
    expect(envValue(t, "LLM_MODEL_ID")).toBe("jp.anthropic.claude-sonnet-4-6");
    // Description generation has its own variable; it must not stay on a us. profile.
    expect(envValue(t, "DESCRIPTION_LLM_MODEL_ID")).toBe(
      "jp.anthropic.claude-sonnet-4-6",
    );
    expect(envValue(t, "BEDROCK_CHAT_MODEL_ID")).toBe(
      "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
    );
    // Grounding reranker override reaches the container.
    expect(envValue(t, "GROUNDING_LLM_MODEL_ID")).toBe(
      "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
    );
  });

  test("omitting config keeps the previous defaults (backward compatibility)", () => {
    const t = renderOntology({}, "DefaultOntology");
    expect(envValue(t, "BEDROCK_EMBED_MODEL_ID")).toBe("us.cohere.embed-v4:0");
    expect(envValue(t, "BEDROCK_EMBED_DIMENSIONS")).toBe("1024");
    expect(envValue(t, "OSS_DIMENSIONS")).toBe("1024");
    expect(envValue(t, "LLM_MODEL_ID")).toBe("us.anthropic.claude-sonnet-5");
  });

  test("NL->rule model: Opus 5.5 by default, independently overridable", () => {
    // Default: BEDROCK_RULE_MODEL_ID is Opus 5.5 and is DISTINCT from the chat
    // model (the NL->rule path must not silently fall back to Haiku-class chat).
    const def = renderOntology({}, "RuleDefaultOntology");
    expect(envValue(def, "BEDROCK_RULE_MODEL_ID")).toBe(
      "us.anthropic.claude-opus-5-5",
    );
    expect(envValue(def, "BEDROCK_RULE_MODEL_ID")).not.toBe(
      envValue(def, "BEDROCK_CHAT_MODEL_ID"),
    );

    // Override reaches the container (non-US deploys need an in-region profile
    // because the default `us.` Opus profile is US-only).
    const ovr = renderOntology(
      { bedrockRuleModelId: "eu.anthropic.claude-opus-5-5" },
      "RuleOverrideOntology",
    );
    expect(envValue(ovr, "BEDROCK_RULE_MODEL_ID")).toBe(
      "eu.anthropic.claude-opus-5-5",
    );
  });

  test("NL->rule model: the value app.ts computes reaches the container", () => {
    // app.ts passes effectiveRuleModelId(config, deployRegion) to the stack.
    const chat = "jp.anthropic.claude-haiku-4-5-20251001-v1:0";
    const jp = renderOntology(
      {
        bedrockChatModelId: chat,
        bedrockRuleModelId: effectiveRuleModelId(
          { bedrockChatModelId: chat },
          "ap-northeast-1",
        ),
      },
      "RuleJpOntology",
    );
    expect(envValue(jp, "BEDROCK_RULE_MODEL_ID")).toBe(chat);

    // Chat unset too: the rule model is the chat default the stack deploys.
    const jpDefault = renderOntology(
      { bedrockRuleModelId: effectiveRuleModelId({}, "ap-northeast-1") },
      "RuleJpDefaultOntology",
    );
    expect(envValue(jpDefault, "BEDROCK_RULE_MODEL_ID")).toBe(
      envValue(jpDefault, "BEDROCK_CHAT_MODEL_ID"),
    );

    const us = renderOntology(
      {
        bedrockChatModelId: chat,
        bedrockRuleModelId: effectiveRuleModelId(
          { bedrockChatModelId: chat },
          "us-east-1",
        ),
      },
      "RuleUsOntology",
    );
    expect(envValue(us, "BEDROCK_RULE_MODEL_ID")).toBe(
      DEFAULT_BEDROCK_RULE_MODEL_ID,
    );
  });

  test("grounding model defaults to the chat model, independently overridable (GH #236)", () => {
    // Unset: grounding follows the chat (Haiku) model, not the induction model.
    const def = renderOntology({}, "GroundDefaultOntology");
    expect(envValue(def, "GROUNDING_LLM_MODEL_ID")).toBe(
      "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    );
    expect(envValue(def, "GROUNDING_LLM_MODEL_ID")).toBe(
      envValue(def, "BEDROCK_CHAT_MODEL_ID"),
    );

    // A grounding override wins over the chat model and does not disturb it.
    const ovr = renderOntology(
      {
        bedrockChatModelId: "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        bedrockGroundingLlmModelId:
          "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
      },
      "GroundOverrideOntology",
    );
    expect(envValue(ovr, "GROUNDING_LLM_MODEL_ID")).toBe(
      "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
    );
    expect(envValue(ovr, "BEDROCK_CHAT_MODEL_ID")).toBe(
      "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    );
  });

  test("dashboard ModelId dimensions follow the configured models", () => {
    // The dashboard ModelId dimensions must come from the configured models.
    const t = renderOntology(
      {
        bedrockEmbedModelId: "cohere.embed-v4:0",
        bedrockInductionLlmModelId: "jp.anthropic.claude-sonnet-4-6",
        bedrockChatModelId: "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
        // Grounding distinct from chat → it gets its own dimension.
        bedrockGroundingLlmModelId:
          "global.anthropic.claude-haiku-4-5-20251001-v1:0",
      },
      "DashOntology",
    );
    const dashboards = t.findResources("AWS::CloudWatch::Dashboard");
    const body = JSON.stringify(Object.values(dashboards));
    // Induction (Sonnet), chat (Haiku), grounding (distinct), and embed all appear.
    expect(body).toContain("jp.anthropic.claude-sonnet-4-6");
    expect(body).toContain("jp.anthropic.claude-haiku-4-5-20251001-v1:0");
    expect(body).toContain("global.anthropic.claude-haiku-4-5-20251001-v1:0");
    expect(body).toContain("cohere.embed-v4:0");
    // No stale us. literals left behind in the widgets.
    expect(body).not.toContain("us.cohere.embed-v4:0");
  });

  test("cost estimate never prices one ModelId as two terms", () => {
    // Default deploy: grounding == chat, so the cost MathExpression must NOT carry a
    // grounding (gi/go) term, or the chat tokens would be counted twice.
    const M = 1_000_000;
    const def = renderOntology({}, "CostDefaultOntology");
    // si/so (induction, Sonnet) and hi/ho (chat, Haiku) priced; no gi/go by default.
    expect(estimatedRunCost(def, { si: M })).toBeGreaterThan(0);
    expect(estimatedRunCost(def, { hi: M })).toBeGreaterThan(0);
    expect(estimatedRunCost(def, { gi: M, go: M })).toBe(0);

    // Grounding distinct from chat: a separate Haiku-priced gi/go term appears,
    // so grounding tokens are priced once at Haiku rates (not folded into si/so
    // at Sonnet rates, and not double-counted with hi/ho).
    const ovr = renderOntology(
      {
        bedrockChatModelId: "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        bedrockGroundingLlmModelId:
          "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
      },
      "CostGroundingOntology",
    );
    // Claude Haiku 4.5, Standard: $1.10 in + $5.50 out per 1M tokens.
    expect(estimatedRunCost(ovr, { gi: M, go: M })).toBeCloseTo(6.6, 6);
  });
});

// Expected USD per 1M tokens, read from the AWS Price List API (service
// AmazonBedrockFoundationModels, on-demand) on 2026-11-05: Claude rates are
// effective 2026-09-01, Cohere Embed v4 2026-07-01, and each is the same in
// us-east-1, us-west-2, ap-northeast-1 and eu-west-1. Geographic inference
// profiles (us./jp./...) bill at the "Standard" usage type and global.
// profiles at "Standard, Global".
describe("OntologyStack estimated run cost uses AWS Price List rates (#1506)", () => {
  const M = 1_000_000;

  test("default us. profiles are priced at the Standard usage type", () => {
    const t = renderOntology({}, "PriceDefaultOntology");
    // Claude Sonnet 5, Standard: $2.20 in / $11.00 out.
    expect(estimatedRunCost(t, { si: M })).toBeCloseTo(2.2, 6);
    expect(estimatedRunCost(t, { so: M })).toBeCloseTo(11.0, 6);
    // Claude Haiku 4.5, Standard: $1.10 in / $5.50 out.
    expect(estimatedRunCost(t, { hi: M })).toBeCloseTo(1.1, 6);
    expect(estimatedRunCost(t, { ho: M })).toBeCloseTo(5.5, 6);
    // Cohere Embed v4: $0.12 in.
    expect(estimatedRunCost(t, { ei: M })).toBeCloseTo(0.12, 6);
  });

  test("global. profiles are priced at the Standard, Global usage type", () => {
    const t = renderOntology(
      {
        bedrockInductionLlmModelId: "global.anthropic.claude-sonnet-5",
        bedrockChatModelId: "global.anthropic.claude-haiku-4-5-20251001-v1:0",
      },
      "PriceGlobalOntology",
    );
    expect(estimatedRunCost(t, { si: M })).toBeCloseTo(2.0, 6);
    expect(estimatedRunCost(t, { so: M })).toBeCloseTo(10.0, 6);
    expect(estimatedRunCost(t, { hi: M })).toBeCloseTo(1.0, 6);
    expect(estimatedRunCost(t, { ho: M })).toBeCloseTo(5.0, 6);
  });

  test("jp. profiles are priced at the Standard usage type", () => {
    const t = renderOntology(
      {
        bedrockInductionLlmModelId: "jp.anthropic.claude-sonnet-5",
        bedrockChatModelId: "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
      },
      "PriceJpOntology",
    );
    expect(estimatedRunCost(t, { si: M, so: M })).toBeCloseTo(13.2, 6);
    expect(estimatedRunCost(t, { hi: M, ho: M })).toBeCloseTo(6.6, 6);
  });

  test("a distinct grounding model is priced by its own profile", () => {
    const t = renderOntology(
      {
        bedrockChatModelId: "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        bedrockGroundingLlmModelId:
          "global.anthropic.claude-haiku-4-5-20251001-v1:0",
      },
      "PriceGroundingOntology",
    );
    expect(estimatedRunCost(t, { hi: M, ho: M })).toBeCloseTo(6.6, 6);
    expect(estimatedRunCost(t, { gi: M, go: M })).toBeCloseTo(6.0, 6);
  });
});

describe("OntologyStack OoPS! endpoint is opt-in", () => {
  test("oops_endpoint context reaches the container as OOPS_ENDPOINT", () => {
    const t = renderOntology({}, "OopsOn", {
      oops_endpoint: "https://oops.example.test/rest",
    });
    expect(envValue(t, "OOPS_ENDPOINT")).toBe("https://oops.example.test/rest");
  });

  test("a non-https oops_endpoint fails synth", () => {
    expect(() =>
      renderOntology({}, "OopsHttp", {
        oops_endpoint: "http://oops.example.test/rest",
      }),
    ).toThrow(/https:\/\//);
  });

  test("the https scheme check is case-insensitive", () => {
    const t = renderOntology({}, "OopsUpper", {
      oops_endpoint: "HTTPS://oops.example.test/rest",
    });
    expect(envValue(t, "OOPS_ENDPOINT")).toBe("HTTPS://oops.example.test/rest");
  });

  test.each([
    ["object", { url: "https://oops.example.test/rest" }],
    ["boolean", true],
    ["number", 443],
  ])("a non-string (%s) oops_endpoint fails synth", (_label, value) => {
    expect(() =>
      renderOntology({}, `OopsBad${_label}`, { oops_endpoint: value }),
    ).toThrow(/https:\/\//);
  });

  test.each([
    ["absent", {}],
    ["empty", { oops_endpoint: "" }],
    ["whitespace", { oops_endpoint: "  " }],
  ])("%s oops_endpoint leaves OOPS_ENDPOINT unset", (_label, ctx) => {
    const t = renderOntology({}, `OopsOff${_label}`, ctx);
    expect(containerEnv(t).some((e) => e.Name === "OOPS_ENDPOINT")).toBe(false);
  });
});

describe("OntologyStack", () => {
  let template: Template;

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const network = new NetworkStack(app, "TestNetwork");

    template = Template.fromStack(
      new OntologyStack(app, "TestOntology", {
        network,
        serviceNamespace: network.serviceNamespace,
        neptuneClusterArn:
          "arn:aws:neptune-db:us-east-1:123456789012:cluster-abc123/*",
        neptuneClusterEndpoint:
          "test-neptune.cluster-abc.us-east-1.neptune.amazonaws.com",
        ontologyArtifactsBucket: cdk.aws_s3.Bucket.fromBucketName(
          network,
          "TestArtifactsBucket",
          "coa-dev-ontology-artifacts-123456789012",
        ),
        smusDomainId: "dzd-test123",
        allowedOrigin: "https://test.example.com",
        resourceRoleMappingsTable: cdk.aws_dynamodb.Table.fromTableName(
          network,
          "TestRrm",
          "coa-dev-resource-role-mappings",
        ),
      }),
    );
  });

  test("lets the task execution role pull the GuardDuty Fargate agent", () => {
    expectEveryTaskCanPullGuardDutyAgent(template, 1, "${AWS::Region}");
  });

  test("names every aoss:APIAccessAll role in an AOSS data-access policy", () => {
    expectAossGrantsCoveredByDataPolicies(template);
  });

  it("wires only the create-operation Lambda(s) to the idempotency table", () => {
    expectIdempotencyWiring(template, ["-ontology-api-proxy"]);
  });

  test("creates DynamoDB table with PK/SK", () => {
    template.hasResourceProperties("AWS::DynamoDB::Table", {
      TableName: `${PREFIX}-ontology-engine`,
      KeySchema: [
        { AttributeName: "PK", KeyType: "HASH" },
        { AttributeName: "SK", KeyType: "RANGE" },
      ],
      BillingMode: "PAY_PER_REQUEST",
      PointInTimeRecoverySpecification: { PointInTimeRecoveryEnabled: true },
    });
  });

  test("creates ECS cluster", () => {
    template.hasResourceProperties("AWS::ECS::Cluster", {
      ClusterName: `${PREFIX}-ontology-cluster`,
    });
  });

  test("creates Fargate task definition with correct sizing", () => {
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      Family: `${PREFIX}-ontology-engine`,
      Cpu: "8192",
      Memory: "32768",
      RequiresCompatibilities: ["FARGATE"],
      NetworkMode: "awsvpc",
    });
  });

  test("container has environment variables configured", () => {
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({
          Name: `${PREFIX}-ontology-engine`,
          Environment: Match.arrayWith([
            Match.objectLike({
              Name: "WORKBENCH_BACKEND",
              Value: "opensearch_neptune",
            }),
            Match.objectLike({ Name: "CATALOG_SOURCE", Value: "smus" }),
            Match.objectLike({ Name: "SMUS_DOMAIN_ID", Value: "dzd-test123" }),
            // NAMESPACES_TABLE / DATASOURCES_TABLE / SOURCES_TABLE are now resolved at
            // deploy time via SSM CfnDynamicReference. DATASOURCES_TABLE aliases
            // SOURCES_TABLE (unified sources table) for backwards compatibility with
            // ontology-engine code. Just assert the keys exist.
            Match.objectLike({ Name: "NAMESPACES_TABLE" }),
            Match.objectLike({ Name: "DATASOURCES_TABLE" }),
            Match.objectLike({ Name: "SOURCES_TABLE" }),
          ]),
        }),
      ]),
    });
  });

  test("container has port mapping on 8001", () => {
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({
          PortMappings: Match.arrayWith([
            Match.objectLike({
              ContainerPort: 8001,
            }),
          ]),
        }),
      ]),
    });
  });

  test("container has health check", () => {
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

  test("creates Fargate service with Cloud Map service discovery", () => {
    template.hasResourceProperties("AWS::ECS::Service", {
      ServiceName: `${PREFIX}-ontology-engine`,
      LaunchType: "FARGATE",
      ServiceRegistries: Match.anyValue(),
    });
    template.hasResourceProperties("AWS::ServiceDiscovery::Service", {
      Name: "ontology-engine",
      DnsConfig: Match.objectLike({
        DnsRecords: Match.arrayWith([Match.objectLike({ Type: "A", TTL: 10 })]),
      }),
    });
  });

  test("task role has Neptune access with least privilege", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: Match.arrayWith(["neptune-db:ReadDataViaQuery"]),
            Effect: "Allow",
          }),
        ]),
      }),
    });
  });

  test("task role cannot write or delete over openCypher, only read", () => {
    const statements = Object.values(
      template.findResources("AWS::IAM::Policy"),
    ).flatMap((p) => p.Properties.PolicyDocument.Statement);
    const deny = statements.filter((s) => s.Sid === "NoOpenCypherWrites");
    expect(deny).toHaveLength(1);
    expect(deny[0].Effect).toBe("Deny");
    expect(deny[0].Action).toEqual([
      "neptune-db:WriteDataViaQuery",
      "neptune-db:DeleteDataViaQuery",
    ]);
    expect(deny[0].Condition).toEqual({
      StringEquals: { "neptune-db:QueryLanguage": "OpenCypher" },
    });
  });

  test("api proxy DescribeTable is scoped to the sources table, not *", () => {
    const statements = Object.values(
      template.findResources("AWS::IAM::Policy"),
    ).flatMap((p) => p.Properties.PolicyDocument.Statement);
    const describe = statements.filter(
      (s) => s.Action === "dynamodb:DescribeTable",
    );
    expect(describe).toHaveLength(1);
    expect(describe[0].Sid).toBe("HealthCheckDescribeSourcesTable");
    expect(describe[0].Resource).not.toBe("*");
    expect(JSON.stringify(describe[0].Resource)).toContain(":table/");
  });

  test("task role has Bedrock access", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: Match.arrayWith(["bedrock:InvokeModel"]),
            Effect: "Allow",
          }),
        ]),
      }),
    });
  });

  test("task role reads only the guardrail id at runtime", () => {
    // The retrieval guardrail's id and version reach the container at deploy
    // time (no-bedrock-guardrails.test.ts), so the role reads neither.
    const statements = Object.values(
      template.findResources("AWS::IAM::Policy"),
    ).flatMap((p) => p.Properties.PolicyDocument.Statement);
    const reads = statements.filter((s) =>
      [s.Action].flat().some((a: string) => a.startsWith("ssm:")),
    );
    expect(reads).toHaveLength(1);
    expect(reads[0].Action).toBe("ssm:GetParameter");
    expect(JSON.stringify(reads[0].Resource)).toMatch(
      /parameter\/[^/"]+\/bedrock\/guardrail-id"/,
    );
  });

  test("task role has DataZone access", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: Match.arrayWith(["datazone:GetAsset"]),
            Effect: "Allow",
          }),
        ]),
      }),
    });
  });

  test("task role has AWS Marketplace permissions for Bedrock model subscription", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: [
              "aws-marketplace:ViewSubscriptions",
              "aws-marketplace:Subscribe",
            ],
            Effect: "Allow",
            Resource: "*",
          }),
        ]),
      }),
    });
  });

  test("task role can publish CloudWatch metrics scoped to COA namespaces", () => {
    // COA/Guardrails is here too because the SHACL-shape NL generator runs in this
    // Fargate task and emits guardrail decisions. Leaving it out silently drops those
    // metrics: PutMetricData denials are async.
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: "cloudwatch:PutMetricData",
            Effect: "Allow",
            Resource: "*",
            Condition: {
              StringEquals: {
                "cloudwatch:namespace": ["COA/Ontology", "COA/Guardrails"],
              },
            },
          }),
        ]),
      }),
    });
  });

  test("creates AOSS data access policy", () => {
    template.hasResourceProperties("AWS::OpenSearchServerless::AccessPolicy", {
      Name: `${PREFIX}-ontology-oss`,
      Type: "data",
    });
  });

  test("emits facade fargate + table alarms and an ontology dashboard", () => {
    template.resourceCountIs("AWS::CloudWatch::Dashboard", 2);
    const alarms = template.findResources("AWS::CloudWatch::Alarm");
    expect(Object.keys(alarms).length).toBeGreaterThanOrEqual(2);
  });

  test("creates the single consolidated induction dashboard", () => {
    // The InductionDashboard remains (custom COA/Ontology metrics) alongside
    // the facade dashboard (ECS service + DynamoDB table metrics).
    template.hasResourceProperties("AWS::CloudWatch::Dashboard", {
      DashboardName: `${PREFIX}-ontology-induction`,
    });
  });

  test("dashboard body references the COA/Ontology metric contract", () => {
    const dashboards = template.findResources("AWS::CloudWatch::Dashboard");
    // Find the InductionDashboard (not the facade dashboard)
    const inductionDashboard = Object.values(dashboards).find(
      (dashboard) =>
        dashboard.Properties.DashboardName &&
        JSON.stringify(dashboard.Properties.DashboardName).includes(
          "ontology-induction",
        ),
    );
    expect(inductionDashboard).toBeDefined();
    const body = inductionDashboard!.Properties.DashboardBody;
    // DashboardBody is a CloudFormation Fn::Join over string fragments +
    // tokens; stringify the whole structure and assert the literal fragments.
    const serialized = JSON.stringify(body);
    expect(serialized).toContain("COA/Ontology");
    expect(serialized).toContain("InductionJobDurationMs");
    expect(serialized).toContain("FetchMetadataDurationMs");
    expect(serialized).toContain("InduceDurationMs");
    expect(serialized).toContain("StoreDurationMs");
    expect(serialized).toContain("TablesProcessed");
    expect(serialized).toContain("NovelClassesCreated");
    expect(serialized).toContain("RerankInvocations");
    expect(serialized).toContain("RerankLatencyMs");
    expect(serialized).toContain("InductionJobCostUsd");
    expect(serialized).toContain("BedrockInputTokens");
    expect(serialized).toContain("BedrockOutputTokens");
    expect(serialized).toContain("p50");
    expect(serialized).toContain("p90");
  });

  test("alarms on ECS MemoryUtilization at 85% (Maximum, 1 period)", () => {
    // 85% < the facade's 90% memory alarm that missed the 81% pre-OOM sample;
    // Maximum (not Average) catches the between-sample ramp to >100%.
    template.hasResourceProperties("AWS::CloudWatch::Alarm", {
      MetricName: "MemoryUtilization",
      Namespace: "AWS/ECS",
      Threshold: 85,
      Statistic: "Maximum",
      EvaluationPeriods: 1,
      ComparisonOperator: "GreaterThanOrEqualToThreshold",
      TreatMissingData: "notBreaching",
    });
  });

  describe("EventBridge OOM rule against ECS Task State Change events", () => {
    // ECS stops a task it is replacing with SIGTERM and, after the stop
    // timeout, SIGKILL: exit 137 with no OOM involved. Only an OutOfMemory
    // reason, or an essential container that died on its own, is an OOM.
    const matchesOomRule = (detail: Record<string, unknown>): boolean => {
      const [rule] = Object.values(
        template.findResources("AWS::Events::Rule", {
          Properties: { Name: `${PREFIX}-ontology-oom` },
        }),
      );
      const pattern = rule.Properties.EventPattern;
      return matchesEventPattern(pattern, {
        source: "aws.ecs",
        "detail-type": "ECS Task State Change",
        detail: {
          clusterArn: pattern.detail.clusterArn[0],
          lastStatus: "STOPPED",
          ...detail,
        },
      });
    };

    test.each([
      [
        "a deploy SIGKILLing a task past its stop timeout",
        {
          stopCode: "ServiceSchedulerInitiated",
          stoppedReason:
            "Scaling activity initiated by (deployment ecs-svc/1234567890123456789)",
          containers: [{ name: "ontology-engine", exitCode: 137 }],
        },
      ],
      [
        "a StopTask call SIGKILLing a task past its stop timeout",
        {
          stopCode: "UserInitiated",
          stoppedReason: "Task stopped by user",
          containers: [{ name: "ontology-engine", exitCode: 137 }],
        },
      ],
      [
        "a task that exited cleanly",
        {
          stopCode: "EssentialContainerExited",
          stoppedReason: "Essential container in task exited",
          containers: [{ name: "ontology-engine", exitCode: 0 }],
        },
      ],
    ])("does not match %s", (_case, detail) => {
      expect(matchesOomRule(detail)).toBe(false);
    });

    test.each([
      [
        "a container OOM-killed by the kernel",
        {
          stopCode: "EssentialContainerExited",
          stoppedReason: "Essential container in task exited",
          containers: [
            {
              name: "ontology-engine",
              exitCode: 137,
              reason: "OutOfMemoryError: Container killed due to memory usage",
            },
          ],
        },
      ],
      [
        "an OOM while a deploy is stopping the task",
        {
          stopCode: "ServiceSchedulerInitiated",
          stoppedReason:
            "Scaling activity initiated by (deployment ecs-svc/1234567890123456789)",
          containers: [
            {
              name: "ontology-engine",
              exitCode: 137,
              reason: "OutOfMemoryError: Container killed due to memory usage",
            },
          ],
        },
      ],
      [
        "an OutOfMemory task stoppedReason",
        {
          stopCode: "ServiceSchedulerInitiated",
          stoppedReason:
            "OutOfMemoryError: Container killed due to memory usage",
          containers: [{ name: "ontology-engine", exitCode: 137 }],
        },
      ],
      [
        "an essential container SIGKILLed with no reason given",
        {
          stopCode: "EssentialContainerExited",
          stoppedReason: "Essential container in task exited",
          containers: [{ name: "ontology-engine", exitCode: 137 }],
        },
      ],
    ])("matches %s", (_case, detail) => {
      expect(matchesOomRule(detail)).toBe(true);
    });

    test("is scoped to the ontology cluster", () => {
      const [clusterId] = Object.keys(
        template.findResources("AWS::ECS::Cluster"),
      );
      template.hasResourceProperties("AWS::Events::Rule", {
        Name: `${PREFIX}-ontology-oom`,
        EventPattern: Match.objectLike({
          detail: Match.objectLike({
            clusterArn: [{ "Fn::GetAtt": [clusterId, "Arn"] }],
          }),
        }),
      });
    });
  });

  test("EventBridge OOM rule surfaces a CloudWatch metric + alarm", () => {
    // rule → Logs log group + metric filter emitting COA/Ontology InductionTaskOOMKilled → alarm.
    template.hasResourceProperties("AWS::Logs::MetricFilter", {
      MetricTransformations: Match.arrayWith([
        Match.objectLike({
          MetricName: "InductionTaskOOMKilled",
          MetricNamespace: "COA/Ontology",
          MetricValue: "1",
        }),
      ]),
    });
    template.hasResourceProperties("AWS::CloudWatch::Alarm", {
      MetricName: "InductionTaskOOMKilled",
      Namespace: "COA/Ontology",
      ComparisonOperator: "GreaterThanOrEqualToThreshold",
      Threshold: 1,
    });
  });

  test("exports SSM parameter for endpoint", () => {
    // Endpoint uses the Cloud Map FQDN so it resolves outside ECS; the DNS suffix is a CFN token
    // here, so assert only the known prefix.
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/coa/ontology-engine/endpoint",
    });
  });
});

// The Dockerfile pins the base digest and runs `dnf upgrade --releasever=latest`,
// the only mechanism that pulls AL2023 security updates in past the pinned snapshot.
describe("ontology-engine Dockerfile CVE hygiene", () => {
  const dockerfile = fs.readFileSync(
    path.join(
      __dirname,
      "..",
      "..",
      "..",
      "packages",
      "ontology-engine",
      "Dockerfile",
    ),
    "utf8",
  );

  test("pins the base image to a digest, not a mutable tag", () => {
    const from = dockerfile.match(
      /^FROM .*amazonlinux:2023-minimal(@sha256:[a-f0-9]{64})?/m,
    );
    expect(from).not.toBeNull();
    // A digest pin (@sha256:...) must be present; a bare/:latest tag would let
    // the base float and silently reintroduce unpatched packages.
    expect(from?.[1]).toMatch(/@sha256:[a-f0-9]{64}/);
    expect(dockerfile).not.toMatch(/amazonlinux:2023-minimal\s*$/m);
  });

  test("runs dnf upgrade against the latest AL2023 release so OS security updates are applied", () => {
    // AL2023 locks dnf to the base image's repo snapshot; without
    // --releasever=latest a stale digest pin freezes the OS patch level.
    expect(dockerfile).toMatch(/dnf upgrade -y --releasever=latest/);
  });

  test("strips owlready2's unused Pellet reasoner (vulnerable bundled JARs)", () => {
    // We use HermiT only; Pellet's vendored jars (jena, log4j 2.19, httpclient
    // 4.2, xerces) carry CVEs and are dead weight. The build EMPTIES the pellet
    // dir but keeps the directory itself: owlready2's reasoning.py runs
    // os.listdir(<pkg>/pellet) at import time, so `rm -rf`-ing the whole dir
    // would make `import owlready2` raise FileNotFoundError and break HermiT too
    // (surfacing as REASONER_ERROR). An empty dir → os.listdir returns [].
    expect(dockerfile).toMatch(/pellet/);
    // Deletes the dir's contents (the vulnerable JARs) while keeping the dir.
    expect(dockerfile).toMatch(/find\b[^\n]*"?\$PELLET_DIR"?[^\n]*-delete/);
    // Must NOT remove the directory itself — that is the regression above.
    expect(dockerfile).not.toMatch(/rm -rf\b[^\n]*"?\$PELLET_DIR/);
    // And the build verifies owlready2 still imports after the strip.
    expect(dockerfile).toMatch(/import owlready2/);
  });

  test("never ships a pip with a vendored SBOM", () => {
    expectNoVendoredPipSbom(dockerfile);
  });
});

describe("OntologyStack with a long resource_prefix", () => {
  it("keeps every OpenSearch Serverless name valid", () => {
    expectValidAossNames(
      renderOntology({}, "TestOntologyLongPrefix", LONG_PREFIX_CONTEXT),
    );
  });
});
