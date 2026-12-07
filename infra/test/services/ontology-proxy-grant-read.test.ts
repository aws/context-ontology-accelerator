// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The ontology API proxy reads the caller's metric grant.
 *
 * It needs exactly what the metric API has for the same read: the
 * ResourceRoleMappings table name, and dynamodb:Query on its PrincipalIndex
 * GSI. Nothing else on that table, and nothing on its base table.
 */

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import { Template } from "aws-cdk-lib/assertions";
import {
  OntologyStack,
  OntologyStackProps,
} from "../../lib/stacks/services/ontology-stack";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { DEFAULT_RESOURCE_PREFIX, DEFAULT_ENV } from "../../lib/constants";

const RRM_TABLE_ARN =
  "arn:aws:dynamodb:us-east-1:123456789012:table/coa-dev-resource-role-mappings";

function render(): Template {
  const app = new cdk.App({
    context: {
      resource_prefix: DEFAULT_RESOURCE_PREFIX,
      env: DEFAULT_ENV,
      ecr_repository_arn:
        "arn:aws:ecr:us-east-1:123456789012:repository/coa-test",
      ecr_repository_name: "coa-test",
      ontology_engine_image_uri:
        "123456789012.dkr.ecr.us-east-1.amazonaws.com/coa-test:ontology-engine-test",
      "aws:cdk:bundling-stacks": [],
    },
  });
  const network = new NetworkStack(app, "GrantNetwork");
  const props: OntologyStackProps = {
    network,
    serviceNamespace: network.serviceNamespace,
    neptuneClusterArn:
      "arn:aws:neptune-db:us-east-1:123456789012:cluster-abc123/*",
    neptuneClusterEndpoint:
      "test-neptune.cluster-abc.us-east-1.neptune.amazonaws.com",
    ontologyArtifactsBucket: cdk.aws_s3.Bucket.fromBucketName(
      network,
      "GrantArtifactsBucket",
      "coa-dev-ontology-artifacts-123456789012",
    ),
    smusDomainId: "dzd-test123",
    allowedOrigin: "https://test.example.com",
    resourceRoleMappingsTable: dynamodb.Table.fromTableArn(
      network,
      "Rrm",
      RRM_TABLE_ARN,
    ),
  };
  return Template.fromStack(new OntologyStack(app, "GrantOntology", props));
}

type Statement = { Effect: string; Action: unknown; Resource: unknown };

describe("ontology API proxy grant read", () => {
  const template = render();
  const functions = template.findResources("AWS::Lambda::Function");
  const [proxy] = Object.values(functions).filter((f) =>
    JSON.stringify(f.Properties.FunctionName ?? "").includes(
      "-ontology-api-proxy",
    ),
  );
  const proxyRole = proxy.Properties.Role["Fn::GetAtt"][0];

  function statementsNaming(table: string): Array<[string[], Statement]> {
    return Object.values(template.findResources("AWS::IAM::Policy")).flatMap(
      (policy) =>
        (policy.Properties.PolicyDocument.Statement as Statement[])
          .filter((s) => JSON.stringify(s.Resource).includes(table))
          .map((s): [string[], Statement] => [
            (policy.Properties.Roles as Array<{ Ref: string }>).map(
              (r) => r.Ref,
            ),
            s,
          ]),
    );
  }

  test("the proxy is told the grant table", () => {
    expect(proxy.Properties.Environment.Variables.RRM_TABLE_NAME).toBe(
      "coa-dev-resource-role-mappings",
    );
  });

  test("the one statement on the grant table is dynamodb:Query on its PrincipalIndex, for the proxy", () => {
    const statements = statementsNaming("coa-dev-resource-role-mappings");
    expect(statements).toEqual([
      [
        [proxyRole],
        {
          Effect: "Allow",
          Action: "dynamodb:Query",
          Resource: `${RRM_TABLE_ARN}/index/PrincipalIndex`,
        },
      ],
    ]);
  });

  test("every failed grant read in the proxy is counted and alarmed", () => {
    // The proxy answers 503; its 5xx says nothing about why, so it is counted from the log, as the metric API is.
    const filters = Object.values(
      template.findResources("AWS::Logs::MetricFilter"),
    ).filter(
      (f) =>
        f.Properties.FilterPattern ===
        '{ $.event = "metric_grant_read_failed" }',
    );
    expect(filters).toHaveLength(1);
    const [filter] = filters;
    expect(JSON.stringify(filter.Properties.LogGroupName)).toContain(
      "ApiProxyFn",
    );
    const [transformation] = filter.Properties.MetricTransformations;
    template.hasResourceProperties("AWS::CloudWatch::Alarm", {
      Namespace: transformation.MetricNamespace,
      MetricName: transformation.MetricName,
      Threshold: 1,
      ComparisonOperator: "GreaterThanOrEqualToThreshold",
      TreatMissingData: "notBreaching",
    });
  });
});
