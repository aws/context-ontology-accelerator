// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";

import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { PrivateModeConfig } from "../../lib/utils/private-mode";

// Private deployment mode network pieces (#1769, MR2).

const TEST_ENV = { account: "123456789012", region: "us-east-1" };

const PRIVATE: PrivateModeConfig = {
  uiDomainName: "coa.internal.example.com",
  uiCertificateArn:
    "arn:aws:acm:us-east-1:123456789012:certificate/00000000-0000-0000-0000-000000000000",
  ingressCidrs: ["10.20.0.0/16", "192.168.1.0/24"],
  wafEnabled: true,
};

function build(
  privateMode?: PrivateModeConfig,
  context: Record<string, string> = {},
): { stack: NetworkStack; template: Template } {
  const app = new cdk.App({ context });
  const stack = new NetworkStack(app, "TestNetwork", {
    env: TEST_ENV,
    ...(privateMode && { privateMode }),
  });
  return { stack, template: Template.fromStack(stack) };
}

function interfaceEndpoints(template: Template, service: string): any[] {
  const all = template.findResources("AWS::EC2::VPCEndpoint", {
    Properties: { VpcEndpointType: "Interface" },
  });
  return (Object.values(all) as any[]).filter((r) =>
    JSON.stringify(r.Properties.ServiceName).includes(service),
  );
}

function securityGroup(template: Template, descriptionPrefix: string): any {
  const sgs = template.findResources("AWS::EC2::SecurityGroup");
  return (Object.values(sgs) as any[]).find((sg) =>
    (sg.Properties.GroupDescription as string).startsWith(descriptionPrefix),
  );
}

describe("NetworkStack private mode (#1769)", () => {
  it("adds nothing in public mode", () => {
    const { stack, template } = build();
    expect(stack.privateFrontDoor).toBeUndefined();
    expect(interfaceEndpoints(template, ".execute-api")).toHaveLength(0);
    expect(interfaceEndpoints(template, ".s3")).toHaveLength(0);
    expect(securityGroup(template, "COA private front door")).toBeUndefined();
    template.resourcePropertiesCountIs(
      "AWS::SSM::Parameter",
      { Name: Match.stringLikeRegexp("/network/vpce/") },
      0,
    );
  });

  it("creates execute-api and s3 interface endpoints with private DNS off", () => {
    const { template } = build(PRIVATE);
    for (const svc of [".execute-api", ".s3"]) {
      const eps = interfaceEndpoints(template, svc);
      expect(eps).toHaveLength(1);
      expect(eps[0].Properties.PrivateDnsEnabled).toBe(false);
      expect(eps[0].Properties.SecurityGroupIds).toHaveLength(1);
    }
  });

  it("opens the ALB security group to the ingress CIDRs only", () => {
    const { template } = build(PRIVATE);
    const alb = securityGroup(template, "COA private front door ALB");
    expect(alb).toBeDefined();
    const ingress = alb.Properties.SecurityGroupIngress;
    expect(ingress.map((r: any) => r.CidrIp).sort()).toEqual(
      ["10.20.0.0/16", "192.168.1.0/24"].sort(),
    );
    for (const rule of ingress) {
      expect(rule.FromPort).toBe(443);
      expect(rule.ToPort).toBe(443);
    }
  });

  it("does not allow all outbound from either security group", () => {
    const { template } = build(PRIVATE);
    for (const prefix of [
      "COA private front door ALB",
      "COA private front door VPC endpoints",
    ]) {
      const sg = securityGroup(template, prefix);
      const egress = sg.Properties.SecurityGroupEgress ?? [];
      for (const rule of egress) {
        expect(rule.CidrIp).not.toBe("0.0.0.0/0");
      }
    }
  });

  it("admits only the ALB to the front door endpoints (not the whole VPC)", () => {
    const { template } = build(PRIVATE);
    const sg = securityGroup(template, "COA private front door VPC endpoints");
    expect(sg.Properties.SecurityGroupIngress ?? []).toEqual([]);
    const ingress = Object.values(
      template.findResources("AWS::EC2::SecurityGroupIngress"),
    ).map((r: any) => r.Properties);
    for (const rule of ingress) {
      expect(rule.CidrIp).toBeUndefined();
    }
  });

  it("lets the ALB reach the endpoint security group on 443", () => {
    const { template } = build(PRIVATE);
    template.hasResourceProperties("AWS::EC2::SecurityGroupIngress", {
      IpProtocol: "tcp",
      FromPort: 443,
      ToPort: 443,
      SourceSecurityGroupId: Match.anyValue(),
    });
  });

  it("publishes the endpoint IDs to SSM", () => {
    const { template } = build(PRIVATE);
    for (const name of ["execute-api", "s3", "bedrock-agentcore"]) {
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Name: Match.stringLikeRegexp(`/network/vpce/${name}$`),
      });
    }
  });

  it("uses the COA-made AgentCore endpoint for a new VPC", () => {
    const { stack } = build(PRIVATE);
    expect(stack.privateFrontDoor?.agentCoreEndpointId).toBeDefined();
    expect(
      cdk.Token.isUnresolved(stack.privateFrontDoor!.agentCoreEndpointId),
    ).toBe(true);
  });

  describe("with an imported VPC", () => {
    const IMPORTED = {
      vpc_id: "vpc-0abc123",
      aoss_vpc_endpoint_id: "vpce-0abc123def4567890",
    };

    it("requires agentcore_vpc_endpoint_id", () => {
      expect(() => build(PRIVATE, IMPORTED)).toThrow(
        /requires context `agentcore_vpc_endpoint_id` \(env SCL_AGENTCORE_VPC_ENDPOINT_ID\)/,
      );
    });

    it("rejects a malformed agentcore_vpc_endpoint_id", () => {
      expect(() =>
        build(PRIVATE, { ...IMPORTED, agentcore_vpc_endpoint_id: "nope" }),
      ).toThrow(
        /requires context `agentcore_vpc_endpoint_id` \(env SCL_AGENTCORE_VPC_ENDPOINT_ID\)/,
      );
    });

    it("uses the given AgentCore endpoint", () => {
      const { stack } = build(PRIVATE, {
        ...IMPORTED,
        agentcore_vpc_endpoint_id: "vpce-0123456789abcdef0",
      });
      expect(stack.privateFrontDoor?.agentCoreEndpointId).toBe(
        "vpce-0123456789abcdef0",
      );
    });

    it("does not need agentcore_vpc_endpoint_id in public mode", () => {
      expect(() => build(undefined, IMPORTED)).not.toThrow();
    });
  });
});
