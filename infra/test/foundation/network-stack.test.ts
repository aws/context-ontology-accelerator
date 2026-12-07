// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import { Template, Match } from "aws-cdk-lib/assertions";
import {
  NetworkStack,
  validateVpcCidr,
} from "../../lib/stacks/foundation/network-stack";

// Env required for fromLookup tests
const TEST_ENV = { account: "123456789012", region: "us-east-1" };

// An imported VPC must come with its OpenSearch Serverless aoss-data endpoint.
const IMPORTED_VPC = {
  vpc_id: "vpc-0abc123",
  aoss_vpc_endpoint_id: "vpce-0abc123def4567890",
};

function buildStack(context: Record<string, string> = {}): Template {
  const app = new cdk.App({ context });
  const stack = new NetworkStack(app, "TestNetwork");
  return Template.fromStack(stack);
}

/** Egress rules of the Glue-connector security group. */
function connectorEgress(template: Template): any[] {
  const sgs = template.findResources("AWS::EC2::SecurityGroup");
  const connector = (Object.values(sgs) as any[]).find((sg) =>
    (sg.Properties.GroupDescription as string).startsWith(
      "Glue Connection / Athena connector",
    ),
  );
  expect(connector).toBeDefined();
  return connector.Properties.SecurityGroupEgress ?? [];
}

/** Egress rules of the shared Lambda security group. */
function lambdaEgress(template: Template): any[] {
  const sgs = template.findResources("AWS::EC2::SecurityGroup");
  const lambda = (Object.values(sgs) as any[]).find((sg) =>
    (sg.Properties.GroupDescription as string).startsWith("Lambda functions"),
  );
  expect(lambda).toBeDefined();
  return lambda.Properties.SecurityGroupEgress ?? [];
}

/** Egress rules dedicated to direct-discovery Snowflake OCSP. */
function discoveryOcspEgress(template: Template): any[] {
  const sgs = template.findResources("AWS::EC2::SecurityGroup");
  const discovery = (Object.values(sgs) as any[]).find((sg) =>
    (sg.Properties.GroupDescription as string).startsWith(
      "Snowflake discovery OCSP",
    ),
  );
  expect(discovery).toBeDefined();
  return discovery.Properties.SecurityGroupEgress ?? [];
}

function buildStackWithEnv(context: Record<string, string> = {}): Template {
  const app = new cdk.App({ context });
  const stack = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
  return Template.fromStack(stack);
}

