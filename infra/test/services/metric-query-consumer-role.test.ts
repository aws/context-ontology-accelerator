// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Match, Template } from "aws-cdk-lib/assertions";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { MetricServiceStack } from "../../lib/stacks/services/metric-service-stack";

/**
 * A Glue source becomes queryable only after
 * the sources pipeline grants the consumer query role, whose ARN it reads from
 * /{prefix}/{env}/serve/runtime-role-arn. Only the serve stack wrote it, so
 * without the Playground stacks every SQL answer ran against the default
 * database. With publishQueryConsumerRole the metric API Lambda's role (the one
 * that runs EvaluateMetrics on Athena) is published there instead.
 */
jest.mock("../../lib/utils/python-bundling", () => ({
  ...jest.requireActual("../../lib/utils/python-bundling"),
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const TEST_ENV = { account: "123456789012", region: "us-west-2" };

function metric(publishQueryConsumerRole?: boolean): Template {
  const app = new cdk.App({
    context: {
      "aws:cdk:bundling-stacks": [],
      resource_prefix: "coa",
      env: "dev",
    },
  });
  const network = new NetworkStack(app, "Net", { env: TEST_ENV });
  return Template.fromStack(
    new MetricServiceStack(app, "Metric", {
      vpc: network.vpc,
      lambdaSecurityGroup: network.lambdaSecurityGroup,
      sparqlSourceEgressSecurityGroup: network.sparqlSourceEgressSecurityGroup,
      aossSecurityGroup: network.aossSecurityGroup,
      neptuneEndpoint: "n.cluster-x.us-west-2.neptune.amazonaws.com",
      neptuneClusterArn:
        "arn:aws:neptune-db:us-west-2:123456789012:cluster-X/*",
      rolesTable: dynamodb.Table.fromTableName(network, "Roles", "test-roles"),
      resourceRoleMappingsTable: dynamodb.Table.fromTableArn(
        network,
        "Rrm",
        "arn:aws:dynamodb:us-west-2:123456789012:table/test-rrm",
      ),
      env: TEST_ENV,
      ...(publishQueryConsumerRole !== undefined && {
        publishQueryConsumerRole,
      }),
    }),
  );
}

describe("MetricServiceStack query consumer role", () => {
  it("publishes the metric API role at the consumer role parameter", () => {
    const template = metric(true);
    const roles = template.findResources("AWS::IAM::Role");
    const apiRole = Object.keys(roles).find((id) =>
      id.startsWith("MetricApiFnServiceRole"),
    );
    expect(apiRole).toBeDefined();
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/coa/dev/serve/runtime-role-arn",
      Value: { "Fn::GetAtt": [apiRole, "Arn"] },
    });
  });

  it("publishes nothing by default (the serve stack owns the parameter)", () => {
    const params = metric().findResources("AWS::SSM::Parameter", {
      Properties: { Name: Match.stringLikeRegexp("serve/runtime-role-arn") },
    });
    expect(Object.keys(params)).toEqual([]);
  });
});
