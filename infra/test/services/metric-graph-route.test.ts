// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Template, Match } from "aws-cdk-lib/assertions";
import { fromRoot } from "../../lib/paths";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import {
  METRIC_LAMBDA_BUNDLE,
  MetricServiceStack,
} from "../../lib/stacks/services/metric-service-stack";
import {
  _computeSourceHash,
  _copyCommands,
} from "../../lib/utils/python-bundling";

/**
 * The metric Lambda carries neptune's graph runtime as it is, and no bundled
 * graph catalog. Every namespace's
 * graph calls go through their registered source on a listed, IAM-granted graph cluster.
 * The optional legacy endpoint preserves existing export imports; new routes select each source's own endpoint.
 * No graph namespace is configured.
 */
jest.mock("../../lib/utils/python-bundling", () => ({
  ...jest.requireActual("../../lib/utils/python-bundling"),
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const TEST_ENV = { account: "123456789012", region: "us-west-2" };
const ENDPOINT = "coa-dev-neptune.cluster-abc.us-west-2.neptune.amazonaws.com";
const CLUSTER_ARN = "arn:aws:neptune-db:us-west-2:123456789012:cluster-ABC/*";

const DEMO_ENDPOINT =
  "coa-dev-demo-graph.cluster-xyz.us-west-2.neptune.amazonaws.com";

function metricTemplate(context: Record<string, unknown> = {}): Template {
  const app = new cdk.App({
    context: { "aws:cdk:bundling-stacks": [], ...context },
  });
  const network = new NetworkStack(app, "Net", { env: TEST_ENV });
  return Template.fromStack(
    new MetricServiceStack(app, "Metric", {
      vpc: network.vpc,
      lambdaSecurityGroup: network.lambdaSecurityGroup,
      sparqlSourceEgressSecurityGroup: network.sparqlSourceEgressSecurityGroup,
      aossSecurityGroup: network.aossSecurityGroup,
      neptuneEndpoint: ENDPOINT,
      neptuneClusterArn: CLUSTER_ARN,
      rolesTable: dynamodb.Table.fromTableName(network, "Roles", "test-roles"),
      resourceRoleMappingsTable: dynamodb.Table.fromTableArn(
        network,
        "Rrm",
        "arn:aws:dynamodb:us-west-2:123456789012:table/test-rrm",
      ),
      env: TEST_ENV,
    }),
  );
}

describe("the metric Lambda bundle for the graph route", () => {
  it("adds the prototype package as it is, and no bundled graph catalog", () => {
    expect(METRIC_LAMBDA_BUNDLE.srcDirs).toContain(
      fromRoot("packages/metric-graph/src"),
    );
    expect(METRIC_LAMBDA_BUNDLE.dataDirs ?? []).toEqual([]);
  });

  // The bundle installs from the hash-pinned lock, whose pins end in " \\" before their hashes.
  it("pins the graph route's runtime dependencies at the uv.lock versions", () => {
    const requirements = fs.readFileSync(
      METRIC_LAMBDA_BUNDLE.requirementsFile!,
      "utf8",
    );
    expect(requirements).toMatch(/^rdflib==7\.6\.0(?: \\)?$/m);
    expect(requirements).toMatch(/^jsonschema==4\.26\.0(?: \\)?$/m);
    expect(requirements).toMatch(/^pyparsing==3\.3\.2(?: \\)?$/m);
  });
});

describe("bundlePython data folders", () => {
  it("copies a data folder under its destination, after the source roots", () => {
    expect(
      _copyCommands({
        srcDirs: ["/r/a"],
        dataDirs: [{ src: "/r/b", dest: "x/y" }],
      }),
    ).toEqual([
      "cp -r /r/a/* /asset-output/",
      "mkdir -p /asset-output/x/y && cp -r /r/b/. /asset-output/x/y/",
    ]);
  });

  it("re-bundles when a data file or its destination changes", () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "coa-data-dir-"));
    const data = path.join(root, "data");
    fs.mkdirSync(data);
    fs.writeFileSync(path.join(data, "f.json"), "1");
    const base = {
      srcDirs: [] as string[],
      dataDirs: [{ src: data, dest: "d" }],
    };
    const first = _computeSourceHash(base);
    expect(
      _computeSourceHash({ ...base, dataDirs: [{ src: data, dest: "e" }] }),
    ).not.toBe(first);
    fs.writeFileSync(path.join(data, "f.json"), "2");
    expect(_computeSourceHash(base)).not.toBe(first);
    fs.rmSync(root, { recursive: true, force: true });
  });
});

describe("MetricServiceStack graph route", () => {
  it("names no graph cluster without a configured endpoint, and never COA's own catalog cluster", () => {
    const fns = metricTemplate().findResources("AWS::Lambda::Function");
    const api = Object.values(fns).find((fn) =>
      String(fn.Properties?.FunctionName ?? "").endsWith("metric-api"),
    );
    const vars = api?.Properties?.Environment?.Variables ?? {};
    expect(Object.keys(vars).filter((k) => k.startsWith("COA_GRAPH_"))).toEqual(
      ["COA_GRAPH_NEPTUNE_CLUSTERS"],
    );
    expect(vars.COA_GRAPH_NEPTUNE_CLUSTERS).toBe("");
    expect(vars.NEPTUNE_ENDPOINT).toBe(`https://${ENDPOINT}:8182`);
  });

  it("reads Neptune with SigV4 on that cluster only", () => {
    metricTemplate().hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: Match.arrayWith(["neptune-db:ReadDataViaQuery"]),
            Resource: CLUSTER_ARN,
          }),
        ]),
      },
    });
  });
});

