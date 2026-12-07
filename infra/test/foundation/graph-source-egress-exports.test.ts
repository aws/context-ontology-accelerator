// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// CloudFormation refuses to drop an export that a deployed consumer still imports, so
// the graph-source egress group and the exports deployed environments carry must keep
// their logical IDs and names.
import * as cdk from "aws-cdk-lib";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Template } from "aws-cdk-lib/assertions";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { StorageStack } from "../../lib/stacks/foundation/storage-stack";
import { SourcesStack } from "../../lib/stacks/services/sources-stack";

jest.mock("../../lib/utils/python-bundling", () => ({
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const TEST_ENV = { account: "123456789012", region: "us-east-1" };
const CONTEXT = {
  ecr_repository_arn: "arn:aws:ecr:us-east-1:123456789012:repository/coa-test",
  ecr_repository_name: "coa-test",
  sources_db_enrichment_image_uri:
    "123456789012.dkr.ecr.us-east-1.amazonaws.com/coa-test:db",
  sources_preprocessing_image_uri:
    "123456789012.dkr.ecr.us-east-1.amazonaws.com/coa-test:pre",
  sources_kg_build_image_uri:
    "123456789012.dkr.ecr.us-east-1.amazonaws.com/coa-test:kg",
  "aws:cdk:bundling-stacks": [],
};

// The logical IDs and auto-export names that environments deployed from the first
// two commits of the branch already carry; they must not change.
const SG_ID = "SparqlSourceEgressSG6BE00EC2";
const SG_EXPORT =
  "ExportsOutputFnGetAttSparqlSourceEgressSG6BE00EC2GroupId1C5CD2FA";
const CLUSTER_EXPORT = "ExportsOutputRefNeptuneClusterF0D32436";

function synth() {
  const app = new cdk.App({ context: CONTEXT });
  const network = new NetworkStack(app, "Network", { env: TEST_ENV });
  const storage = new StorageStack(app, "Storage", { network, env: TEST_ENV });
  const sources = new SourcesStack(app, "Sources", {
    network,
    storage,
    allowedOrigin: "https://test.example.com",
    env: TEST_ENV,
  });
  return {
    network: Template.fromStack(network).toJSON(),
    storage: Template.fromStack(storage).toJSON(),
    sources: Template.fromStack(sources).toJSON(),
  };
}

const exportNames = (template: any): string[] =>
  Object.entries(template.Outputs ?? {})
    .filter(([, o]: [string, any]) => o.Export)
    .map(([id]) => id)
    .sort();

describe("graph-source egress and the exports deployed environments import", () => {
  const on = synth();

  it("keeps the egress security group's logical ID and export name", () => {
    expect(on.network.Resources[SG_ID]?.Type).toBe("AWS::EC2::SecurityGroup");
    expect(exportNames(on.network)).toContain(SG_EXPORT);
    expect(exportNames(on.storage)).toContain(CLUSTER_EXPORT);
  });

  it("keeps the Neptune security-group export used by the separate example app", () => {
    const app = new cdk.App({ context: { "aws:cdk:bundling-stacks": [] } });
    const network = new NetworkStack(app, "coa-dev-network", { env: TEST_ENV });
    expect(Template.fromStack(network).toJSON().Outputs).toMatchObject({
      ExportsOutputFnGetAttNeptuneSG31D2E08EGroupIdEECF55F6: {
        Value: { "Fn::GetAtt": ["NeptuneSG31D2E08E", "GroupId"] },
        Export: {
          Name: "coa-dev-network:ExportsOutputFnGetAttNeptuneSG31D2E08EGroupIdEECF55F6",
        },
      },
    });
  });

  it("opens 8182 egress on the security group", () => {
    const egress = JSON.stringify(
      on.network.Resources[SG_ID].Properties.SecurityGroupEgress,
    );
    expect(egress).toContain('"FromPort":8182');
  });
  it("names the platform cluster for graph verify by its fixed identifier, not by an import", () => {
    const fns = Object.values(on.sources.Resources).filter(
      (r: any) =>
        r.Type === "AWS::Lambda::Function" &&
        r.Properties.Environment?.Variables?.PLATFORM_NEPTUNE_CLUSTER_ID,
    ) as any[];
    expect(fns).toHaveLength(1);
    const clusterId =
      fns[0].Properties.Environment.Variables.PLATFORM_NEPTUNE_CLUSTER_ID;
    const storageCluster = Object.values(on.storage.Resources).find(
      (r: any) => r.Type === "AWS::Neptune::DBCluster",
    ) as any;
    expect(clusterId).toBe(storageCluster.Properties.DBClusterIdentifier);
    expect(JSON.stringify(on.sources)).not.toContain(CLUSTER_EXPORT);
  });
});
