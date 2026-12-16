// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import {
  CLOUDFRONT_ROUTING_RATE_LIMIT,
  CloudFrontRoutingTestStack,
  validateCloudFrontRoutingTestGuards,
} from "../../bin/cloudfront-routing-test-stack";

describe("CloudFront routing integration fixture", () => {
  it("requires opt-in, an allowlisted account, and an integration prefix", () => {
    expect(() =>
      validateCloudFrontRoutingTestGuards(
        "false",
        "123456789012",
        ["123456789012"],
        "scl-integ-job",
      ),
    ).toThrow(/required/);
    expect(() =>
      validateCloudFrontRoutingTestGuards(
        "true",
        "123456789012",
        ["999999999999"],
        "scl-integ-job",
      ),
    ).toThrow(/allowlisted/);
    expect(() =>
      validateCloudFrontRoutingTestGuards(
        "true",
        "123456789012",
        ["123456789012"],
        "scl-prod",
      ),
    ).toThrow(/scl-integ/);
  });

  it("uses the low threshold only in the dedicated fixture", () => {
    const app = new cdk.App({
      context: { resource_prefix: "scl-integ-job", env: "integ" },
    });
    const stack = new CloudFrontRoutingTestStack(app, "Fixture", {
      resourcePrefix: "scl-integ-job",
      env: { account: "123456789012", region: "us-east-1" },
    });
    const template = Template.fromStack(stack);
    template.hasResourceProperties("AWS::WAFv2::WebACL", {
      Rules: Match.arrayWith([
        Match.objectLike({
          Statement: {
            RateBasedStatement: {
              AggregateKeyType: "IP",
              Limit: CLOUDFRONT_ROUTING_RATE_LIMIT,
              ScopeDownStatement: {
                ByteMatchStatement: {
                  FieldToMatch: { UriPath: {} },
                  PositionalConstraint: "STARTS_WITH",
                  SearchString: "/waf-proof/",
                },
              },
            },
          },
        }),
      ]),
    });
    template.resourceCountIs("AWS::CloudFront::Distribution", 1);
  });
});
