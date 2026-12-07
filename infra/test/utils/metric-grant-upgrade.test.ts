// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { App, Stack } from "aws-cdk-lib";
import { Table, AttributeType } from "aws-cdk-lib/aws-dynamodb";
import { Template } from "aws-cdk-lib/assertions";
import { importDrainGuard } from "../../lib/utils/metric-grant-upgrade";

it("binds the deployment-time cutover to a single import job table", () => {
  const stack = new Stack(new App(), "Metric");
  const jobs = new Table(stack, "Jobs", {
    partitionKey: { name: "id", type: AttributeType.STRING },
  });
  importDrainGuard(stack, jobs);
  const template = Template.fromStack(stack);
  const id = stack.getLogicalId(
    jobs.node.defaultChild as import("aws-cdk-lib").CfnResource,
  );
  template.hasResourceProperties("Custom::MetricImportOwnerFormat", {
    Table: { Ref: id },
    Format: "groupsJson",
  });
  const statements = Object.values(template.findResources("AWS::IAM::Policy"))
    .flatMap((p) => p.Properties.PolicyDocument.Statement)
    .filter((s) => s.Action === "dynamodb:Scan");
  expect(statements).toEqual([
    {
      Action: "dynamodb:Scan",
      Effect: "Allow",
      Resource: { "Fn::GetAtt": [id, "Arn"] },
    },
  ]);
});
