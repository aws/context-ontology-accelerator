#!/usr/bin/env node
// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import {
  CloudFrontRoutingTestStack,
  validateCloudFrontRoutingTestGuards,
} from "./cloudfront-routing-test-stack";

const app = new cdk.App();
const account = process.env.CDK_DEFAULT_ACCOUNT;
const allowedAccounts = String(
  app.node.tryGetContext("allowed_test_accounts") ?? "",
)
  .split(",")
  .map((value) => value.trim())
  .filter(Boolean);
const prefix = String(app.node.tryGetContext("resource_prefix") ?? "");

validateCloudFrontRoutingTestGuards(
  app.node.tryGetContext("cloudfront_routing_test"),
  account,
  allowedAccounts,
  prefix,
);
app.node.setContext("env", "integ");

new CloudFrontRoutingTestStack(app, `${prefix}-cloudfront-routing`, {
  resourcePrefix: prefix,
  env: { account, region: "us-east-1" },
  terminationProtection: false,
});
