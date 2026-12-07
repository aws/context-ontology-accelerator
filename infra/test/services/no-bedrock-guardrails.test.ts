// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Template } from "aws-cdk-lib/assertions";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { StorageStack } from "../../lib/stacks/foundation/storage-stack";
import { OntologyStack } from "../../lib/stacks/services/ontology-stack";
import { SourcesStack } from "../../lib/stacks/services/sources-stack";

/**
 * With `deny_bedrock=true` the app deploys no guardrail stack, so
 * sources and ontology must not read the guardrail SSM parameters (a missing
 * SSM-typed parameter fails the deploy) and must not grant the guardrail path.
 * Every Bedrock call, guarded or not, is denied by the DenyBedrock aspect.
 */
jest.mock("../../lib/utils/python-bundling", () => ({
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const TEST_ENV = { account: "123456789012", region: "us-west-2" };
const CONTEXT = {
  ecr_repository_arn: "arn:aws:ecr:us-west-2:123456789012:repository/coa-test",
  ecr_repository_name: "coa-test",
  sources_db_enrichment_image_uri:
    "123456789012.dkr.ecr.us-west-2.amazonaws.com/coa-test:e",
  sources_preprocessing_image_uri:
    "123456789012.dkr.ecr.us-west-2.amazonaws.com/coa-test:p",
  sources_kg_build_image_uri:
    "123456789012.dkr.ecr.us-west-2.amazonaws.com/coa-test:k",
  ontology_engine_image_uri:
    "123456789012.dkr.ecr.us-west-2.amazonaws.com/coa-test:o",
  "aws:cdk:bundling-stacks": [],
};

function templates(bedrockGuardrails: boolean): Template[] {
  const app = new cdk.App({ context: CONTEXT });
  const network = new NetworkStack(app, "Net", { env: TEST_ENV });
  const storage = new StorageStack(app, "Store", { network, env: TEST_ENV });
  const sources = new SourcesStack(app, "Src", {
    network,
    storage,
    allowedOrigin: "https://test.example.com",
    env: TEST_ENV,
    bedrockGuardrails,
  });
  const ontology = new OntologyStack(app, "Onto", {
    network,
    serviceNamespace: network.serviceNamespace,
    neptuneClusterArn: storage.neptuneClusterArn,
    neptuneClusterEndpoint: storage.neptuneClusterEndpoint,
    ontologyArtifactsBucket: storage.ontologyArtifactsBucket,
    smusDomainId: "dzd-test123",
    allowedOrigin: "https://test.example.com",
    resourceRoleMappingsTable: cdk.aws_dynamodb.Table.fromTableName(
      network,
      "Rrm",
      "coa-dev-resource-role-mappings",
    ),
    env: TEST_ENV,
    bedrockGuardrails,
  });
  return [Template.fromStack(sources), Template.fromStack(ontology)];
}

const text = (t: Template) => JSON.stringify(t.toJSON());

describe("without guardrails (deny_bedrock)", () => {
  const [sources, ontology] = templates(false);

  it.each([
    ["sources", sources],
    ["ontology", ontology],
  ])("%s reads no guardrail SSM parameter", (_, template) => {
    expect(text(template)).not.toMatch(
      /\/bedrock\/(retrieval-)?guardrail-(id|version)/,
    );
  });

  it.each([
    ["sources", sources],
    ["ontology", ontology],
  ])("%s grants no ApplyGuardrail and sets no guardrail env", (_, template) => {
    expect(text(template)).not.toContain("bedrock:ApplyGuardrail");
    expect(text(template)).not.toMatch(
      /"(GUARDRAIL_SSM_PARAM|RETRIEVAL_GUARDRAIL_ID|RETRIEVAL_GUARDRAIL_VERSION)"/,
    );
  });
});

describe("with guardrails (the default)", () => {
  const [sources, ontology] = templates(true);

  it("keeps the guardrail wiring unchanged", () => {
    expect(text(sources)).toContain("/bedrock/retrieval-guardrail-id");
    expect(text(sources)).toContain("RETRIEVAL_GUARDRAIL_ID");
    expect(text(ontology)).toContain("GUARDRAIL_SSM_PARAM");
    expect(text(ontology)).toContain("bedrock:ApplyGuardrail");
  });

  it("gives the ontology task the retrieval guardrail's id and version from its parameters", () => {
    // The Ontology designer assistant screens with it (studio/agent_tools.py).
    const parameters: Record<string, { Type: string; Default: string }> =
      ontology.toJSON().Parameters ?? {};
    const [taskDef] = Object.values(
      ontology.findResources("AWS::ECS::TaskDefinition"),
    );
    const env: Array<{ Name: string; Value: { Ref?: string } }> =
      taskDef.Properties.ContainerDefinitions[0].Environment;
    for (const part of ["id", "version"]) {
      const name = `RETRIEVAL_GUARDRAIL_${part.toUpperCase()}`;
      const ref = env.find((e) => e.Name === name)?.Value.Ref;
      expect(ref).toBeDefined();
      expect(parameters[ref!]).toEqual({
        Type: "AWS::SSM::Parameter::Value<String>",
        Default: expect.stringMatching(
          new RegExp(`^/[^/]+/bedrock/retrieval-guardrail-${part}$`),
        ),
      });
    }
  });
});