describe("the metric graph route on an explicitly configured source cluster", () => {
  const apiVars = (template: Template) =>
    Object.values(
      template.findResources("AWS::Lambda::Function", {
        Properties: { FunctionName: Match.stringLikeRegexp("metric-api$") },
      }),
    )[0].Properties.Environment.Variables;
  const graphContext = {
    metric_api_graph_neptune_endpoint: DEMO_ENDPOINT,
    graph_source_neptune_clusters: "cluster-DEMO",
  };
  it("uses the configured endpoint and leaves the platform endpoint intact", () => {
    const vars = apiVars(metricTemplate(graphContext));
    expect(vars.COA_GRAPH_NEPTUNE_ENDPOINT).toBe(
      `https://${DEMO_ENDPOINT}:8182`,
    );
    expect(vars.NEPTUNE_ENDPOINT).toBe(`https://${ENDPOINT}:8182`);
  });
  it("grants only ReadDataViaQuery to the configured source cluster", () => {
    const policies =
      metricTemplate(graphContext).findResources("AWS::IAM::Policy");
    const statements = Object.values(policies).flatMap(
      (p) => p.Properties.PolicyDocument.Statement,
    );
    const source = statements.filter((s) =>
      JSON.stringify(s.Resource).includes("cluster-DEMO"),
    );
    expect(source).toHaveLength(1);
    expect(source[0].Action).toBe("neptune-db:ReadDataViaQuery");
    expect(JSON.stringify(source[0].Resource)).toContain("cluster-DEMO/*");
    expect(source[0].Condition).toEqual({
      StringEquals: { "neptune-db:QueryLanguage": "Sparql" },
    });
    const platform = statements.find((s) => s.Resource === CLUSTER_ARN);
    expect(platform.Condition).toBeUndefined();
    expect(platform.Action).toEqual([
      "neptune-db:ReadDataViaQuery",
      "neptune-db:WriteDataViaQuery",
      "neptune-db:DeleteDataViaQuery",
    ]);
  });
  it("grants each listed cluster even when no graph-route endpoint is set", () => {
    const template = metricTemplate({
      graph_source_neptune_clusters: "cluster-DEMO,cluster-OTHER",
    });
    expect(apiVars(template)).not.toHaveProperty("COA_GRAPH_NEPTUNE_ENDPOINT");
    expect(apiVars(template).COA_GRAPH_NEPTUNE_CLUSTERS).toBe(
      "cluster-DEMO,cluster-OTHER",
    );
    expect(JSON.stringify(template.toJSON())).toContain("cluster-OTHER/*");
    const statements = Object.values(
      template.findResources("AWS::IAM::Policy"),
    ).flatMap((policy) => policy.Properties.PolicyDocument.Statement);
    const describe = statements.filter((statement) =>
      JSON.stringify(statement.Action).includes("rds:DescribeDBClusters"),
    );
    expect(describe).toHaveLength(1);
    expect(describe[0].Action).toEqual([
      "rds:DescribeDBClusters",
      "rds:DescribeDBClusterEndpoints",
    ]);
    expect(describe[0].Resource).toHaveLength(2);
    expect(JSON.stringify(describe[0].Resource)).toContain(
      ":rds:us-west-2:123456789012:cluster:*",
    );
    expect(JSON.stringify(describe[0].Resource)).toContain(
      ":rds:us-west-2:123456789012:cluster-endpoint:*",
    );
  });
  it.each([
    { metric_api_graph_neptune_endpoint: DEMO_ENDPOINT },
    ...[
      "https://host:8182",
      "host:8182",
      "host/path",
      " ",
      "*",
      `${"a".repeat(64)}.example`,
      42,
    ].map((endpoint) => ({
      ...graphContext,
      metric_api_graph_neptune_endpoint: endpoint,
    })),
  ])("refuses an ungranted or malformed endpoint: %p", (context) => {
    expect(() => metricTemplate(context)).toThrow(
      /metric_api_graph_neptune_endpoint/,
    );
  });
  it("preserves external CloudFormation imports for an existing deployment", () => {
    const endpointExport = "source:Endpoint";
    const clusterExport = "source:ClusterResourceId";
    const template = metricTemplate({
      metric_api_graph_neptune_endpoint: `export:${endpointExport}`,
      graph_source_neptune_clusters: `export:${clusterExport}`,
    });
    expect(apiVars(template).COA_GRAPH_NEPTUNE_ENDPOINT).toEqual({
      "Fn::Join": [
        "",
        ["https://", { "Fn::ImportValue": endpointExport }, ":8182"],
      ],
    });
    const statements = Object.values(
      template.findResources("AWS::IAM::Policy"),
    ).flatMap((p) => p.Properties.PolicyDocument.Statement);
    expect(statements).toContainEqual(
      expect.objectContaining({
        Action: "neptune-db:ReadDataViaQuery",
        Resource: {
          "Fn::Join": [
            "",
            [
              "arn:",
              { Ref: "AWS::Partition" },
              ":neptune-db:us-west-2:123456789012:",
              { "Fn::ImportValue": clusterExport },
              "/*",
            ],
          ],
        },
      }),
    );
  });
});