describe("NetworkStack", () => {
  describe("VPC", () => {
    it("creates a VPC with public and private subnets", () => {
      const template = buildStack();
      template.hasResourceProperties("AWS::EC2::VPC", {});
      // 2 AZs x 2 subnet types = 4 subnets
      template.resourceCountIs("AWS::EC2::Subnet", 4);
    });

    it("creates exactly one NAT gateway", () => {
      const template = buildStack();
      template.resourceCountIs("AWS::EC2::NatGateway", 1);
    });

    it("keeps the CDK default CIDR when vpc_cidr is unset", () => {
      // Existing deployments must see no diff.
      buildStack().hasResourceProperties("AWS::EC2::VPC", {
        CidrBlock: "10.0.0.0/16",
      });
    });

    it("builds the VPC and its subnets on vpc_cidr when set", () => {
      const template = buildStack({ vpc_cidr: "10.40.0.0/16" });
      template.hasResourceProperties("AWS::EC2::VPC", {
        CidrBlock: "10.40.0.0/16",
      });
      const subnets = Object.values(
        template.findResources("AWS::EC2::Subnet"),
      ).map((r: any) => r.Properties.CidrBlock);
      expect(subnets).toHaveLength(4);
      for (const cidr of subnets) {
        expect(cidr).toMatch(/^10\.40\.\d+\.0\/24$/);
      }
    });

    it("refuses vpc_cidr together with vpc_id", () => {
      expect(() =>
        buildStackWithEnv({ vpc_id: "vpc-0abc123", vpc_cidr: "10.40.0.0/16" }),
      ).toThrow(/mutually exclusive/);
    });

    it("refuses a vpc_cidr overlapping the peered network", () => {
      expect(() =>
        buildStack({
          vpc_cidr: "10.20.0.0/16",
          jdbc_peer_vpc_id: "vpc-0peer",
          jdbc_peer_cidrs: "10.20.0.0/16",
        }),
      ).toThrow(/overlaps peer network 10\.20\.0\.0\/16/);
    });

    it("uses fromLookup when vpc_id context is set (no VPC resource created)", () => {
      // fromLookup with a known account/region produces a dummy VPC at synth time
      const template = buildStackWithEnv(IMPORTED_VPC);
      template.resourceCountIs("AWS::EC2::VPC", 0);
    });

    it("uses the supplied aoss-data endpoint when importing a VPC", () => {
      const app = new cdk.App({ context: IMPORTED_VPC });
      const stack = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
      expect(stack.aossVpcEndpointId).toBe("vpce-0abc123def4567890");
    });

    describe("without an explicit stack env", () => {
      const saved = { ...process.env };
      afterEach(() => {
        process.env = { ...saved };
      });

      it("takes the CLI's account and region when importing a VPC", () => {
        // What `cdk synth` does with credentials: app.ts passes no env.
        process.env.CDK_DEFAULT_ACCOUNT = "123456789012";
        process.env.CDK_DEFAULT_REGION = "us-west-2";
        const app = new cdk.App({ context: IMPORTED_VPC });
        const stack = new NetworkStack(app, "TestNetwork");
        expect(stack.account).toBe("123456789012");
        expect(stack.region).toBe("us-west-2");
      });

      it("fails synth with a clear error when importing a VPC without credentials", () => {
        delete process.env.CDK_DEFAULT_ACCOUNT;
        delete process.env.CDK_DEFAULT_REGION;
        const app = new cdk.App({ context: IMPORTED_VPC });
        expect(() => new NetworkStack(app, "TestNetwork")).toThrow(
          /vpc_id needs an AWS account and region at synth.*CDK_DEFAULT_ACCOUNT and CDK_DEFAULT_REGION/,
        );
      });

      it("fails synth when importing a VPC with an account but no region", () => {
        process.env.CDK_DEFAULT_ACCOUNT = "123456789012";
        delete process.env.CDK_DEFAULT_REGION;
        const app = new cdk.App({ context: IMPORTED_VPC });
        expect(() => new NetworkStack(app, "TestNetwork")).toThrow(
          /vpc_id needs an AWS account and region at synth/,
        );
      });

      it("stays environment-agnostic without vpc_id", () => {
        process.env.CDK_DEFAULT_ACCOUNT = "123456789012";
        const stack = new NetworkStack(new cdk.App(), "TestNetwork");
        expect(cdk.Token.isUnresolved(stack.account)).toBe(true);
      });
    });

    it("fails synth when an imported VPC has no aoss_vpc_endpoint_id", () => {
      expect(() => buildStackWithEnv({ vpc_id: "vpc-0abc123" })).toThrow(
        /vpc_id requires aoss_vpc_endpoint_id.*com\.amazonaws\.us-east-1\.aoss-data/,
      );
    });

    it.each([
      ["the wrong prefix", "vpc-0abc123def4567890"],
      ["7 hex characters", "vpce-1a2b3c4"],
      ["18 hex characters", "vpce-0abc123def45678901"],
      ["uppercase hex", "vpce-0ABC123DEF4567890"],
      ["an inner space", "vpce-0abc123 def4567890"],
    ])("fails synth when aoss_vpc_endpoint_id has %s", (_case, id) => {
      expect(() =>
        buildStackWithEnv({ vpc_id: "vpc-0abc123", aoss_vpc_endpoint_id: id }),
      ).toThrow(/must be a VPC endpoint ID \(vpce-\.\.\.\)/);
    });

    it.each([
      ["8 hex characters (older IDs)", "vpce-1a2b3c4d", "vpce-1a2b3c4d"],
      ["17 hex characters", "vpce-0abc123def4567890", "vpce-0abc123def4567890"],
      ["surrounding whitespace, trimmed", " vpce-1a2b3c4d ", "vpce-1a2b3c4d"],
    ])("accepts an aoss_vpc_endpoint_id with %s", (_case, id, expected) => {
      const app = new cdk.App({
        context: { vpc_id: "vpc-0abc123", aoss_vpc_endpoint_id: id },
      });
      const stack = new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
      expect(stack.aossVpcEndpointId).toBe(expected);
    });

    it("fails synth when aoss_vpc_endpoint_id is set without vpc_id", () => {
      expect(() =>
        buildStack({ aoss_vpc_endpoint_id: "vpce-0abc123def4567890" }),
      ).toThrow(/only applies with vpc_id/);
    });
  });

  describe("VPC Endpoints", () => {
    it("creates S3 and DynamoDB gateway endpoints", () => {
      const template = buildStack();
      const endpoints = template.findResources("AWS::EC2::VPCEndpoint");
      // Gateway endpoints have ServiceName as Fn::Sub object
      const serviceNames = Object.values(endpoints).map((e: any) =>
        JSON.stringify(e.Properties.ServiceName),
      );
      expect(serviceNames.some((s) => s.includes("s3"))).toBe(true);
      expect(serviceNames.some((s) => s.includes("dynamodb"))).toBe(true);
    });

    it("creates Bedrock Runtime, CloudWatch Logs, ECR API, and ECR Docker interface endpoints", () => {
      const template = buildStack();
      const endpoints = template.findResources("AWS::EC2::VPCEndpoint");
      const serviceNames = Object.values(endpoints).map((e: any) =>
        JSON.stringify(e.Properties.ServiceName),
      );
      expect(serviceNames.some((s) => s.includes("bedrock-runtime"))).toBe(
        true,
      );
      expect(serviceNames.some((s) => s.includes("logs"))).toBe(true);
      expect(serviceNames.some((s) => s.includes("ecr.api"))).toBe(true);
      expect(serviceNames.some((s) => s.includes("ecr.dkr"))).toBe(true);
    });

    it("creates the additional AWS API interface endpoints for scoped egress", () => {
      const template = buildStack();
      const endpoints = template.findResources("AWS::EC2::VPCEndpoint");
      const serviceNames = Object.values(endpoints).map((e: any) =>
        JSON.stringify(e.Properties.ServiceName),
      );
      for (const fragment of [
        ".sts",
        ".events",
        ".sqs",
        ".states",
        ".athena",
        ".glue",
        ".lambda",
        ".ecs",
        ".datazone",
        "neptune-graph",
        ".aoss",
      ]) {
        expect(serviceNames.some((s) => s.includes(fragment))).toBe(true);
      }
    });

    it("does not create VPC endpoints when importing an existing VPC", () => {
      const template = buildStackWithEnv(IMPORTED_VPC);
      template.resourceCountIs("AWS::EC2::VPCEndpoint", 0);
    });
  });

  describe("Security Groups", () => {
    it("creates Neptune SG with correct description", () => {
      const template = buildStack();
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        GroupDescription: "Neptune cluster security group",
      });
    });

    it("Neptune SG ingress on 8182 is scoped to the ECS + Lambda SGs (not VPC CIDR)", () => {
      const template = buildStack();
      // Ingress is added after both client SGs exist, so it materializes as
      // standalone SecurityGroupIngress resources referencing a source SG.
      const ingress = template.findResources("AWS::EC2::SecurityGroupIngress", {
        Properties: {
          FromPort: 8182,
          ToPort: 8182,
          IpProtocol: "tcp",
          SourceSecurityGroupId: Match.anyValue(),
        },
      });
      // One rule from ECS SG + one from Lambda SG.
      expect(Object.keys(ingress).length).toBe(2);
      // And none of them open 8182 to a CIDR block.
      const cidrIngress = template.findResources(
        "AWS::EC2::SecurityGroupIngress",
        {
          Properties: { FromPort: 8182, CidrIp: Match.anyValue() },
        },
      );
      expect(Object.keys(cidrIngress).length).toBe(0);
    });

    it("creates ECS and Lambda security groups with egress locked down (no allow-all)", () => {
      const template = buildStack();
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        GroupDescription: "ECS Fargate tasks security group",
      });
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        GroupDescription: "Lambda functions security group",
      });
      // Neither SG should carry the CDK allow-all egress rule
      // (0.0.0.0/0 on IpProtocol "-1").
      const sgs = template.findResources("AWS::EC2::SecurityGroup");
      for (const sg of Object.values(sgs) as any[]) {
        const desc = sg.Properties.GroupDescription as string;
        if (desc.startsWith("ECS Fargate") || desc.startsWith("Lambda")) {
          const egress = sg.Properties.SecurityGroupEgress ?? [];
          expect(
            egress.some(
              (r: any) => r.IpProtocol === "-1" && r.CidrIp === "0.0.0.0/0",
            ),
          ).toBe(false);
          // 443 egress should be present.
          expect(
            egress.some((r: any) => r.FromPort === 443 && r.ToPort === 443),
          ).toBe(true);
        }
      }
    });

    it("authorizer SG keeps all-outbound egress (external IdP JWKS on any port)", () => {
      const template = buildStack();
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        GroupDescription: "API authorizer security group",
        SecurityGroupEgress: [
          Match.objectLike({ CidrIp: "0.0.0.0/0", IpProtocol: "-1" }),
        ],
      });
    });

    it("Lambda SG has egress to source-DB ports (direct JDBC discovery)", () => {
      const template = buildStack();
      const sgs = template.findResources("AWS::EC2::SecurityGroup");
      const lambdaSg = (Object.values(sgs) as any[]).find((sg) =>
        (sg.Properties.GroupDescription as string).startsWith(
          "Lambda functions",
        ),
      );
      expect(lambdaSg).toBeDefined();
      const egress = lambdaSg.Properties.SecurityGroupEgress ?? [];
      for (const port of [5432, 3306, 1433, 5439, 1521]) {
        expect(
          egress.some((r: any) => r.FromPort === port && r.ToPort === port),
        ).toBe(true);
      }
    });

    it("Connector SG restricts egress to source-DB ports + 443 (no allow-all)", () => {
      const template = buildStack();
      const sgs = template.findResources("AWS::EC2::SecurityGroup");
      const connector = (Object.values(sgs) as any[]).find((sg) =>
        (sg.Properties.GroupDescription as string).startsWith(
          "Glue Connection / Athena connector",
        ),
      );
      expect(connector).toBeDefined();
      const egress = connector.Properties.SecurityGroupEgress ?? [];
      // No allow-all egress.
      expect(
        egress.some(
          (r: any) => r.IpProtocol === "-1" && r.CidrIp === "0.0.0.0/0",
        ),
      ).toBe(false);
      // Each supported DB port + 443 present.
      for (const port of [5432, 3306, 1433, 5439, 1521, 443]) {
        expect(
          egress.some((r: any) => r.FromPort === port && r.ToPort === port),
        ).toBe(true);
      }
    });

    it("Connector and direct-discovery SGs allow port 80 for Snowflake OCSP by default", () => {
      const template = buildStack();
      for (const egress of [
        connectorEgress(template),
        discoveryOcspEgress(template),
      ]) {
        expect(
          egress.some((r: any) => r.FromPort === 80 && r.ToPort === 80),
        ).toBe(true);
        expect(
          egress.some(
            (r: any) => r.IpProtocol === "-1" && r.CidrIp === "0.0.0.0/0",
          ),
        ).toBe(false);
      }
      expect(
        lambdaEgress(template).some(
          (r: any) => r.FromPort === 80 && r.ToPort === 80,
        ),
      ).toBe(false);
    });

    it("Connector and direct-discovery SGs drop OCSP when connector_ocsp_egress=false", () => {
      // A deployment with no Snowflake source has no use for port 80 egress.
      const template = buildStack({ connector_ocsp_egress: "false" });
      for (const egress of [
        connectorEgress(template),
        discoveryOcspEgress(template),
      ]) {
        expect(
          egress.some((r: any) => r.FromPort === 80 && r.ToPort === 80),
        ).toBe(false);
      }
      const egress = connectorEgress(template);
      expect(
        egress.some((r: any) => r.FromPort === 443 && r.ToPort === 443),
      ).toBe(true);
    });

    it("connector_egress_cidrs scopes every connector egress rule, not just one port", () => {
      // The default is 0.0.0.0/0 because a managed connector reaching a SaaS
      // warehouse has no enumerable destination set; where the egress path IS
      // known (fixed NAT/proxy), this narrows OCSP, 443 and the DB ports alike.
      const egress = connectorEgress(
        buildStack({ connector_egress_cidrs: "10.20.0.0/16,192.0.2.10/32" }),
      );
      const internetBound = egress.filter((r: any) =>
        [80, 443, 5432, 3306, 1433, 5439, 1521].includes(r.FromPort),
      );
      expect(internetBound.length).toBeGreaterThan(0);
      for (const rule of internetBound) {
        expect(["10.20.0.0/16", "192.0.2.10/32"]).toContain(rule.CidrIp);
      }
      expect(egress.some((r: any) => r.CidrIp === "0.0.0.0/0")).toBe(false);
      // Both CIDRs get the full port set, so narrowing never silently drops one.
      for (const cidr of ["10.20.0.0/16", "192.0.2.10/32"]) {
        for (const port of [80, 443, 1521]) {
          expect(
            egress.some((r: any) => r.CidrIp === cidr && r.FromPort === port),
          ).toBe(true);
        }
      }
    });

    it("connector_egress_cidrs also scopes direct-discovery OCSP egress", () => {
      const egress = discoveryOcspEgress(
        buildStack({
          connector_egress_cidrs: "10.20.0.0/16,192.0.2.10/32",
        }),
      ).filter((r: any) => r.FromPort === 80 && r.ToPort === 80);

      expect(egress).toHaveLength(2);
      expect(egress.map((r: any) => r.CidrIp).sort()).toEqual(
        ["10.20.0.0/16", "192.0.2.10/32"].sort(),
      );
      expect(egress.some((r: any) => r.CidrIp === "0.0.0.0/0")).toBe(false);
    });
  });

  describe("SPARQL source egress", () => {
    const sparqlSgs = (template: Template) =>
      Object.values(template.findResources("AWS::EC2::SecurityGroup")).filter(
        (r: any) =>
          r.Properties.GroupDescription ===
          "Graph source SPARQL endpoint egress security group",
      );

    it("creates the SPARQL egress SG", () => {
      expect(sparqlSgs(buildStack())).toHaveLength(1);
    });

    it("opens only 8182 egress, to the VPC CIDR, on a dedicated SG", () => {
      const template = buildStack();
      const sg = Object.values(
        template.findResources("AWS::EC2::SecurityGroup"),
      ).find(
        (r: any) =>
          r.Properties.GroupDescription ===
          "Graph source SPARQL endpoint egress security group",
      ) as any;
      expect(sg).toBeDefined();
      const [vpcId] = Object.keys(template.findResources("AWS::EC2::VPC"));
      expect(sg.Properties.SecurityGroupEgress).toEqual([
        expect.objectContaining({
          IpProtocol: "tcp",
          FromPort: 8182,
          ToPort: 8182,
          CidrIp: { "Fn::GetAtt": [vpcId, "CidrBlock"] },
        }),
      ]);
    });

    it("adds 8182 egress to each peered and transit-gateway CIDR", () => {
      const template = buildStack({
        jdbc_peer_vpc_id: "vpc-0peer123",
        jdbc_peer_cidrs: "10.50.0.0/16,10.51.0.0/16",
        jdbc_tgw_id: "tgw-0abc",
        jdbc_tgw_cidrs: "10.60.0.0/16",
      });
      const sg = Object.values(
        template.findResources("AWS::EC2::SecurityGroup"),
      ).find(
        (r: any) =>
          r.Properties.GroupDescription ===
          "Graph source SPARQL endpoint egress security group",
      ) as any;
      const remote = sg.Properties.SecurityGroupEgress.filter(
        (e: any) => typeof e.CidrIp === "string",
      );
      expect(
        remote.map((e: any) => [e.CidrIp, e.FromPort, e.ToPort]).sort(),
      ).toEqual([
        ["10.50.0.0/16", 8182, 8182],
        ["10.51.0.0/16", 8182, 8182],
        ["10.60.0.0/16", 8182, 8182],
      ]);
    });

    it("leaves the shared Lambda SG without a public 8182 rule", () => {
      const template = buildStack();
      const lambdaSg = Object.values(
        template.findResources("AWS::EC2::SecurityGroup"),
      ).find(
        (r: any) =>
          r.Properties.GroupDescription === "Lambda functions security group",
      ) as any;
      const public8182 = (lambdaSg.Properties.SecurityGroupEgress ?? []).filter(
        (e: any) => e.FromPort === 8182 && e.CidrIp === "0.0.0.0/0",
      );
      expect(public8182).toHaveLength(0);
    });
  });

  describe("Cloud Map Namespace", () => {
    it("creates a shared PrivateDnsNamespace associated with the VPC", () => {
      const template = buildStack();
      template.hasResourceProperties(
        "AWS::ServiceDiscovery::PrivateDnsNamespace",
        {
          Name: Match.stringLikeRegexp(".*-services\\.local$"),
          Vpc: Match.anyValue(),
        },
      );
    });
  });

  describe("Outputs", () => {
    it("exports VPC ID", () => {
      const template = buildStack();
      const outputs = template.findOutputs("VpcId");
      expect(Object.keys(outputs).length).toBe(1);
    });

    // Read by scripts/deploy-managed-databricks-connector.sh, which attaches the COA-operated
    // connector to this VPC. The env segment keeps two environments in one account apart.
    it("publishes the VPC ID and private subnet IDs under the environment's SSM path", () => {
      const template = buildStack({ resource_prefix: "scl", env: "beta" });
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Name: "/scl/beta/network/vpc-id",
        Value: { Ref: Match.stringLikeRegexp("Vpc") },
      });
      const subnets = template.findResources("AWS::SSM::Parameter", {
        Properties: { Name: "/scl/beta/network/private-subnet-ids" },
      });
      const [param] = Object.values(subnets) as any[];
      expect(param).toBeDefined();
      // Both private subnets and no public one: a Lambda in a public subnet gets no egress.
      const joined = JSON.stringify(param.Properties.Value);
      expect(joined.match(/PrivateSubnet/g)).toHaveLength(2);
      expect(joined).not.toMatch(/PublicSubnet/);
    });
  });

  describe("Cross-network JDBC connectivity", () => {
    it("creates no connectivity resources by default", () => {
      const template = buildStack();
      template.resourceCountIs("AWS::EC2::VPCPeeringConnection", 0);
      template.resourceCountIs("AWS::EC2::TransitGatewayVpcAttachment", 0);
    });

    it("provisions VPC peering + routes from context", () => {
      const template = buildStack({
        jdbc_peer_vpc_id: "vpc-0peer123",
        jdbc_peer_cidrs: "10.20.0.0/16,10.21.0.0/16",
      });
      template.hasResourceProperties("AWS::EC2::VPCPeeringConnection", {
        PeerVpcId: "vpc-0peer123",
      });
      const routes = template.findResources("AWS::EC2::Route", {
        Properties: { VpcPeeringConnectionId: Match.anyValue() },
      });
      // 2 private subnets x 2 CIDRs.
      expect(Object.keys(routes).length).toBe(4);
    });

    it("throws when peer VPC is set without CIDRs", () => {
      expect(() => buildStack({ jdbc_peer_vpc_id: "vpc-0peer123" })).toThrow(
        /jdbc_peer_cidrs/,
      );
    });

    it("provisions a Transit Gateway attachment + routes from context", () => {
      const template = buildStack({
        jdbc_tgw_id: "tgw-0abc",
        jdbc_tgw_cidrs: "10.30.0.0/16",
      });
      template.hasResourceProperties("AWS::EC2::TransitGatewayVpcAttachment", {
        TransitGatewayId: "tgw-0abc",
      });
    });

    it("provisions a PrivateLink interface endpoint from context", () => {
      const template = buildStack({
        jdbc_privatelink_service: "com.amazonaws.vpce.us-east-1.vpce-svc-0abc",
        jdbc_privatelink_port: "5432",
      });
      template.hasResourceProperties("AWS::EC2::VPCEndpoint", {
        ServiceName: "com.amazonaws.vpce.us-east-1.vpce-svc-0abc",
        VpcEndpointType: "Interface",
      });
    });

    it("throws when PrivateLink service has an invalid port", () => {
      expect(() =>
        buildStack({
          jdbc_privatelink_service:
            "com.amazonaws.vpce.us-east-1.vpce-svc-0abc",
          jdbc_privatelink_port: "not-a-port",
        }),
      ).toThrow(/jdbc_privatelink_port/);
    });

    it("does not provision connectivity when importing an existing VPC", () => {
      const template = buildStackWithEnv({
        ...IMPORTED_VPC,
        jdbc_peer_vpc_id: "vpc-0peer123",
        jdbc_peer_cidrs: "10.20.0.0/16",
      });
      template.resourceCountIs("AWS::EC2::VPCPeeringConnection", 0);
    });
  });
});

