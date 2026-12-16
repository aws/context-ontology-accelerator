// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { PublicUIConstruct } from "../../lib/constructs/public-ui-construct";
import type { RuntimeConfig } from "@coa/shared";

const runtimeConfig: RuntimeConfig = {
  region: "us-west-2",
  stage: "dev",
  authority: "https://example.com",
  clientId: "client",
};

function synth(edgeAuthVersionArn?: string): Template {
  const app = new cdk.App();
  const stack = new cdk.Stack(app, "RoutingTest", {
    env: { account: "123456789012", region: "us-west-2" },
  });
  new PublicUIConstruct(stack, "UI", {
    runtimeConfig,
    edgeAuthVersionArn,
  });
  return Template.fromStack(stack);
}

describe("PublicUIConstruct SPA routing", () => {
  it("uses origin-request routing only on the default behavior", () => {
    const template = synth();
    template.hasResourceProperties("AWS::CloudFront::Distribution", {
      DistributionConfig: Match.objectLike({
        CustomErrorResponses: Match.absent(),
        DefaultCacheBehavior: Match.objectLike({
          LambdaFunctionAssociations: [
            Match.objectLike({ EventType: "origin-request" }),
          ],
        }),
        CacheBehaviors: Match.arrayWith([
          Match.objectLike({
            PathPattern: "runtime-config.json",
            LambdaFunctionAssociations: Match.absent(),
          }),
        ]),
      }),
    });
  });

  it("keeps viewer auth separate from origin routing", () => {
    const template = synth(
      "arn:aws:lambda:us-east-1:123456789012:function:auth:1",
    );
    const distributions = template.findResources(
      "AWS::CloudFront::Distribution",
    );
    const config = Object.values(distributions)[0].Properties.DistributionConfig;
    expect(config.DefaultCacheBehavior.LambdaFunctionAssociations).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ EventType: "viewer-request" }),
        expect.objectContaining({ EventType: "origin-request" }),
      ]),
    );
    for (const behavior of config.CacheBehaviors) {
      expect(behavior.LambdaFunctionAssociations).toEqual([
        expect.objectContaining({ EventType: "viewer-request" }),
      ]);
    }
  });
});
