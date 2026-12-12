// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as elbv2 from "aws-cdk-lib/aws-elasticloadbalancingv2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as route53 from "aws-cdk-lib/aws-route53";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as s3deploy from "aws-cdk-lib/aws-s3-deployment";
import * as wafv2 from "aws-cdk-lib/aws-wafv2";
import * as cr from "aws-cdk-lib/custom-resources";
import { Construct } from "constructs";
import { RuntimeConfig, RUNTIME_CONFIG_FILENAME } from "@coa/shared";

import { AccessLogsBucket } from "./access-logs-bucket";
import { PrivateFrontDoorMonitoring } from "./private-front-door-monitoring";
import {
  PrivateFrontDoorNetwork,
  privateVpceEniIdsParameter,
} from "./private-front-door-network";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { resolveContext } from "../context";
import { buildContentSecurityPolicy } from "./public-ui-construct";
import { SCLConstruct } from "./scl-construct";
import { WafWebAcl } from "./waf-web-acl";

/**
 * ALB idle timeout. Above AgentCore's longest SSE gap so a streaming answer is
 * not cut; 900 s is the value agreed in design review (#1769, design §6).
 */
export const PRIVATE_ALB_IDLE_TIMEOUT_S = 900;

/** Same-origin path the ALB forwards to AgentCore (runtime-config `agentcoreBaseUrl`). */
export const PRIVATE_AGENTCORE_PATH = "/agentcore";

/** ALB listener header-modification limit per value. */
export const ALB_HEADER_VALUE_MAX_BYTES = 1024;

/** Listener rule priorities (design §7). Lower runs first. */
export const PRIVATE_RULE_PRIORITY = {
  agentCore: 10,
  api: 20,
  webAssets: 25,
  web: 30,
};

/**
 * Paths served as files from the UI bucket. Everything else under `/` is an
 * app route and gets `index.html`, as CloudFront's 403/404 fallback does in
 * public mode (an app route can contain a dot, e.g. a table name). Matches the
 * web-app build: Vite's `assets/`, and the files in `packages/web-app/public`
 * plus the deploy-time runtime-config. ALB allows at most 5 values here.
 */
export const PRIVATE_WEB_ASSET_PATHS = [
  "/assets/*",
  "/downloads/*",
  "/*.svg",
  "/runtime-config*.json",
];

export interface PrivateUIConstructProps {
  /** Network pieces from the network stack (endpoints, security groups). */
  readonly network: PrivateFrontDoorNetwork;
  readonly vpc: ec2.IVpc;
  /** Name users type, e.g. `coa.corp.example.com`. */
  readonly uiDomainName: string;
  /** ACM certificate for {@link uiDomainName}, in the deploy region. */
  readonly uiCertificateArn: string;
  /** Private hosted zone to add an alias for {@link uiDomainName} to. */
  readonly privateZoneId?: string;
  /** REGIONAL WAF on the ALB. */
  readonly wafEnabled: boolean;
  /** Private REST API ID and stage the `/api/*` rule forwards to. */
  readonly restApiId: string;
  readonly apiStageName: string;
  /** Path to the built web-app assets directory. */
  readonly websiteContentPath?: string;
  /** Runtime config written as `runtime-config.json`. */
  readonly runtimeConfig: RuntimeConfig;
  /** Full CSP override (context `content_security_policy`). */
  readonly contentSecurityPolicy?: string;
  /** Cognito hosted-UI domain prefix, for the CSP. */
  readonly cognitoDomainPrefix?: string;
  /**
   * Public URL of the private API's health route, which the outside probe
   * checks stays unreachable.
   */
  readonly publicApiHealthUrl?: string;
  /** Public AgentCore invocation URL the outside probe checks stays closed. */
  readonly publicAgentCoreUrl?: string;
}

/**
 * The private front door (#1769, design §5–§8): one internal ALB that serves
 * the web app, the API, and AgentCore on one origin, `https://<uiDomainName>`.
 *
 * | Path           | Target (IP target group of VPC endpoint ENIs) | Rewrite |
 * |----------------|-----------------------------------------------|---------|
 * | `/agentcore/*` | `bedrock-agentcore` endpoint                  | drop `/agentcore` |
 * | `/api/*`       | `execute-api` endpoint → private API          | `/api/x` → `/<stage>/x` |
 * | `/*`           | `s3` interface endpoint → private web bucket  | no-dot path → `/index.html` |
 *
 * Each rule also rewrites the Host header to the service's own hostname, as
 * the endpoints are reached by IP with private DNS off.
 */