describe("validateVpcCidr", () => {
  const ok = { azCount: 2, peerCidrs: [] as string[] };

  it.each(["10.40.0.0/16", "172.20.0.0/20", "192.168.4.0/22"])(
    "accepts %s",
    (cidr) => {
      expect(() => validateVpcCidr(cidr, ok)).not.toThrow();
    },
  );

  it.each([
    ["10.40.0.0", /not an IPv4 CIDR/],
    ["10.40.0.300/16", /not an IPv4 CIDR/],
    ["10.40.1.0/16", /host bits set/],
    ["10.0.0.0/8", /between \/16 and \/28/],
    ["10.40.0.0/23", /too small/],
  ])("rejects %s", (cidr, error) => {
    expect(() => validateVpcCidr(cidr, ok)).toThrow(error);
  });

  it("sizes the minimum by AZ count", () => {
    // 3 AZs need 6 /24s, so a /22 (4) is too small and a /21 (8) fits.
    expect(() =>
      validateVpcCidr("10.40.0.0/22", { azCount: 3, peerCidrs: [] }),
    ).toThrow(/use \/21 or larger/);
    expect(() =>
      validateVpcCidr("10.40.0.0/21", { azCount: 3, peerCidrs: [] }),
    ).not.toThrow();
  });

  it("rejects partial overlap with a peer and accepts an adjacent range", () => {
    expect(() =>
      validateVpcCidr("10.40.0.0/16", {
        azCount: 2,
        peerCidrs: ["10.40.128.0/20"],
      }),
    ).toThrow(/overlaps/);
    expect(() =>
      validateVpcCidr("10.40.0.0/16", {
        azCount: 2,
        peerCidrs: ["10.41.0.0/16"],
      }),
    ).not.toThrow();
  });
});

