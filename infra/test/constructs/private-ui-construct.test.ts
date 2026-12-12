// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as fs from "fs";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";

import {
  IMPORTED_ENDPOINT_IPS_CODE,
  PRIVATE_ALB_IDLE_TIMEOUT_S,
  PRIVATE_RULE_PRIORITY,
  PRIVATE_WEB_ASSET_PATHS,
} from "../../lib/constructs/private-ui-construct";

/** ALB path-pattern semantics: `*` is any characters, `?` is one. */
function albPathRegex(pattern: string): RegExp {
  const body = pattern
    .split("")
    .map((c) =>
      c === "*"
        ? ".*"
        : c === "?"
          ? "."
          : c.replace(/[.+^${}()|[\]\\]/g, "\\$&"),
    )
    .join("");
  return new RegExp(`^${body}$`);
}
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { WebStack } from "../../lib/stacks/foundation/web-stack";
import { PrivateModeConfig } from "../../lib/utils/private-mode";

// The private front door (#1769, MR4), built the way bin/app.ts builds it.

const ENV = { account: "123456789012", region: "us-east-1" };

const CONFIG: PrivateModeConfig = {
  uiDomainName: "coa.internal.example.com",
  uiCertificateArn:
    "arn:aws:acm:us-east-1:123456789012:certificate/00000000-0000-0000-0000-000000000000",
  ingressCidrs: ["10.20.0.0/16"],
  wafEnabled: true,
};

function build(
  config: Partial<PrivateModeConfig> = {},
  context: Record<string, string> = {},
  webProps: { contentSecurityPolicy?: string; isCognitoMode?: boolean } = {},
): Template {
  const app = new cdk.App({ context });
  const privateMode = { ...CONFIG, ...config };
  const network = new NetworkStack(app, "Network", { env: ENV, privateMode });
  const web = new WebStack(app, "Web", {
    env: ENV,
    isCognitoMode: webProps.isCognitoMode ?? true,
    deploymentMode: "private",
    apiEndpoint: "https://abc123.execute-api.us-east-1.amazonaws.com/prod/",
    apiRestApiId: "abc123",
    apiStageName: "prod",
    ...(webProps.contentSecurityPolicy && {
      contentSecurityPolicy: webProps.contentSecurityPolicy,
    }),
    privateFrontDoor: {
      config: privateMode,
      network: network.privateFrontDoor!,
      vpc: network.vpc,
    },
  });
  return Template.fromStack(web);
}

function attrs(props: any): Record<string, unknown> {
  return Object.fromEntries(
    (props.LoadBalancerAttributes ?? props.ListenerAttributes).map((a: any) => [
      a.Key,
      a.Value,
    ]),
  );
}

