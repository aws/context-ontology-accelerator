// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { CustomResource, Duration } from "aws-cdk-lib";
import type { ITable } from "aws-cdk-lib/aws-dynamodb";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Provider } from "aws-cdk-lib/custom-resources";
import type { Construct } from "constructs";
import { fromRoot } from "../paths";

/** Run once during the owner-format cutover, before replacing either the writer or the worker. */
export function importDrainGuard(
  scope: Construct,
  jobs: ITable,
): CustomResource {
  const handler = new lambda.Function(scope, "ImportDrainCheck", {
    runtime: lambda.Runtime.PYTHON_3_12,
    handler: "index.handler",
    code: lambda.Code.fromAsset(fromRoot("infra/lib/lambdas/import-drain")),
    timeout: Duration.minutes(15),
  });
  handler.addToRolePolicy(
    new iam.PolicyStatement({
      actions: ["dynamodb:Scan"],
      resources: [jobs.tableArn],
    }),
  );
  const provider = new Provider(scope, "ImportDrainProvider", {
    onEventHandler: handler,
  });
  return new CustomResource(scope, "ImportOwnerFormat", {
    resourceType: "Custom::MetricImportOwnerFormat",
    serviceToken: provider.serviceToken,
    properties: { Table: jobs.tableName, Format: "groupsJson" },
  });
}
