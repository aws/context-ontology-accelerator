// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Match, Template } from "aws-cdk-lib/assertions";
import type { Construct } from "constructs";

import { ApiStack } from "../../lib/stacks/services/api-stack";
import { DEFAULT_ENV, DEFAULT_RESOURCE_PREFIX } from "../../lib/constants";

// Private API Gateway for deployment_mode=private (#1769, MR3).

jest.mock("../../lib/utils/python-bundling", () => ({
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const ENV = { account: "123456789012", region: "us-east-1" };

const mkTable = (scope: Construct, id: string) =>
  new dynamodb.Table(scope, id, {
    partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    stream: dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
  });

function build(opts: {
  private?: boolean;
  customDomain?: boolean;
  context?: Record<string, string>;
}): Template {
  const app = new cdk.App({
    context: {
      resource_prefix: DEFAULT_RESOURCE_PREFIX,
      env: DEFAULT_ENV,
      "aws:cdk:bundling-stacks": [],
      ...opts.context,
    },
  });
  const dep = new cdk.Stack(app, "DepStack", { env: ENV });
  const vpc = new ec2.Vpc(dep, "Vpc");
  const vpce = new ec2.InterfaceVpcEndpoint(dep, "ExecuteApi", {
    vpc,
    service: ec2.InterfaceVpcEndpointAwsService.APIGATEWAY,
    privateDnsEnabled: false,
  });
  return Template.fromStack(
    new ApiStack(app, "TestApiPrivate", {
      env: ENV,
      allowedOrigin: "https://coa.internal.example.com",
      vpc,
      lambdaSecurityGroup: new ec2.SecurityGroup(dep, "LambdaSG", { vpc }),
      authorizerSecurityGroup: new ec2.SecurityGroup(dep, "AuthSG", { vpc }),
      rolesTable: mkTable(dep, "Roles"),
      resourceRoleMappingsTable: mkTable(dep, "RRM"),
      cacheInvalidationTable: mkTable(dep, "Cache"),
      ...(opts.private && { privateApi: { executeApiEndpoint: vpce } }),
      ...(opts.customDomain && {
        customDomain: {
          uiDomainName: "app.example.com",
          uiCertificateArn: "arn:aws:acm:us-east-1:123456789012:certificate/ui",
          apiDomainName: "api.example.com",
          apiCertificateArn:
            "arn:aws:acm:us-east-1:123456789012:certificate/api",
          hostedZoneId: "Z0000000000000000000",
        },
      }),
    }),
  );
}

function restApi(template: Template): any {
  const apis = template.findResources("AWS::ApiGateway::RestApi");
  const all = Object.values(apis) as any[];
  expect(all).toHaveLength(1);
  return all[0].Properties;
}

describe("ApiStack private mode (#1769)", () => {
  let template: Template;
  beforeAll(() => {
    template = build({ private: true });
  });

  it("is a PRIVATE endpoint bound to COA's execute-api endpoint", () => {
    const props = restApi(template);
    expect(props.EndpointConfiguration.Types).toEqual(["PRIVATE"]);
    expect(props.EndpointConfiguration.VpcEndpointIds).toHaveLength(1);
  });

  it("allows invoke only from COA's endpoint, with an explicit Deny", () => {
    const statements = restApi(template).Policy.Statement;
    const allow = statements.find((s: any) => s.Sid === "AllowCoaVpce");
    const deny = statements.find((s: any) => s.Sid === "DenyOtherVpce");
    expect(allow).toMatchObject({
      Effect: "Allow",
      Action: "execute-api:Invoke",
      Resource: "execute-api:/*",
    });
    expect(deny).toMatchObject({
      Effect: "Deny",
      Action: "execute-api:Invoke",
      Resource: "execute-api:/*",
    });
    expect(allow.Condition.StringEquals["aws:SourceVpce"]).toBeDefined();
    expect(deny.Condition.StringNotEquals["aws:SourceVpce"]).toEqual(
      allow.Condition.StringEquals["aws:SourceVpce"],
    );
  });

  it("has no custom domain", () => {
    template.resourceCountIs("AWS::ApiGateway::DomainName", 0);
    expect(restApi(template).DisableExecuteApiEndpoint).toBeUndefined();
  });

  it("logs the source VPC endpoint", () => {
    template.hasResourceProperties("AWS::ApiGateway::Stage", {
      AccessLogSetting: {
        Format: Match.stringLikeRegexp("\\$context\\.identity\\.vpceId"),
      },
    });
  });

  it("keeps the stage WAF association", () => {
    template.resourceCountIs("AWS::WAFv2::WebACLAssociation", 1);
  });

  it("drops the per-IP rate rule (all requests come from the ALB; the ALB WAF limits per user)", () => {
    const acls = template.findResources("AWS::WAFv2::WebACL");
    const names = (Object.values(acls) as any[]).flatMap((a) =>
      (a.Properties.Rules as any[]).map((r) => r.Name),
    );
    expect(names).not.toContain("RateLimitPerIp");
    expect(JSON.stringify(acls)).not.toContain("FORWARDED_IP");
  });

  it("counts 403s and JWKS fetch failures", () => {
    template.hasResourceProperties("AWS::Logs::MetricFilter", {
      MetricTransformations: [Match.objectLike({ MetricName: "Api403" })],
    });
    template.hasResourceProperties("AWS::Logs::MetricFilter", {
      FilterPattern: Match.stringLikeRegexp("Failed to fetch JWKS"),
    });
  });

  it("ignores api_endpoint_type", () => {
    const t = build({
      private: true,
      context: { api_endpoint_type: "REGIONAL" },
    });
    expect(restApi(t).EndpointConfiguration.Types).toEqual(["PRIVATE"]);
  });

  it("rejects a custom domain", () => {
    expect(() => build({ private: true, customDomain: true })).toThrow(
      /cannot have a custom domain/,
    );
  });
});

describe("ApiStack public mode stays as it was", () => {
  it("has no resource policy and no vpceId in the access log", () => {
    const template = build({});
    const props = restApi(template);
    expect(props.Policy).toBeUndefined();
    expect(JSON.stringify(props.EndpointConfiguration ?? {})).not.toContain(
      "PRIVATE",
    );
    template.resourceCountIs("AWS::Logs::MetricFilter", 0);
    template.hasResourceProperties("AWS::WAFv2::WebACL", {
      Rules: Match.arrayWith([
        Match.objectLike({
          Name: "RateLimitPerIp",
          Statement: {
            RateBasedStatement: Match.objectLike({ AggregateKeyType: "IP" }),
          },
        }),
      ]),
    });
    const stages = template.findResources("AWS::ApiGateway::Stage");
    for (const stage of Object.values(stages) as any[]) {
      expect(stage.Properties.AccessLogSetting.Format).not.toContain("vpceId");
    }
  });
});
