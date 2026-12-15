// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import { Construct } from "constructs";

/** SSM parameter with an endpoint's ENI ids, comma-separated (network stack writes, web stack reads). */
export function privateVpceEniIdsParameter(
  ssmPrefix: string,
  envName: string,
  service: string,
): string {
  return `${ssmPrefix}/${envName}/network/vpce/${service}/eni-ids`;
}

export interface PrivateFrontDoorNetworkProps {
  /** The platform VPC (COA-made or imported). */
  readonly vpc: ec2.IVpc;
  /** Subnets the front door lives in (COA's private workload subnets). */
  readonly subnets: ec2.SubnetSelection;
  /** CIDRs allowed to reach the internal ALB on 443. */
  readonly ingressCidrs: readonly string[];
  /** ID of the `bedrock-agentcore` interface endpoint the ALB forwards `/agentcore/*` to. */
  readonly agentCoreEndpointId: string;
  /** The AgentCore endpoint object when COA created it (COA-made VPC). */
  readonly ownedAgentCoreEndpoint?: ec2.InterfaceVpcEndpoint;
}

/**
 * Network pieces of the private front door (#1769, design §5 D3, §10):
 *
 * - interface VPC endpoints for `execute-api` and `s3`, private DNS off, so the
 *   internal ALB can reach the private API and the private web bucket by IP;
 * - the ALB security group (443 in from the customer's CIDRs only, 443 out to
 *   the endpoints only) and the endpoint security group (443 in from the ALB
 *   only: nothing else in the VPC uses these two endpoints, so a host in an
 *   imported VPC cannot skip the ALB's ingress CIDRs and WAF).
 *
 * Built in the network stack so the ALB (web stack) and the endpoints share
 * security groups without a cross-stack cycle.
 */
export class PrivateFrontDoorNetwork extends Construct {
  public readonly executeApiEndpoint: ec2.InterfaceVpcEndpoint;
  public readonly s3Endpoint: ec2.InterfaceVpcEndpoint;
  /** ID of the AgentCore data-plane endpoint used by the front door. */
  public readonly agentCoreEndpointId: string;
  /** Set when COA created the AgentCore endpoint; its ENI IDs are then known. */
  public readonly ownedAgentCoreEndpoint?: ec2.InterfaceVpcEndpoint;
  public readonly albSecurityGroup: ec2.SecurityGroup;
  public readonly endpointSecurityGroup: ec2.SecurityGroup;
  /** Subnets the front door spans, one per AZ (as interface endpoints use them). */
  public readonly subnets: ec2.SubnetSelection;
  /** Number of those subnets, and so of ENIs per endpoint. */
  public readonly subnetCount: number;

  constructor(
    scope: Construct,
    id: string,
    props: PrivateFrontDoorNetworkProps,
  ) {
    super(scope, id);
    const stack = cdk.Stack.of(this);

    this.albSecurityGroup = new ec2.SecurityGroup(this, "AlbSG", {
      vpc: props.vpc,
      description: "COA private front door ALB: 443 from customer CIDRs only",
      allowAllOutbound: false,
    });
    for (const cidr of props.ingressCidrs) {
      const peer = cidr.includes(":")
        ? ec2.Peer.ipv6(cidr)
        : ec2.Peer.ipv4(cidr);
      this.albSecurityGroup.addIngressRule(
        peer,
        ec2.Port.tcp(443),
        `HTTPS from ${cidr}`,
      );
    }

    this.endpointSecurityGroup = new ec2.SecurityGroup(this, "EndpointSG", {
      vpc: props.vpc,
      description:
        "COA private front door VPC endpoints: 443 from the front door ALB only",
      allowAllOutbound: false,
    });
    this.endpointSecurityGroup.addIngressRule(
      this.albSecurityGroup,
      ec2.Port.tcp(443),
      "HTTPS from the front door ALB",
    );
    this.albSecurityGroup.addEgressRule(
      this.endpointSecurityGroup,
      ec2.Port.tcp(443),
      "HTTPS to the front door VPC endpoints",
    );
    // The AgentCore endpoint keeps its own security group; the ALB reaches it
    // through the VPC, so allow 443 to the VPC CIDR as well.
    this.albSecurityGroup.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(443),
      "HTTPS to the AgentCore VPC endpoint",
    );

    // Interface endpoints place one ENI per AZ, so count subnets the same way.
    this.subnets = { ...props.subnets, onePerAz: true };
    this.subnetCount = props.vpc.selectSubnets(this.subnets).subnets.length;

    this.executeApiEndpoint = new ec2.InterfaceVpcEndpoint(
      this,
      "ExecuteApiEndpoint",
      {
        vpc: props.vpc,
        service: ec2.InterfaceVpcEndpointAwsService.APIGATEWAY,
        privateDnsEnabled: false,
        subnets: props.subnets,
        securityGroups: [this.endpointSecurityGroup],
        open: false,
      },
    );
    this.s3Endpoint = new ec2.InterfaceVpcEndpoint(
      this,
      "S3InterfaceEndpoint",
      {
        vpc: props.vpc,
        service: ec2.InterfaceVpcEndpointAwsService.S3,
        privateDnsEnabled: false,
        subnets: props.subnets,
        securityGroups: [this.endpointSecurityGroup],
        open: false,
      },
    );

    this.agentCoreEndpointId = props.agentCoreEndpointId;
    this.ownedAgentCoreEndpoint = props.ownedAgentCoreEndpoint;
  }
}
