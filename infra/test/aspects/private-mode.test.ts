// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as apigw from "aws-cdk-lib/aws-apigateway";
import * as apigwv2 from "aws-cdk-lib/aws-apigatewayv2";
import * as bedrockagentcore from "aws-cdk-lib/aws-bedrockagentcore";
import * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as origins from "aws-cdk-lib/aws-cloudfront-origins";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as elbv2 from "aws-cdk-lib/aws-elasticloadbalancingv2";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Template } from "aws-cdk-lib/assertions";

import {
  PRIVATE_MODE_RULES,
  PrivateModeAspect,
} from "../../lib/aspects/private-mode";
import { PRIVATE_PROBE_METADATA } from "../../lib/constructs/private-front-door-monitoring";
import {
  addVpceOnlyRuntimePolicies,
  runtimeEndpointArn,
  vpceOnlyRuntimePolicy,
} from "../../lib/utils/agentcore-policy";

type Statement = Record<string, unknown>;

/**
 * Hand-made policies on the runtime and its DEFAULT endpoint, each built from
 * the real lock and then changed by `mutate`.
 */
function customLock(
  stack: cdk.Stack,
  runtimeArn: string,
  mutate: (statements: Statement[]) => Statement[],
): void {
  for (const [id, arn] of [
    ["P1", runtimeArn],
    ["P2", runtimeEndpointArn(runtimeArn)],
  ]) {
    const doc = vpceOnlyRuntimePolicy(arn, "vpce-0123456789abcdef0");
    const statements = doc.Statement as Statement[];
    new bedrockagentcore.CfnResourcePolicy(stack, id, {
      resourceArn: arn,
      policy: JSON.stringify({ ...doc, Statement: mutate(statements) }),
    });
  }
}

/** An internal ALB with the given probes and HealthyHostCount alarms. */
function frontDoor(
  stack: cdk.Stack,
  vpc: ec2.Vpc,
  probes: string[],
  healthAlarms: number,
): void {
  new elbv2.ApplicationLoadBalancer(stack, "Alb", {
    vpc,
    internetFacing: false,
  });
  for (const p of probes) {
    new cdk.CfnResource(stack, `Probe${p}`, {
      type: "Custom::Probe",
    }).node.addMetadata(PRIVATE_PROBE_METADATA, p);
  }
  for (let i = 0; i < healthAlarms; i++) {
    new cloudwatch.Metric({
      namespace: "AWS/ApplicationELB",
      metricName: "HealthyHostCount",
      label: `tg${i}`,
    }).createAlarm(stack, `Healthy${i}`, {
      threshold: 1,
      evaluationPeriods: 1,
    });
  }
}

/** A runtime like COA's: JWT authorizer, VPC mode, locked to an endpoint unless told otherwise. */
function runtime(
  stack: cdk.Stack,
  vpc: ec2.Vpc,
  opts: {
    lock?: "both" | "runtime" | "none";
    jwt?: boolean;
    vpcMode?: boolean;
  } = {},
): void {
  const { lock = "both", jwt = true, vpcMode = true } = opts;
  runtimeArnOf(stack, vpc, { lock, jwt, vpcMode });
}

function runtimeArnOf(
  stack: cdk.Stack,
  vpc: ec2.Vpc,
  opts: {
    lock?: "both" | "runtime" | "none";
    jwt?: boolean;
    vpcMode?: boolean;
  } = {},
): string {
  const { lock = "none", jwt = true, vpcMode = true } = opts;
  const rt = new bedrockagentcore.Runtime(stack, "Rt", {
    runtimeName: "coa_test_rt",
    agentRuntimeArtifact: bedrockagentcore.AgentRuntimeArtifact.fromImageUri(
      "123456789012.dkr.ecr.us-east-1.amazonaws.com/x:latest",
    ),
    ...(jwt && {
      authorizerConfiguration:
        bedrockagentcore.RuntimeAuthorizerConfiguration.usingJWT(
          "https://idp.example.com/.well-known/openid-configuration",
          undefined,
          ["client"],
        ),
    }),
    networkConfiguration: vpcMode
      ? bedrockagentcore.RuntimeNetworkConfiguration.usingVpc(stack, { vpc })
      : bedrockagentcore.RuntimeNetworkConfiguration.usingPublicNetwork(),
  });
  if (lock === "both") {
    addVpceOnlyRuntimePolicies(
      stack,
      "Rt",
      rt.agentRuntimeArn,
      "vpce-0123456789abcdef0",
    );
  } else if (lock === "runtime") {
    const [, endpoint] = addVpceOnlyRuntimePolicies(
      stack,
      "Rt",
      rt.agentRuntimeArn,
      "vpce-0123456789abcdef0",
    );
    stack.node.tryRemoveChild(endpoint.node.id);
  }
  return rt.agentRuntimeArn;
}