export class PrivateUIConstruct extends SCLConstruct {
  public readonly loadBalancer: elbv2.ApplicationLoadBalancer;
  public readonly listener: elbv2.ApplicationListener;
  public readonly uiBucket: s3.Bucket;
  /** `https://<uiDomainName>`. */
  public readonly siteUrl: string;
  public readonly monitoring: PrivateFrontDoorMonitoring;

  constructor(scope: Construct, id: string, props: PrivateUIConstructProps) {
    super(scope, id);
    const stack = cdk.Stack.of(this);
    const region = stack.region;
    const net = props.network;
    this.siteUrl = `https://${props.uiDomainName}`;

    // ── Web bucket: private, readable only through COA's S3 endpoint ──
    const uiAccessLogs = new AccessLogsBucket(this, "UIAccessLogs", {
      nameSuffix: "ui-logs",
    });
    this.uiBucket = new s3.Bucket(this, "UIBucket", {
      bucketName: `${this.prefixed("ui-assets")}-${stack.account}-${region}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      serverAccessLogsBucket: uiAccessLogs.bucket,
      serverAccessLogsPrefix: "ui-assets/",
      enforceSSL: true,
      versioned: true,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
    });
    // Principal "*" with aws:SourceVpce is not "public" for Block Public Access;
    // the ALB forwards the browser's request without signing it.
    this.uiBucket.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: "ReadViaCoaS3Endpoint",
        principals: [new iam.AnyPrincipal()],
        actions: ["s3:GetObject"],
        resources: [this.uiBucket.arnForObjects("*")],
        conditions: {
          StringEquals: { "aws:SourceVpce": net.s3Endpoint.vpcEndpointId },
        },
      }),
    );

    const sources: s3deploy.ISource[] = [
      s3deploy.Source.jsonData(RUNTIME_CONFIG_FILENAME, props.runtimeConfig),
    ];
    if (props.websiteContentPath) {
      sources.unshift(s3deploy.Source.asset(props.websiteContentPath));
    }
    // No CDN in front, so S3's own header is what the browser sees. Same
    // effective policy as public mode's CloudFront (Cache-Control no-store),
    // which matters most for runtime-config.json.
    new s3deploy.BucketDeployment(this, "DeployWebsite", {
      sources,
      destinationBucket: this.uiBucket,
      cacheControl: [s3deploy.CacheControl.noStore()],
    });

    // ── Internal ALB ──
    const albLogs = new AccessLogsBucket(this, "AlbAccessLogs", {
      nameSuffix: "alb-logs",
    });
    this.loadBalancer = new elbv2.ApplicationLoadBalancer(this, "Alb", {
      vpc: props.vpc,
      internetFacing: false,
      vpcSubnets: net.subnets,
      securityGroup: net.albSecurityGroup,
      idleTimeout: cdk.Duration.seconds(PRIVATE_ALB_IDLE_TIMEOUT_S),
      dropInvalidHeaderFields: true,
    });
    // Region-agnostic form of logAccessLogs(): the log-delivery service
    // principal works in every Region, the stack's Region is a token here.
    const logPrefix = "alb";
    albLogs.bucket.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: "AlbAccessLogDelivery",
        principals: [
          new iam.ServicePrincipal(
            "logdelivery.elasticloadbalancing.amazonaws.com",
          ),
        ],
        actions: ["s3:PutObject"],
        resources: [
          albLogs.bucket.arnForObjects(
            `${logPrefix}/AWSLogs/${stack.account}/*`,
          ),
        ],
        conditions: {
          ArnLike: {
            "aws:SourceArn": stack.formatArn({
              service: "elasticloadbalancing",
              resource: "loadbalancer",
              resourceName: "*",
            }),
          },
        },
      }),
    );
    this.loadBalancer.setAttribute("access_logs.s3.enabled", "true");
    this.loadBalancer.setAttribute(
      "access_logs.s3.bucket",
      albLogs.bucket.bucketName,
    );
    this.loadBalancer.setAttribute("access_logs.s3.prefix", logPrefix);
    // The bucket policy must exist before the ALB checks write access.
    this.loadBalancer.node.addDependency(albLogs.bucket);

    this.listener = this.loadBalancer.addListener("Https", {
      port: 443,
      protocol: elbv2.ApplicationProtocol.HTTPS,
      sslPolicy: elbv2.SslPolicy.TLS13_RES,
      certificates: [elbv2.ListenerCertificate.fromArn(props.uiCertificateArn)],
      // Ingress is set on the network stack's ALB security group.
      open: false,
      defaultAction: elbv2.ListenerAction.fixedResponse(404, {
        contentType: "text/plain",
        messageBody: "Not found",
      }),
    });
    // Security headers CloudFront adds in public mode, set by the listener here.
    // ALB caps each header value at 1 KB; the derived policy is ~800 bytes.
    if (
      props.contentSecurityPolicy &&
      !cdk.Token.isUnresolved(props.contentSecurityPolicy) &&
      Buffer.byteLength(props.contentSecurityPolicy) >
        ALB_HEADER_VALUE_MAX_BYTES
    ) {
      throw new Error(
        `content_security_policy is ${Buffer.byteLength(props.contentSecurityPolicy)} bytes; ` +
          `the private ALB allows at most ${ALB_HEADER_VALUE_MAX_BYTES}.`,
      );
    }
    (this.listener.node.defaultChild as elbv2.CfnListener).listenerAttributes =
      [
        {
          key: "routing.http.response.strict_transport_security.header_value",
          value: "max-age=63072000; includeSubDomains; preload",
        },
        {
          key: "routing.http.response.x_content_type_options.header_value",
          value: "nosniff",
        },
        {
          key: "routing.http.response.x_frame_options.header_value",
          value: "DENY",
        },
        {
          key: "routing.http.response.content_security_policy.header_value",
          value: buildContentSecurityPolicy(
            props.runtimeConfig,
            props.contentSecurityPolicy,
            props.cognitoDomainPrefix,
            true,
          ),
        },
      ];

    // ── Targets: the endpoints' ENI IPs ──
    const agentCoreTg = this.ipTargetGroup(
      "AgentCore",
      props.vpc,
      net.ownedAgentCoreEndpoint
        ? this.eniIps("AgentCore", net, "bedrock-agentcore")
        : this.importedEndpointIps("AgentCore", net, props.vpc),
    );
    const apiTg = this.ipTargetGroup(
      "Api",
      props.vpc,
      this.eniIps("Api", net, "execute-api"),
    );
    const webTg = this.ipTargetGroup(
      "Web",
      props.vpc,
      this.eniIps("Web", net, "s3"),
    );

    this.rule(
      "AgentCoreRule",
      PRIVATE_RULE_PRIORITY.agentCore,
      ["/agentcore/*"],
      agentCoreTg,
      `bedrock-agentcore.${region}.amazonaws.com`,
      { regex: "^/agentcore(/.*)$", replace: "$1" },
    );
    this.rule(
      "ApiRule",
      PRIVATE_RULE_PRIORITY.api,
      ["/api/*"],
      apiTg,
      `${props.restApiId}.execute-api.${region}.amazonaws.com`,
      { regex: "^/api/(.*)$", replace: `/${props.apiStageName}/$1` },
    );
    const bucketHost = `${this.uiBucket.bucketName}.s3.${region}.amazonaws.com`;
    // Static files: forwarded as they are.
    this.rule(
      "WebAssetsRule",
      PRIVATE_RULE_PRIORITY.webAssets,
      PRIVATE_WEB_ASSET_PATHS,
      webTg,
      bucketHost,
    );
    // Every other path is an app route, served by the SPA's index.html.
    this.rule("WebRule", PRIVATE_RULE_PRIORITY.web, ["/*"], webTg, bucketHost, {
      regex: "^.*$",
      replace: "/index.html",
    });

    // ── WAF (REGIONAL) on the ALB ──
    let wafWebAclName: string | undefined;
    if (props.wafEnabled) {
      const waf = new WafWebAcl(this, "AlbWaf", {
        scope: "REGIONAL",
        namePrefix: "alb",
        // The API's own WAF (behind this one) handles query-string size, with
        // an exception for DataZone pagination tokens on /tables, and body
        // size for /api. AgentCore (/agentcore) had no WAF in public mode;
        // its query and MCP bodies can exceed the rule set's 8 KB body limit.
        excludedCommonRules: [
          "SizeRestrictions_QUERYSTRING",
          "SizeRestrictions_BODY",
        ],
      });
      new wafv2.CfnWebACLAssociation(this, "AlbWafAssociation", {
        resourceArn: this.loadBalancer.loadBalancerArn,
        webAclArn: waf.webAclArn,
      });
      wafWebAclName = waf.webAcl.name;
      // WAF requires the aws-waf-logs- name prefix for CloudWatch Logs delivery.
      const wafLogs = new logs.LogGroup(this, "AlbWafLogs", {
        logGroupName: `aws-waf-logs-${this.prefixed("alb")}`,
        retention: logs.RetentionDays.ONE_MONTH,
        removalPolicy: cdk.RemovalPolicy.DESTROY,
      });
      new wafv2.CfnLoggingConfiguration(this, "AlbWafLogging", {
        resourceArn: waf.webAclArn,
        logDestinationConfigs: [
          stack.formatArn({
            service: "logs",
            resource: "log-group",
            resourceName: wafLogs.logGroupName,
            arnFormat: cdk.ArnFormat.COLON_RESOURCE_NAME,
          }),
        ],
        // Never log the bearer token.
        redactedFields: [{ singleHeader: { Name: "authorization" } }],
      });
    }

    // ── Alarms, probes, dashboard (design §19) ──
    this.monitoring = new PrivateFrontDoorMonitoring(this, "Monitoring", {
      vpc: props.vpc,
      subnets: net.subnets,
      loadBalancer: this.loadBalancer,
      albSecurityGroup: net.albSecurityGroup,
      targetGroups: { web: webTg, api: apiTg, agentcore: agentCoreTg },
      uiDomainName: props.uiDomainName,
      ...(wafWebAclName && { wafWebAclName }),
      publicApiHealthUrl:
        props.publicApiHealthUrl ??
        `https://${props.restApiId}.execute-api.${region}.amazonaws.com/${props.apiStageName}/health`,
      ...(props.publicAgentCoreUrl && {
        publicAgentCoreUrl: props.publicAgentCoreUrl,
      }),
    });

    // ── DNS ──
    if (props.privateZoneId) {
      new route53.CfnRecordSet(this, "UiAliasA", {
        hostedZoneId: props.privateZoneId,
        name: `${props.uiDomainName}.`,
        type: "A",
        aliasTarget: {
          dnsName: this.loadBalancer.loadBalancerDnsName,
          hostedZoneId: this.loadBalancer.loadBalancerCanonicalHostedZoneId,
          evaluateTargetHealth: false,
        },
      });
    }

    new cdk.CfnOutput(this, "AlbDnsName", {
      value: this.loadBalancer.loadBalancerDnsName,
      description: props.privateZoneId
        ? "Internal ALB DNS name (alias record created)"
        : `Internal ALB DNS name: point ${props.uiDomainName} at it (CNAME) in your DNS`,
    });
    new cdk.CfnOutput(this, "WebsiteURL", {
      value: this.siteUrl,
      description: "Website URL (private network only)",
    });
  }

  /**
   * Private IPs of the ENIs of an endpoint COA created, looked up at deploy
   * time. The network stack publishes the ENI ids (one per front door subnet,
   * by construction); the lookup runs again when they change (its physical ID
   * is the ENI IDs).
   */
  private eniIps(
    id: string,
    net: PrivateFrontDoorNetwork,
    service: string,
  ): string[] {
    const count = net.subnetCount;
    const { ssmPrefix, envName } = resolveContext(this.node);
    const joined = ssm.StringParameter.valueForStringParameter(
      this,
      privateVpceEniIdsParameter(ssmPrefix, envName, service),
    );
    const eniIds = cdk.Fn.split(",", joined, count);
    const lookup = new cr.AwsCustomResource(this, `${id}EniIps`, {
      installLatestAwsSdk: false,
      onUpdate: {
        service: "EC2",
        action: "describeNetworkInterfaces",
        parameters: { NetworkInterfaceIds: eniIds },
        physicalResourceId: cr.PhysicalResourceId.of(cdk.Fn.join(",", eniIds)),
        outputPaths: range(count).map(
          (i) => `NetworkInterfaces.${i}.PrivateIpAddress`,
        ),
      },
      policy: cr.AwsCustomResourcePolicy.fromStatements([
        new iam.PolicyStatement({
          actions: ["ec2:DescribeNetworkInterfaces"],
          resources: ["*"], // Describe* takes no resource-level scope.
        }),
      ]),
    });
    return range(count).map((i) =>
      lookup.getResponseField(`NetworkInterfaces.${i}.PrivateIpAddress`),
    );
  }

  /**
   * Private IPs of an imported AgentCore endpoint (option A), one per front
   * door subnet, in subnet order. The customer placed its ENIs, so each front
   * door subnet is checked for one; a missing one fails the deploy with a
   * message naming the subnets (AgentCore is not in every AZ). ENIs in other
   * subnets are ignored. Runs again when the endpoint id or subnets change.
   */
  private importedEndpointIps(
    id: string,
    net: PrivateFrontDoorNetwork,
    vpc: ec2.IVpc,
  ): string[] {
    const subnetIds = vpc.selectSubnets(net.subnets).subnetIds;
    const fn = new lambda.Function(this, `${id}EndpointIpsFn`, {
      runtime: lambda.Runtime.NODEJS_20_X,
      handler: "index.handler",
      code: lambda.Code.fromInline(IMPORTED_ENDPOINT_IPS_CODE),
      timeout: cdk.Duration.seconds(60),
      initialPolicy: [
        new iam.PolicyStatement({
          actions: [
            "ec2:DescribeVpcEndpoints",
            "ec2:DescribeNetworkInterfaces",
          ],
          resources: ["*"], // Describe* takes no resource-level scope.
        }),
      ],
    });
    const provider = new cr.Provider(this, `${id}EndpointIpsProvider`, {
      onEventHandler: fn,
    });
    const ips = new cdk.CustomResource(this, `${id}EndpointIps`, {
      serviceToken: provider.serviceToken,
      properties: { EndpointId: net.agentCoreEndpointId, SubnetIds: subnetIds },
    });
    return subnetIds.map((_, i) => ips.getAttString(`Ip${i}`));
  }

  private ipTargetGroup(
    id: string,
    vpc: ec2.IVpc,
    ips: string[],
  ): elbv2.CfnTargetGroup {
    // L1: the targets are deploy-time IPs, and the L2 adds nothing here.
    return new elbv2.CfnTargetGroup(this, `${id}Tg`, {
      vpcId: vpc.vpcId,
      targetType: "ip",
      protocol: "HTTPS",
      port: 443,
      targets: ips.map((ip) => ({ id: ip, port: 443 })),
      // The endpoints answer "/" with 4xx (no Host match); any answer below 500
      // means the ENI is up.
      healthCheckProtocol: "HTTPS",
      healthCheckPath: "/",
      matcher: { httpCode: "200-499" },
    });
  }

  private rule(
    id: string,
    priority: number,
    pathPatterns: string[],
    tg: elbv2.CfnTargetGroup,
    hostTo: string,
    url?: { regex: string; replace: string },
  ): void {
    new elbv2.CfnListenerRule(this, id, {
      listenerArn: this.listener.listenerArn,
      priority,
      conditions: [
        { field: "path-pattern", pathPatternConfig: { values: pathPatterns } },
      ],
      actions: [{ type: "forward", targetGroupArn: tg.ref }],
      transforms: [
        {
          type: "host-header-rewrite",
          hostHeaderRewriteConfig: {
            rewrites: [{ regex: ".*", replace: hostTo }],
          },
        },
        ...(url
          ? [{ type: "url-rewrite", urlRewriteConfig: { rewrites: [url] } }]
          : []),
      ],
    });
  }
}

function range(n: number): number[] {
  return Array.from({ length: n }, (_, i) => i);
}

/**
 * Handler of the imported-endpoint IP lookup. `pick` is pure (exported for
 * tests): the IP of the endpoint's ENI in each front door subnet, or an error
 * naming the subnets that have none.
 */
export const IMPORTED_ENDPOINT_IPS_CODE = `
const pick = (endpointId, subnetIds, enis) => {
  const bySubnet = new Map((enis || []).map((e) => [e.SubnetId, e.PrivateIpAddress]));
  const missing = subnetIds.filter((s) => !bySubnet.has(s));
  if (missing.length) {
    throw new Error("AgentCore endpoint " + endpointId + " has no network interface in subnet(s) " + missing.join(", ") +
      ". Private mode needs one in each subnet the front door uses (" + subnetIds.join(", ") +
      "): add those subnets to the endpoint, or pin COA to the endpoint's subnets with vpc_subnet_ids.");
  }
  return Object.fromEntries(subnetIds.map((s, i) => ["Ip" + i, bySubnet.get(s)]));
};
exports.pick = pick;
exports.handler = async (event) => {
  if (event.RequestType === "Delete") return { PhysicalResourceId: event.PhysicalResourceId };
  const { EC2Client, DescribeVpcEndpointsCommand, DescribeNetworkInterfacesCommand } = require("@aws-sdk/client-ec2");
  const ec2 = new EC2Client({});
  const { EndpointId, SubnetIds } = event.ResourceProperties;
  const ep = ((await ec2.send(new DescribeVpcEndpointsCommand({ VpcEndpointIds: [EndpointId] }))).VpcEndpoints || [])[0];
  if (!ep) throw new Error("AgentCore endpoint " + EndpointId + " not found");
  const ids = ep.NetworkInterfaceIds || [];
  const enis = ids.length ? (await ec2.send(new DescribeNetworkInterfacesCommand({ NetworkInterfaceIds: ids }))).NetworkInterfaces : [];
  return { PhysicalResourceId: EndpointId + ":" + ids.slice().sort().join(","), Data: pick(EndpointId, SubnetIds, enis) };
};
`;