describe("NetworkStack vpc_subnet_ids pinning", () => {
  const VPC_ID = "vpc-0123456789abcdef0";

  // What `Vpc.fromLookup` reads from the context: a small primary block plus
  // larger subnets from secondary blocks.
  const LOOKUP = {
    vpcId: VPC_ID,
    vpcCidrBlock: "10.0.0.0/24",
    availabilityZones: ["us-east-1a", "us-east-1b"],
    subnetGroups: [
      {
        name: "Private",
        type: "Private",
        subnets: [
          ["subnet-0a1", "10.0.0.0/26", "us-east-1a"],
          ["subnet-0b1", "10.0.0.64/26", "us-east-1b"],
          ["subnet-0a2", "10.1.4.0/24", "us-east-1a"],
          ["subnet-0b2", "10.1.5.0/24", "us-east-1b"],
          ["subnet-0c3", "100.64.0.0/24", "us-east-1a"],
        ].map(([subnetId, cidr, availabilityZone]) => ({
          subnetId,
          cidr,
          availabilityZone,
          routeTableId: `rtb-${subnetId}`,
        })),
      },
    ],
  };

  /** Context key the VPC lookup reads, taken from a placeholder synth. */
  function lookupKey(): string {
    const app = new cdk.App({
      context: { ...IMPORTED_VPC, vpc_id: VPC_ID },
    });
    new NetworkStack(app, "Probe", { env: TEST_ENV });
    const missing = app.synth().manifest.missing ?? [];
    const lookup = missing.find((m) => m.provider === "vpc-provider");
    if (!lookup) {
      throw new Error("expected a pending VPC lookup");
    }
    return lookup.key;
  }

  function importedNetwork(
    subnetIds: string | undefined,
    seedLookup = true,
  ): NetworkStack {
    const app = new cdk.App({
      context: {
        ...IMPORTED_VPC,
        vpc_id: VPC_ID,
        ...(subnetIds === undefined ? {} : { vpc_subnet_ids: subnetIds }),
        ...(seedLookup ? { [lookupKey()]: LOOKUP } : {}),
      },
    });
    return new NetworkStack(app, "TestNetwork", { env: TEST_ENV });
  }

  /** Subnet IDs the stack publishes for workloads outside this app. */
  function publishedSubnetIds(network: NetworkStack): unknown {
    const params = Template.fromStack(network).findResources(
      "AWS::SSM::Parameter",
      {
        Properties: {
          Name: Match.stringLikeRegexp("/network/private-subnet-ids$"),
        },
      },
    );
    return Object.values(params).map((p) => p.Properties.Value);
  }

  it("keeps every looked-up private subnet without vpc_subnet_ids", () => {
    const network = importedNetwork(undefined);
    expect(network.vpc.vpcCidrBlock).toBe("10.0.0.0/24");
    expect(publishedSubnetIds(network)).toEqual([
      "subnet-0a1,subnet-0b1,subnet-0a2,subnet-0b2,subnet-0c3",
    ]);
  });

  it("pins workloads to the listed subnets and keeps the primary CIDR", () => {
    const network = importedNetwork("subnet-0a2, subnet-0b2");
    expect(network.vpc.vpcId).toBe(VPC_ID);
    expect(network.vpc.vpcCidrBlock).toBe("10.0.0.0/24");
    expect(network.vpc.availabilityZones).toEqual(["us-east-1a", "us-east-1b"]);
    expect(publishedSubnetIds(network)).toEqual(["subnet-0a2,subnet-0b2"]);
  });

  it("throws when a listed subnet is not a private subnet of the VPC", () => {
    expect(() => importedNetwork("subnet-0a2,subnet-0zz")).toThrow(
      /matched 1 private subnet\(s\) in VPC vpc-0123456789abcdef0/,
    );
  });

  it("skips pinning on the placeholder pass before the lookup resolves", () => {
    expect(() => importedNetwork("subnet-0zz", false)).not.toThrow();
  });

  it("pins subnets from unrelated secondary CIDR blocks", () => {
    const network = importedNetwork("subnet-0a2,subnet-0c3");
    expect(publishedSubnetIds(network)).toEqual(["subnet-0a2,subnet-0c3"]);
  });
});
