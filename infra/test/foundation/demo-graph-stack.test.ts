// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as fs from "fs";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import type { Construct } from "constructs";
import deployed from "../fixtures/affinity-graph.template.json";
import { Template } from "aws-cdk-lib/assertions";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { StorageStack } from "../../lib/stacks/foundation/storage-stack";

// The public mirror publishes infra/ but not examples/ (.npmignore), so a static import of the
// example would not compile there. The stack is loaded by path, and the suite runs only where
// the example exists.
const EXAMPLE_STACK = path.join(__dirname, "../../../examples/affinity-graph/lib/affinity-graph-stack");
const HAS_EXAMPLE = fs.existsSync(`${EXAMPLE_STACK}.ts`);

interface DemoGraphStack extends cdk.Stack {
  readonly clusterEndpoint: string;
  readonly clusterArn: string;
}
type DemoGraphStackClass = new (
  scope: Construct,
  id: string,
  props: cdk.StackProps & { networkSecurityGroupExport: string; neptuneSubnetGroupName: string },
) => DemoGraphStack;

function demoGraphStackClass(): DemoGraphStackClass {
  return require(EXAMPLE_STACK).DemoGraphStack;
}

/**
 * The demo graph gets a Neptune cluster of its own in the stack VPC, beside the platform
 * cluster. It reuses the platform cluster's subnet group and security group, so every caller that reaches Neptune
 * today reaches it with no new rule, and it is never deleted by a stack update.
 */
const TEST_ENV = { account: "123456789012", region: "us-west-2" };

function build(): {
  template: Template;
  network: NetworkStack;
  storage: StorageStack;
  stack: DemoGraphStack;
} {
  const app = new cdk.App({
    context: {
      resource_prefix: "coa",
      env: "dev",
      project_tag: "coa-example",
    },
  });
  const network = new NetworkStack(app, "Net", { env: TEST_ENV });
  const storage = new StorageStack(app, "Store", { network, env: TEST_ENV });
  const DemoGraph = demoGraphStackClass();
  const stack = new DemoGraph(app, "coa-dev-demo-graph", {
    networkSecurityGroupExport:
      "coa-dev-network:ExportsOutputFnGetAttNeptuneSG31D2E08EGroupIdEECF55F6",
    neptuneSubnetGroupName: storage.neptuneSubnetGroupName,
    env: TEST_ENV,
  });
  return { template: Template.fromStack(stack), network, storage, stack };
}

(HAS_EXAMPLE ? describe : describe.skip)("the separate affinity demo graph stack", () => {
  it("matches the deployed resources and both exports", () => {
    const template = build().template.toJSON();
    expect({
      Resources: template.Resources,
      Outputs: template.Outputs,
    }).toEqual(deployed);
  });
  it("has one IAM-auth, encrypted Neptune cluster on the platform's engine, subnet group and security group", () => {
    const { template, storage } = build();
    template.resourceCountIs("AWS::Neptune::DBCluster", 1);
    const [cluster] = Object.values(
      template.findResources("AWS::Neptune::DBCluster"),
    );
    expect(cluster.Properties).toMatchObject({
      DBClusterIdentifier: "coa-dev-demo-graph",
      EngineVersion: "1.4.7.0",
      IamAuthEnabled: true,
      StorageEncrypted: true,
      BackupRetentionPeriod: 7,
      DBSubnetGroupName: "coa-dev-neptune-subnet-group",
    });
    expect(storage.neptuneSubnetGroupName).toBe("coa-dev-neptune-subnet-group");
    const groups = cluster.Properties.VpcSecurityGroupIds;
    expect(groups).toHaveLength(1);
    expect(groups[0]["Fn::ImportValue"]).toMatch(
      /^coa-dev-network:ExportsOutputFnGetAttNeptuneSG[0-9A-F]{8}GroupId/,
    );
  });

  it("is protected from deletion and kept if the stack ever removes it", () => {
    const { template } = build();
    for (const type of [
      "AWS::Neptune::DBCluster",
      "AWS::Neptune::DBInstance",
    ]) {
      for (const resource of Object.values(template.findResources(type))) {
        expect(resource.DeletionPolicy).toBe("Retain");
        expect(resource.UpdateReplacePolicy).toBe("Retain");
      }
    }
    const [cluster] = Object.values(
      template.findResources("AWS::Neptune::DBCluster"),
    );
    expect(cluster.Properties.DeletionProtection).toBe(true);
  });

  it("has one db.t4g.medium instance in that cluster", () => {
    const { template } = build();
    template.resourceCountIs("AWS::Neptune::DBInstance", 1);
    template.hasResourceProperties("AWS::Neptune::DBInstance", {
      DBInstanceIdentifier: "coa-dev-demo-graph-1",
      DBInstanceClass: "db.t4g.medium",
      DBClusterIdentifier: "coa-dev-demo-graph",
    });
  });

  it("adds no subnet group, security group or security-group rule of its own", () => {
    const resources = build().template.toJSON().Resources;
    const types = Object.values(resources)
      .map((r: any) => r.Type)
      .sort();
    expect(types).toEqual([
      "AWS::Neptune::DBCluster",
      "AWS::Neptune::DBInstance",
    ]);
  });

  it("tags the cluster for the project and as the demo graph", () => {
    const { template } = build();
    const [cluster] = Object.values(
      template.findResources("AWS::Neptune::DBCluster"),
    );
    const tags = Object.fromEntries(
      (cluster.Properties.Tags as { Key: string; Value: string }[]).map((t) => [
        t.Key,
        t.Value,
      ]),
    );
    expect(tags).toMatchObject({
      Project: "coa-example",
      Component: "demo-graph",
    });
  });

  it("keeps both deployed exports without any product consumer", () => {
    const { template } = build();
    expect(template.toJSON().Outputs).toMatchObject({
      ExportsOutputFnGetAttDemoGraphClusterClusterResourceIdE6448832: {
        Value: { "Fn::GetAtt": ["DemoGraphCluster", "ClusterResourceId"] },
      },
      ExportsOutputFnGetAttDemoGraphClusterEndpointBF65436D: {
        Value: { "Fn::GetAtt": ["DemoGraphCluster", "Endpoint"] },
      },
    });
  });

  it("names the endpoint and the IAM data-access ARN by the cluster resource id", () => {
    const { stack } = build();
    expect(stack.resolve(stack.clusterEndpoint)).toEqual({
      "Fn::GetAtt": ["DemoGraphCluster", "Endpoint"],
    });
    expect(JSON.stringify(stack.resolve(stack.clusterArn))).toContain(
      '":neptune-db:us-west-2:123456789012:",{"Fn::GetAtt":["DemoGraphCluster","ClusterResourceId"]},"/*"',
    );
  });
});