describe("PrivateUIConstruct (#1769)", () => {
  let template: Template;
  beforeAll(() => {
    template = build();
  });

  it("has no CloudFront and no API CORS patches", () => {
    template.resourceCountIs("AWS::CloudFront::Distribution", 0);
    const json = JSON.stringify(template.toJSON());
    expect(json).not.toContain("UpdateApiCors");
    expect(json).not.toContain("RedeployApi");
  });

  it("creates one internal ALB with the agreed idle timeout", () => {
    template.resourceCountIs("AWS::ElasticLoadBalancingV2::LoadBalancer", 1);
    const lb = Object.values(
      template.findResources("AWS::ElasticLoadBalancingV2::LoadBalancer"),
    )[0] as any;
    expect(lb.Properties.Scheme).toBe("internal");
    const a = attrs(lb.Properties);
    expect(a["idle_timeout.timeout_seconds"]).toBe(
      String(PRIVATE_ALB_IDLE_TIMEOUT_S),
    );
    expect(PRIVATE_ALB_IDLE_TIMEOUT_S).toBe(900);
    expect(a["routing.http.drop_invalid_header_fields.enabled"]).toBe("true");
    // No XFF override: ALB has append/preserve/remove only; append is the default.
    expect(a["routing.http.xff_header_processing.mode"]).toBeUndefined();
    expect(a["access_logs.s3.enabled"]).toBe("true");
  });

  it("lets ELB log delivery write the access logs", () => {
    template.hasResourceProperties("AWS::S3::BucketPolicy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Sid: "AlbAccessLogDelivery",
            Principal: {
              Service: "logdelivery.elasticloadbalancing.amazonaws.com",
            },
            Action: "s3:PutObject",
          }),
        ]),
      },
    });
  });

  it("serves HTTPS only, TLS 1.3 policy, 404 by default, with security headers", () => {
    template.resourceCountIs("AWS::ElasticLoadBalancingV2::Listener", 1);
    const listener = Object.values(
      template.findResources("AWS::ElasticLoadBalancingV2::Listener"),
    )[0] as any;
    const p = listener.Properties;
    expect(p.Protocol).toBe("HTTPS");
    expect(p.Port).toBe(443);
    expect(p.SslPolicy).toBe("ELBSecurityPolicy-TLS13-1-2-Res-2021-06");
    expect(p.Certificates).toEqual([
      { CertificateArn: CONFIG.uiCertificateArn },
    ]);
    expect(p.DefaultActions[0].FixedResponseConfig.StatusCode).toBe("404");
    const a = attrs(p);
    expect(
      a["routing.http.response.strict_transport_security.header_value"],
    ).toMatch(/max-age=63072000/);
    expect(a["routing.http.response.x_content_type_options.header_value"]).toBe(
      "nosniff",
    );
    expect(a["routing.http.response.x_frame_options.header_value"]).toBe(
      "DENY",
    );
    expect(
      a["routing.http.response.content_security_policy.header_value"],
    ).toBeDefined();
  });

  it("routes /agentcore, /api and the web app with host and URL rewrites", () => {
    const rules = Object.values(
      template.findResources("AWS::ElasticLoadBalancingV2::ListenerRule"),
    ).map((r: any) => r.Properties);
    expect(rules).toHaveLength(4);
    const byPriority = Object.fromEntries(rules.map((r) => [r.Priority, r]));
    const check = (
      priority: number,
      path: string,
      host: RegExp,
      regex: string,
      replace: string,
    ) => {
      const r = byPriority[priority];
      expect(r.Conditions[0].PathPatternConfig.Values).toEqual([path]);
      const hostRewrite = r.Transforms.find(
        (t: any) => t.Type === "host-header-rewrite",
      );
      const urlRewrite = r.Transforms.find(
        (t: any) => t.Type === "url-rewrite",
      );
      expect(
        JSON.stringify(hostRewrite.HostHeaderRewriteConfig.Rewrites[0].Replace),
      ).toMatch(host);
      expect(urlRewrite.UrlRewriteConfig.Rewrites[0]).toEqual({
        Regex: regex,
        Replace: replace,
      });
    };
    check(
      PRIVATE_RULE_PRIORITY.agentCore,
      "/agentcore/*",
      /bedrock-agentcore\.us-east-1\.amazonaws\.com/,
      "^/agentcore(/.*)$",
      "$1",
    );
    check(
      PRIVATE_RULE_PRIORITY.api,
      "/api/*",
      /abc123\.execute-api\.us-east-1\.amazonaws\.com/,
      "^/api/(.*)$",
      "/prod/$1",
    );
    check(
      PRIVATE_RULE_PRIORITY.web,
      "/*",
      /\.s3\.us-east-1\.amazonaws\.com/,
      "^.*$",
      "/index.html",
    );
    // Static files go to the bucket as they are, before the SPA fallback.
    const assets = byPriority[PRIVATE_RULE_PRIORITY.webAssets];
    expect(assets.Conditions[0].PathPatternConfig.Values).toEqual(
      PRIVATE_WEB_ASSET_PATHS,
    );
    expect(assets.Transforms.map((t: any) => t.Type)).toEqual([
      "host-header-rewrite",
    ]);
    expect(PRIVATE_RULE_PRIORITY.webAssets).toBeLessThan(
      PRIVATE_RULE_PRIORITY.web,
    );
  });

  it("serves an app route with a dot (e.g. a table name) as index.html", () => {
    const asset = PRIVATE_WEB_ASSET_PATHS.map(albPathRegex);
    for (const route of ["/tables/orders.v2", "/namespaces/a.b/c", "/x.html"]) {
      expect({ route, file: asset.some((r) => r.test(route)) }).toEqual({
        route,
        file: false,
      });
    }
  });

  it("serves every file of the web-app build as a file", () => {
    const pub = path.join(
      __dirname,
      "..",
      "..",
      "..",
      "packages",
      "web-app",
      "public",
    );
    const files = [
      "/assets/index-abc123.js",
      "/runtime-config.json",
      ...fs
        .readdirSync(pub)
        .map((f) =>
          fs.statSync(path.join(pub, f)).isDirectory() ? `/${f}/x` : `/${f}`,
        ),
    ];
    const asset = PRIVATE_WEB_ASSET_PATHS.map(albPathRegex);
    for (const file of files) {
      expect({ file, served: asset.some((r) => r.test(file)) }).toEqual({
        file,
        served: true,
      });
    }
  });

  it("targets the endpoint ENI IPs over HTTPS with a 200-499 health check", () => {
    const tgs = Object.values(
      template.findResources("AWS::ElasticLoadBalancingV2::TargetGroup"),
    ).map((r: any) => r.Properties);
    expect(tgs).toHaveLength(3);
    for (const tg of tgs) {
      expect(tg).toMatchObject({
        TargetType: "ip",
        Protocol: "HTTPS",
        Port: 443,
        HealthCheckProtocol: "HTTPS",
        HealthCheckPath: "/",
        Matcher: { HttpCode: "200-499" },
      });
      expect(tg.Targets).toHaveLength(2); // one ENI per AZ, two AZs
    }
  });

  it("looks up ENI IPs with describe-only permissions", () => {
    const crs = template.findResources("Custom::AWS");
    const lookups = Object.values(crs).filter((r: any) =>
      JSON.stringify(r.Properties).includes("describeNetworkInterfaces"),
    );
    expect(lookups).toHaveLength(3);
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({ Action: "ec2:DescribeNetworkInterfaces" }),
        ]),
      },
    });
  });

  it("keeps the web bucket private, readable only via COA's S3 endpoint", () => {
    template.hasResourceProperties("AWS::S3::Bucket", {
      BucketName: Match.anyValue(),
      PublicAccessBlockConfiguration: {
        BlockPublicAcls: true,
        BlockPublicPolicy: true,
        IgnorePublicAcls: true,
        RestrictPublicBuckets: true,
      },
    });
    template.hasResourceProperties("AWS::S3::BucketPolicy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Sid: "ReadViaCoaS3Endpoint",
            Action: "s3:GetObject",
            Condition: { StringEquals: { "aws:SourceVpce": Match.anyValue() } },
          }),
        ]),
      },
    });
  });

  it("uploads the web app with no-store caching", () => {
    template.hasResourceProperties("Custom::CDKBucketDeployment", {
      SystemMetadata: { "cache-control": "no-store" },
    });
  });

  it("adds a REGIONAL WAF to the ALB by default", () => {
    template.hasResourceProperties("AWS::WAFv2::WebACL", {
      Scope: "REGIONAL",
    });
    // AgentCore query and MCP bodies can exceed the rule set's 8 KB limit.
    const acl = Object.values(
      template.findResources("AWS::WAFv2::WebACL"),
    )[0] as any;
    const common = (acl.Properties.Rules as any[]).find(
      (r) => r.Name === "AWS-AWSManagedRulesCommonRuleSet",
    );
    expect(
      common.Statement.ManagedRuleGroupStatement.ExcludedRules.map(
        (r: any) => r.Name,
      ),
    ).toEqual(
      expect.arrayContaining([
        "SizeRestrictions_QUERYSTRING",
        "SizeRestrictions_BODY",
      ]),
    );
    template.resourceCountIs("AWS::WAFv2::WebACLAssociation", 1);
  });

  it("skips the WAF when private_waf is off", () => {
    const t = build({ wafEnabled: false });
    t.resourceCountIs("AWS::WAFv2::WebACL", 0);
    t.resourceCountIs("AWS::WAFv2::WebACLAssociation", 0);
  });

  it("adds a DNS alias only with a private zone", () => {
    template.resourceCountIs("AWS::Route53::RecordSet", 0);
    const t = build({ privateZoneId: "Z0123456789ABCDEFGHIJ" });
    t.hasResourceProperties("AWS::Route53::RecordSet", {
      HostedZoneId: "Z0123456789ABCDEFGHIJ",
      Name: "coa.internal.example.com.",
      Type: "A",
    });
  });

  it("points Cognito callbacks at the ALB origin", () => {
    const json = JSON.stringify(template.toJSON());
    expect(json).toContain("https://coa.internal.example.com/authenticate/");
  });

  it("writes runtime-config with the API behind the ALB", () => {
    const app = new cdk.App();
    const network = new NetworkStack(app, "Network", {
      env: ENV,
      privateMode: CONFIG,
    });
    new WebStack(app, "Web", {
      env: ENV,
      isCognitoMode: true,
      deploymentMode: "private",
      apiEndpoint: "https://abc123.execute-api.us-east-1.amazonaws.com/prod/",
      apiRestApiId: "abc123",
      apiStageName: "prod",
      privateFrontDoor: {
        config: CONFIG,
        network: network.privateFrontDoor!,
        vpc: network.vpc,
      },
    });
    const dir = app.synth().directory;
    const configs = fs
      .readdirSync(dir)
      .map((d) => path.join(dir, d, "runtime-config.json"))
      .filter((f) => fs.existsSync(f))
      .map((f) => fs.readFileSync(f, "utf8"));
    expect(configs).toHaveLength(1);
    expect(configs[0]).toContain(
      '"apiEndpoint":"https://coa.internal.example.com/api/"',
    );
    expect(configs[0]).not.toContain("execute-api");
    expect(configs[0]).toContain('"agentcoreBaseUrl":"/agentcore"');
  });

  it("allows the API and AgentCore through 'self' in the CSP", () => {
    const listener = Object.values(
      template.findResources("AWS::ElasticLoadBalancingV2::Listener"),
    )[0] as any;
    const csp = JSON.stringify(
      attrs(listener.Properties)[
        "routing.http.response.content_security_policy.header_value"
      ],
    );
    expect(csp).toContain("connect-src 'self'");
    expect(csp).not.toContain("execute-api");
    expect(csp).not.toContain("bedrock-agentcore");
    expect(csp).not.toMatch(/connect-src[^;]* https: /);
  });

  it("rejects a CSP override longer than the ALB allows", () => {
    expect(() =>
      build({}, {}, { contentSecurityPolicy: "a".repeat(1025) }),
    ).toThrow(/content_security_policy is 1025 bytes/);
  });

  it("looks up an imported AgentCore endpoint's IP in each front door subnet", () => {
    const app = new cdk.App({
      context: {
        vpc_id: "vpc-0abc123",
        aoss_vpc_endpoint_id: "vpce-0abc123def4567890",
        agentcore_vpc_endpoint_id: "vpce-0123456789abcdef0",
      },
    });
    const network = new NetworkStack(app, "Network", {
      env: ENV,
      privateMode: CONFIG,
    });
    const web = new WebStack(app, "Web", {
      env: ENV,
      isCognitoMode: true,
      deploymentMode: "private",
      apiRestApiId: "abc123",
      apiStageName: "prod",
      privateFrontDoor: {
        config: CONFIG,
        network: network.privateFrontDoor!,
        vpc: network.vpc,
      },
    });
    const t = Template.fromStack(web);
    const lookups = Object.values(
      t.findResources("AWS::CloudFormation::CustomResource"),
    )
      .map((r: any) => r.Properties)
      .filter((p: any) => p.EndpointId === "vpce-0123456789abcdef0");
    expect(lookups).toHaveLength(1);
    expect(lookups[0].SubnetIds).toHaveLength(2);
    t.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: [
              "ec2:DescribeVpcEndpoints",
              "ec2:DescribeNetworkInterfaces",
            ],
          }),
        ]),
      },
    });
  });

  describe("imported endpoint IP lookup handler", () => {
    const mod: { exports: any } = { exports: {} };
    new Function("module", "exports", "require", IMPORTED_ENDPOINT_IPS_CODE)(
      mod,
      mod.exports,
      () => ({}),
    );
    const { pick } = mod.exports;
    const enis = [
      { SubnetId: "subnet-a", PrivateIpAddress: "10.0.1.5" },
      { SubnetId: "subnet-b", PrivateIpAddress: "10.0.2.5" },
      { SubnetId: "subnet-z", PrivateIpAddress: "10.0.9.5" },
    ];

    it("returns one IP per front door subnet, in order, ignoring others", () => {
      expect(pick("vpce-1", ["subnet-b", "subnet-a"], enis)).toEqual({
        Ip0: "10.0.2.5",
        Ip1: "10.0.1.5",
      });
    });

    it("fails with the subnets that have no endpoint interface", () => {
      expect(() => pick("vpce-1", ["subnet-a", "subnet-c"], enis)).toThrow(
        /vpce-1 has no network interface in subnet\(s\) subnet-c/,
      );
    });
  });

  describe("monitoring (design §19)", () => {
    it("alarms when any target group has no healthy targets", () => {
      const alarms = Object.values(
        template.findResources("AWS::CloudWatch::Alarm"),
      ).filter((a: any) =>
        JSON.stringify(a.Properties).includes("HealthyHostCount"),
      );
      expect(alarms).toHaveLength(3);
      for (const a of alarms as any[]) {
        expect(a.Properties.TreatMissingData).toBe("breaching");
      }
    });

    it("alarms on ALB 5XX share, WAF blocks and both probes", () => {
      for (const suffix of [
        "private-alb-5xx-rate",
        "private-alb-waf-blocked-spike",
        "private-inside-probe-failing",
        "private-entry-point-reachable",
      ]) {
        template.hasResourceProperties("AWS::CloudWatch::Alarm", {
          AlarmName: Match.stringLikeRegexp(`${suffix}$`),
        });
      }
    });

    it("runs the inside probe in the VPC and the outside probe outside it", () => {
      const fns = template.findResources("AWS::Lambda::Function");
      const byName = (n: string) =>
        (Object.values(fns) as any[]).find((f) =>
          String(f.Properties.FunctionName).endsWith(n),
        );
      const inside = byName("private-inside-probe");
      const outside = byName("private-outside-probe");
      expect(inside.Properties.VpcConfig).toBeDefined();
      expect(outside.Properties.VpcConfig).toBeUndefined();
      expect(JSON.stringify(outside.Properties.Environment)).toContain(
        "execute-api",
      );
      template.resourceCountIs("AWS::Events::Rule", 2);
    });

    it("sends a User-Agent from both probes (the WAF blocks requests without one)", () => {
      const fns = template.findResources("AWS::Lambda::Function");
      const probes = (Object.values(fns) as any[]).filter((f) =>
        /private-(inside|outside)-probe$/.test(
          String(f.Properties.FunctionName),
        ),
      );
      expect(probes).toHaveLength(2);
      for (const f of probes) {
        const code = JSON.stringify(f.Properties.Code.ZipFile);
        expect(code).toContain('\\"User-Agent\\": UA');
      }
    });

    it("outside probe: only no-answer errors count as closed", () => {
      const fns = template.findResources("AWS::Lambda::Function");
      const outside = (Object.values(fns) as any[]).find((f) =>
        String(f.Properties.FunctionName).endsWith("private-outside-probe"),
      );
      const code = outside.Properties.Code.ZipFile;
      expect(typeof code).toBe("string");
      const mod: { exports: any } = { exports: {} };
      new Function("module", "exports", "require", code)(
        mod,
        mod.exports,
        require,
      );
      const { isOpen } = mod.exports;
      for (const c of [
        "ENOTFOUND",
        "ECONNREFUSED",
        "ETIMEDOUT",
        "EHOSTUNREACH",
      ]) {
        expect(isOpen({ status: 0, code: c })).toBe(false);
      }
      // A TLS or certificate error means a server answered.
      expect(isOpen({ status: 0, code: "DEPTH_ZERO_SELF_SIGNED_CERT" })).toBe(
        true,
      );
      expect(isOpen({ status: 0, code: "ECONNRESET" })).toBe(true);
      expect(isOpen({ status: 403 })).toBe(false);
      expect(isOpen({ status: 401 })).toBe(false);
      expect(isOpen({ status: 200 })).toBe(true);
      expect(isOpen({ status: 404 })).toBe(true);
      // Public API URL and the ALB (the AgentCore URL is added with serve).
      const targets = JSON.stringify(outside.Properties.Environment);
      expect(targets).toContain(
        "https://abc123.execute-api.us-east-1.amazonaws.com/prod/health",
      );
      expect(targets).toMatch(/PrivateUIAlb[0-9A-F]+","DNSName/);
    });

    it("lets only the inside probe in on 443, beyond the ingress CIDRs", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroupIngress", {
        FromPort: 443,
        ToPort: 443,
        Description: "HTTPS from the inside probe",
      });
    });

    it("logs WAF to aws-waf-logs-* with the Authorization header redacted", () => {
      template.hasResourceProperties("AWS::Logs::LogGroup", {
        LogGroupName: Match.stringLikeRegexp("^aws-waf-logs-"),
      });
      template.hasResourceProperties("AWS::WAFv2::LoggingConfiguration", {
        RedactedFields: [{ SingleHeader: { Name: "authorization" } }],
      });
    });

    it("builds the private-front-door dashboard", () => {
      template.hasResourceProperties("AWS::CloudWatch::Dashboard", {
        DashboardName: Match.stringLikeRegexp("private-front-door$"),
      });
    });

    it("skips the WAF alarm and logging without a WAF", () => {
      const t = build({ wafEnabled: false });
      t.resourceCountIs("AWS::WAFv2::LoggingConfiguration", 0);
      expect(JSON.stringify(t.toJSON())).not.toContain("waf-blocked-spike");
    });
  });
});