// Fail-closed private-mode rules (#1769): each crafted bad stack must fail synth.

function synth(add: (stack: cdk.Stack, vpc: ec2.Vpc) => void): () => void {
  const app = new cdk.App();
  const stack = new cdk.Stack(app, "S", {
    env: { account: "123456789012", region: "us-east-1" },
  });
  const vpc = new ec2.Vpc(stack, "Vpc", { natGateways: 0 });
  add(stack, vpc);
  cdk.Aspects.of(app).add(new PrivateModeAspect(PRIVATE_MODE_RULES));
  return () => Template.fromStack(stack);
}

describe("PrivateModeAspect rules (#1769)", () => {
  it("passes a stack with only private pieces", () => {
    expect(
      synth((stack, vpc) => {
        const sg = new ec2.SecurityGroup(stack, "Sg", { vpc });
        sg.addIngressRule(ec2.Peer.ipv4("10.0.0.0/8"), ec2.Port.tcp(443));
      }),
    ).not.toThrow();
  });

  it("fails on an internal ALB without the front door probes and alarms", () => {
    expect(
      synth((stack, vpc) => {
        new elbv2.ApplicationLoadBalancer(stack, "Alb", {
          vpc,
          internetFacing: false,
        });
      }),
    ).toThrow(/Private mode: front door has no inside probe/);
  });

  it("fails on a CloudFront distribution", () => {
    expect(
      synth((stack) => {
        new cloudfront.Distribution(stack, "Cf", {
          defaultBehavior: {
            origin: origins.S3BucketOrigin.withOriginAccessControl(
              new s3.Bucket(stack, "B"),
            ),
          },
        });
      }),
    ).toThrow(/Private mode: a CloudFront distribution/);
  });

  it("fails on an internet-facing load balancer", () => {
    expect(
      synth((stack, vpc) => {
        new elbv2.ApplicationLoadBalancer(stack, "Alb", {
          vpc,
          internetFacing: true,
        });
      }),
    ).toThrow(/Private mode: load balancer is not internal/);
  });

  it("fails on security group ingress from anywhere (inline and separate)", () => {
    expect(
      synth((stack, vpc) => {
        const sg = new ec2.SecurityGroup(stack, "Sg", { vpc });
        sg.addIngressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(443));
      }),
    ).toThrow(/security group allows ingress from 0\.0\.0\.0\/0/);
    expect(
      synth((stack, vpc) => {
        new ec2.CfnSecurityGroupIngress(stack, "Ing", {
          groupId: vpc.vpcDefaultSecurityGroup,
          ipProtocol: "tcp",
          fromPort: 443,
          toPort: 443,
          cidrIpv6: "::/0",
        });
      }),
    ).toThrow(/security group allows ingress from ::\/0/);
  });

  it("fails on a REST API that is not PRIVATE", () => {
    expect(
      synth((stack) => {
        const api = new apigw.RestApi(stack, "Api", {
          endpointTypes: [apigw.EndpointType.REGIONAL],
        });
        api.root.addMethod("GET", new apigw.MockIntegration());
      }),
    ).toThrow(/Private mode: REST API is not PRIVATE/);
  });

  it("passes a locked, JWT, VPC-mode AgentCore runtime", () => {
    expect(synth((stack, vpc) => runtime(stack, vpc))).not.toThrow();
  });

  it("fails on a runtime with no resource policy", () => {
    expect(
      synth((stack, vpc) => runtime(stack, vpc, { lock: "none" })),
    ).toThrow(/AgentCore runtime has no VPC-endpoint-only resource policy/);
  });

  it("fails on a runtime whose DEFAULT endpoint has no policy", () => {
    expect(
      synth((stack, vpc) => runtime(stack, vpc, { lock: "runtime" })),
    ).toThrow(/runtime endpoint DEFAULT has no VPC-endpoint-only/);
  });

  it("fails on a runtime with no JWT authorizer", () => {
    expect(synth((stack, vpc) => runtime(stack, vpc, { jwt: false }))).toThrow(
      /AgentCore runtime has no JWT authorizer/,
    );
  });

  it("fails on a runtime in public network mode", () => {
    expect(
      synth((stack, vpc) => runtime(stack, vpc, { vpcMode: false })),
    ).toThrow(/AgentCore runtime is not in VPC mode/);
  });

  describe("runtime lock is read from the policy, not matched as text", () => {
    const withLock = (mutate: (s: Statement[]) => Statement[]) =>
      synth((stack, vpc) =>
        customLock(stack, runtimeArnOf(stack, vpc), mutate),
      );

    it("passes the real lock written by hand", () => {
      expect(withLock((s) => s)).not.toThrow();
    });

    it("fails an allow-only policy", () => {
      expect(withLock((s) => s.filter((x) => x.Effect === "Allow"))).toThrow(
        /no VPC-endpoint-only resource policy/,
      );
    });

    it("fails a Deny on an unrelated action", () => {
      expect(
        withLock((s) =>
          s.map((x) =>
            x.Effect === "Deny"
              ? { ...x, Action: "bedrock-agentcore:GetAgentRuntime" }
              : x,
          ),
        ),
      ).toThrow(/no VPC-endpoint-only resource policy/);
    });

    it("fails a Deny that names another endpoint", () => {
      expect(
        withLock((s) =>
          s.map((x) =>
            x.Effect === "Deny"
              ? {
                  ...x,
                  Condition: {
                    StringNotEquals: {
                      "aws:SourceVpce": "vpce-0fffffffffffffff0",
                    },
                  },
                }
              : x,
          ),
        ),
      ).toThrow(/no VPC-endpoint-only resource policy/);
    });

    it("fails a Deny for one principal only", () => {
      expect(
        withLock((s) =>
          s.map((x) =>
            x.Effect === "Deny"
              ? { ...x, Principal: { AWS: "arn:aws:iam::123456789012:root" } }
              : x,
          ),
        ),
      ).toThrow(/no VPC-endpoint-only resource policy/);
    });
  });

  it.each(["::0/0", "0::/0", "10.0.0.0/0"])(
    "fails on security group ingress from %s (any /0)",
    (cidr) => {
      expect(
        synth((stack, vpc) => {
          new ec2.CfnSecurityGroupIngress(stack, "Ing", {
            groupId: vpc.vpcDefaultSecurityGroup,
            ipProtocol: "tcp",
            fromPort: 443,
            toPort: 443,
            ...(cidr.includes(":") ? { cidrIpv6: cidr } : { cidrIp: cidr }),
          });
        }),
      ).toThrow(/security group allows ingress from/);
    },
  );

  it("fails on an API Gateway HTTP API", () => {
    expect(
      synth((stack) => {
        new apigwv2.CfnApi(stack, "Http", { name: "x", protocolType: "HTTP" });
      }),
    ).toThrow(/HTTP or WebSocket API is a public entry point/);
  });

  it("fails on an API Gateway custom domain (v1 and v2)", () => {
    expect(
      synth((stack) => {
        new apigw.CfnDomainName(stack, "D1", { domainName: "api.example.com" });
      }),
    ).toThrow(/custom domain name is a public entry point/);
    expect(
      synth((stack) => {
        new apigwv2.CfnDomainName(stack, "D2", {
          domainName: "api.example.com",
        });
      }),
    ).toThrow(/custom domain name is a public entry point/);
  });

  describe("front door monitoring", () => {
    it("passes with both probes and three target-health alarms", () => {
      expect(
        synth((stack, vpc) => frontDoor(stack, vpc, ["inside", "outside"], 3)),
      ).not.toThrow();
    });

    it("fails without the outside probe", () => {
      expect(
        synth((stack, vpc) => frontDoor(stack, vpc, ["inside"], 3)),
      ).toThrow(/front door has no outside probe/);
    });

    it("fails with only two target-health alarms", () => {
      expect(
        synth((stack, vpc) => frontDoor(stack, vpc, ["inside", "outside"], 2)),
      ).toThrow(/HealthyHostCount alarm for each target group/);
    });
  });

  it("fails on a Lambda function URL", () => {
    expect(
      synth((stack) => {
        const fn = new lambda.Function(stack, "Fn", {
          runtime: lambda.Runtime.PYTHON_3_12,
          handler: "index.handler",
          code: lambda.Code.fromInline("def handler(e, c): pass"),
        });
        fn.addFunctionUrl({ authType: lambda.FunctionUrlAuthType.AWS_IAM });
      }),
    ).toThrow(/Private mode: a Lambda function URL/);
  });
});
