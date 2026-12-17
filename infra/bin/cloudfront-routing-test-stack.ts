// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as path from "node:path";

import * as cdk from "aws-cdk-lib";
import * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Construct } from "constructs";
import { PublicUIConstruct } from "../lib/constructs/public-ui-construct";
import { WafWebAcl } from "../lib/constructs/waf-web-acl";

export const CLOUDFRONT_ROUTING_RATE_LIMIT = 10;

export interface CloudFrontRoutingTestStackProps extends cdk.StackProps {
  readonly resourcePrefix: string;
}

export function validateCloudFrontRoutingTestGuards(
  optIn: unknown,
  account: string | undefined,
  allowedAccounts: string[],
  resourcePrefix: string,
): void {
  if (optIn !== "true") {
    throw new Error("cloudfront_routing_test=true is required");
  }
  if (!account || !allowedAccounts.includes(account)) {
    throw new Error("The current account is not allowlisted for this fixture");
  }
  if (!/^scl-integ-[a-z0-9-]+$/.test(resourcePrefix)) {
    throw new Error("resource_prefix must start with scl-integ-");
  }
}

/**
 * Standalone integration fixture, deliberately adjacent to its executable
 * rather than under lib/stacks: production stacks there must extend SCLStack
 * and have one-to-one Terraform roots, while this fixture has a separate
 * test-only Terraform mirror.
 */
export class CloudFrontRoutingTestStack extends cdk.Stack {
  constructor(
    scope: Construct,
    id: string,
    props: CloudFrontRoutingTestStackProps,
  ) {
    super(scope, id, props);

    const waf = new WafWebAcl(this, "DedicatedWebAcl", {
      scope: "CLOUDFRONT",
      namePrefix: "cloudfront-routing-test",
      rateLimit: CLOUDFRONT_ROUTING_RATE_LIMIT,
      rateLimitUriPathPrefix: "/waf-proof/",
    });
    const authorizer = new cloudfront.experimental.EdgeFunction(
      this,
      "DeterministicTestAuthorizer",
      {
        runtime: lambda.Runtime.NODEJS_24_X,
        handler: "index.handler",
        code: lambda.Code.fromAsset(
          path.join(__dirname, "../lambda/test-cloudfront-authorizer"),
        ),
      },
    );
    const ui = new PublicUIConstruct(this, "UI", {
      websiteContentPath: path.join(
        __dirname,
        "../test/fixtures/cloudfront-routing-site",
      ),
      runtimeConfig: {
        region: this.region,
        stage: "integ",
        authority: "https://test.invalid",
        clientId: "cloudfront-routing-test",
      },
      webAclId: waf.webAclArn,
      edgeAuthVersionArn: authorizer.currentVersion.functionArn,
    });

    new cdk.CfnOutput(this, "FixtureUrl", {
      value: `https://${ui.distribution.distributionDomainName}`,
    });
    new cdk.CfnOutput(this, "WebAclName", {
      value: waf.webAcl.name!,
    });
    new cdk.CfnOutput(this, "RateRuleMetricName", {
      value: `${props.resourcePrefix}-integ-cloudfront-routing-test-waf-rate-limit-per-ip`,
    });
  }
}
