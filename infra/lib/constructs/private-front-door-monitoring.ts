// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as elbv2 from "aws-cdk-lib/aws-elasticloadbalancingv2";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";

import { resolveContext } from "../context";
import { SCLConstruct } from "./scl-construct";

/** Metric namespace of the private front door probes. */
export const PRIVATE_PROBE_NAMESPACE = "COA/PrivateFrontDoor";

/** Node metadata key that marks the probes, read by the private-mode Aspect. */
export const PRIVATE_PROBE_METADATA = "coa:private-probe";

/** ALB 5XX share (ELB + target) of all requests that raises the alarm, in percent. */
const ALB_MAX_5XX_PERCENT = 5;
/** WAF blocks per 5 minutes that raise the alarm (a spike, not single scans). */
const WAF_MAX_BLOCKED_PER_5MIN = 100;

export interface PrivateFrontDoorMonitoringProps {
  readonly vpc: ec2.IVpc;
  readonly subnets: ec2.SubnetSelection;
  readonly loadBalancer: elbv2.ApplicationLoadBalancer;
  /** ALB security group; the inside probe is let in on 443. */
  readonly albSecurityGroup: ec2.ISecurityGroup;
  /** Target groups by name (web, api, agentcore). */
  readonly targetGroups: Record<string, elbv2.CfnTargetGroup>;
  readonly uiDomainName: string;
  /** WebACL name and metric name when the ALB has a WAF. */
  readonly wafWebAclName?: string;
  /** Public URLs that must stay unreachable from outside the VPC. */
  readonly publicApiHealthUrl: string;
  readonly publicAgentCoreUrl?: string;
}

/**
 * Observability for the private front door (#1769, design §19): alarms on the
 * ALB and its targets, an inside probe (in the VPC, every 5 min) that the app
 * and API answer through the ALB, an outside probe (not in the VPC, every
 * 15 min) that the public URLs and the ALB do NOT answer, and a dashboard.
 *
 * Both probe alarms treat missing data as breaching: a probe that stops
 * running is as bad as one that fails.
 */
export class PrivateFrontDoorMonitoring extends SCLConstruct {
  public readonly alarms: cloudwatch.Alarm[] = [];
  public readonly insideProbe: lambda.Function;
  public readonly outsideProbe: lambda.Function;

  constructor(
    scope: Construct,
    id: string,
    props: PrivateFrontDoorMonitoringProps,
  ) {
    super(scope, id);
    const lb = props.loadBalancer;
    const lbDim = { LoadBalancer: lb.loadBalancerFullName };

    // ── Target health: one alarm per target group ──
    const healthy: cloudwatch.Metric[] = [];
    for (const [name, tg] of Object.entries(props.targetGroups)) {
      const metric = new cloudwatch.Metric({
        namespace: "AWS/ApplicationELB",
        metricName: "HealthyHostCount",
        dimensionsMap: { ...lbDim, TargetGroup: tg.attrTargetGroupFullName },
        statistic: "Minimum",
        period: cdk.Duration.minutes(1),
        label: name,
      });
      healthy.push(metric);
      this.alarms.push(
        metric.createAlarm(this, `${pascal(name)}HealthyHostsAlarm`, {
          alarmName: this.prefixed(`private-alb-${name}-no-healthy-targets`),
          alarmDescription: `No healthy ${name} targets behind the private ALB (stale VPC endpoint IPs or endpoint down). Users see 502/503.`,
          threshold: 1,
          comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
          evaluationPeriods: 2,
          treatMissingData: cloudwatch.TreatMissingData.BREACHING,
        }),
      );
    }

    // ── 5XX share ──
    const alb = (metricName: string) =>
      new cloudwatch.Metric({
        namespace: "AWS/ApplicationELB",
        metricName,
        dimensionsMap: lbDim,
        statistic: "Sum",
        period: cdk.Duration.minutes(5),
      });
    const fiveXxPercent = new cloudwatch.MathExpression({
      expression: "100 * (FILL(elb, 0) + FILL(target, 0)) / requests",
      usingMetrics: {
        elb: alb("HTTPCode_ELB_5XX_Count"),
        target: alb("HTTPCode_Target_5XX_Count"),
        requests: alb("RequestCount"),
      },
      label: "5XX %",
      period: cdk.Duration.minutes(5),
    });
    this.alarms.push(
      fiveXxPercent.createAlarm(this, "Alb5xxAlarm", {
        alarmName: this.prefixed("private-alb-5xx-rate"),
        alarmDescription: `More than ${ALB_MAX_5XX_PERCENT}% of private ALB requests answered 5XX.`,
        threshold: ALB_MAX_5XX_PERCENT,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
        evaluationPeriods: 1,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      }),
    );

    // ── WAF blocks ──
    let wafBlocked: cloudwatch.Metric | undefined;
    if (props.wafWebAclName) {
      wafBlocked = new cloudwatch.Metric({
        namespace: "AWS/WAFV2",
        metricName: "BlockedRequests",
        dimensionsMap: {
          WebACL: props.wafWebAclName,
          Region: cdk.Stack.of(this).region,
          Rule: "ALL",
        },
        statistic: "Sum",
        period: cdk.Duration.minutes(5),
      });
      this.alarms.push(
        wafBlocked.createAlarm(this, "WafBlockedAlarm", {
          alarmName: this.prefixed("private-alb-waf-blocked-spike"),
          alarmDescription:
            "The private ALB's WAF blocked an unusual number of requests; check the WAF logs for real users being blocked.",
          threshold: WAF_MAX_BLOCKED_PER_5MIN,
          comparisonOperator:
            cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
          evaluationPeriods: 1,
          treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
        }),
      );
    }

    // ── Probes ──
    const probeSg = new ec2.SecurityGroup(this, "InsideProbeSG", {
      vpc: props.vpc,
      description: "COA private front door inside probe",
      allowAllOutbound: false,
    });
    probeSg.addEgressRule(
      props.albSecurityGroup,
      ec2.Port.tcp(443),
      "HTTPS to the front door ALB",
    );
    new ec2.CfnSecurityGroupIngress(this, "AlbFromInsideProbe", {
      groupId: props.albSecurityGroup.securityGroupId,
      ipProtocol: "tcp",
      fromPort: 443,
      toPort: 443,
      sourceSecurityGroupId: probeSg.securityGroupId,
      description: "HTTPS from the inside probe",
    });

    const env = resolveContext(this.node).envName;
    this.insideProbe = new lambda.Function(this, "InsideProbe", {
      functionName: this.prefixed("private-inside-probe"),
      runtime: lambda.Runtime.NODEJS_20_X,
      handler: "index.handler",
      code: lambda.Code.fromInline(INSIDE_PROBE_CODE),
      timeout: cdk.Duration.seconds(30),
      vpc: props.vpc,
      vpcSubnets: props.subnets,
      securityGroups: [probeSg],
      logGroup: this.probeLogGroup("InsideProbeLogs"),
      environment: {
        ALB_DNS: lb.loadBalancerDnsName,
        UI_DOMAIN: props.uiDomainName,
        PROBE_ENV: String(env),
      },
    });
    this.insideProbe.node.addMetadata(PRIVATE_PROBE_METADATA, "inside");

    this.outsideProbe = new lambda.Function(this, "OutsideProbe", {
      functionName: this.prefixed("private-outside-probe"),
      runtime: lambda.Runtime.NODEJS_20_X,
      handler: "index.handler",
      code: lambda.Code.fromInline(OUTSIDE_PROBE_CODE),
      timeout: cdk.Duration.seconds(30),
      logGroup: this.probeLogGroup("OutsideProbeLogs"),
      environment: {
        TARGETS: cdk.Fn.join(" ", [
          props.publicApiHealthUrl,
          ...(props.publicAgentCoreUrl ? [props.publicAgentCoreUrl] : []),
          `https://${lb.loadBalancerDnsName}/`,
        ]),
        PROBE_ENV: String(env),
      },
    });
    this.outsideProbe.node.addMetadata(PRIVATE_PROBE_METADATA, "outside");

    new events.Rule(this, "InsideProbeSchedule", {
      schedule: events.Schedule.rate(cdk.Duration.minutes(5)),
      targets: [new targets.LambdaFunction(this.insideProbe)],
    });
    new events.Rule(this, "OutsideProbeSchedule", {
      schedule: events.Schedule.rate(cdk.Duration.minutes(15)),
      targets: [new targets.LambdaFunction(this.outsideProbe)],
    });

    const probeMetric = (metricName: string, minutes: number) =>
      new cloudwatch.Metric({
        namespace: PRIVATE_PROBE_NAMESPACE,
        metricName,
        dimensionsMap: { Env: String(env) },
        statistic: "Maximum",
        period: cdk.Duration.minutes(minutes),
      });
    const insideFailures = probeMetric("InsideProbeFailures", 5);
    const outsideReachable = probeMetric("OutsideProbeReachable", 15);
    this.alarms.push(
      insideFailures.createAlarm(this, "InsideProbeAlarm", {
        alarmName: this.prefixed("private-inside-probe-failing"),
        alarmDescription:
          "The in-VPC probe could not load the app or GET /api/health through the private ALB (or stopped reporting).",
        threshold: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        evaluationPeriods: 2,
        treatMissingData: cloudwatch.TreatMissingData.BREACHING,
      }),
      outsideReachable.createAlarm(this, "OutsideProbeAlarm", {
        alarmName: this.prefixed("private-entry-point-reachable"),
        alarmDescription:
          "SECURITY: a COA entry point answered from outside the VPC (public API URL, public AgentCore URL or the ALB), or the outside probe stopped reporting.",
        threshold: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        evaluationPeriods: 1,
        treatMissingData: cloudwatch.TreatMissingData.BREACHING,
      }),
    );

    // ── Dashboard (design §19.4) ──
    new cloudwatch.Dashboard(this, "Dashboard", {
      dashboardName: this.prefixed("private-front-door"),
      widgets: [
        [
          new cloudwatch.GraphWidget({
            title: "Front door requests",
            left: [
              alb("RequestCount"),
              alb("HTTPCode_ELB_4XX_Count"),
              alb("HTTPCode_ELB_5XX_Count"),
              alb("HTTPCode_Target_5XX_Count"),
            ],
            width: 12,
          }),
          new cloudwatch.GraphWidget({
            title: "Target response time",
            left: ["p50", "p99"].map(
              (statistic) =>
                new cloudwatch.Metric({
                  namespace: "AWS/ApplicationELB",
                  metricName: "TargetResponseTime",
                  dimensionsMap: lbDim,
                  statistic,
                  period: cdk.Duration.minutes(5),
                }),
            ),
            width: 12,
          }),
        ],
        [
          new cloudwatch.GraphWidget({
            title: "Healthy targets",
            left: healthy,
            width: 12,
          }),
          new cloudwatch.GraphWidget({
            title: "Probes",
            left: [insideFailures],
            right: [outsideReachable],
            width: 12,
          }),
        ],
        [
          ...(wafBlocked
            ? [
                new cloudwatch.GraphWidget({
                  title: "WAF blocked",
                  left: [wafBlocked],
                  width: 12,
                }),
              ]
            : []),
          new cloudwatch.AlarmStatusWidget({
            title: "Private front door alarms",
            alarms: this.alarms,
            width: 12,
          }),
        ],
      ],
    });
  }

  private probeLogGroup(id: string): logs.LogGroup {
    return new logs.LogGroup(this, id, {
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
  }
}

function pascal(s: string): string {
  return s.charAt(0).toUpperCase() + s.slice(1);
}

/** Sent by both probes. Node sends no User-Agent by default, and the WAF's
 * common rule set blocks requests without one (NoUserAgent_HEADER). */
export const PROBE_USER_AGENT = "coa-private-front-door-probe/1";

// Probe code is inline (no bundling) and uses only Node's https module. Metrics
// are written as CloudWatch embedded metric format log lines, so the probes
// need no PutMetricData permission.
const EMF_HELPER = `
const UA = "${PROBE_USER_AGENT}";
const emit = (name, value) => console.log(JSON.stringify({
  _aws: { Timestamp: Date.now(), CloudWatchMetrics: [{ Namespace: "${PRIVATE_PROBE_NAMESPACE}", Dimensions: [["Env"]], Metrics: [{ Name: name, Unit: "Count" }] }] },
  Env: process.env.PROBE_ENV, [name]: value,
}));
`;

/**
 * Inside probe: GET `/`, a deep link and `/api/health` through the ALB by its
 * DNS name, with SNI and Host set to the UI domain. TLS is not verified: the
 * certificate is often from the customer's private CA, and the probe sends no
 * credentials; it checks routing and health, not trust.
 */
const INSIDE_PROBE_CODE = `
const https = require("https");
${EMF_HELPER}
const get = (path) => new Promise((resolve) => {
  const req = https.request({
    host: process.env.ALB_DNS, servername: process.env.UI_DOMAIN, path, method: "GET",
    headers: { Host: process.env.UI_DOMAIN, "User-Agent": UA }, rejectUnauthorized: false, timeout: 10000,
  }, (res) => {
    let body = "";
    res.on("data", (c) => { if (body.length < 4096) body += c; });
    res.on("end", () => resolve({ status: res.statusCode, body }));
  });
  req.on("timeout", () => req.destroy(new Error("timeout")));
  req.on("error", (e) => resolve({ status: 0, body: String(e) }));
  req.end();
});
exports.handler = async () => {
  const checks = [
    ["/", (r) => r.status === 200 && /<html/i.test(r.body)],
    ["/namespaces/probe", (r) => r.status === 200 && /<html/i.test(r.body)],
    ["/api/health", (r) => r.status === 200 && /"ok"/.test(r.body)],
  ];
  let failures = 0;
  for (const [path, ok] of checks) {
    const r = await get(path);
    const pass = ok(r);
    if (!pass) failures++;
    console.log(JSON.stringify({ probe: "inside", path, status: r.status, pass }));
  }
  emit("InsideProbeFailures", failures);
  return { failures };
};
`;

/**
 * Outside probe: from outside the VPC each target must be unreachable or
 * refuse with 401/403. Only "nothing answered" errors (no DNS, refused, timed
 * out, no route) count as closed. Anything else, a TLS or certificate error
 * included, means a server answered and counts as open; TLS is not verified
 * so a private-CA or self-signed certificate on an exposed ALB still answers.
 */
const OUTSIDE_PROBE_CODE = `
const https = require("https");
${EMF_HELPER}
const probe = (url) => new Promise((resolve) => {
  const req = https.request(url, { method: url.includes("/invocations") ? "POST" : "GET", headers: { "User-Agent": UA }, timeout: 5000, rejectUnauthorized: false }, (res) => {
    res.resume();
    resolve({ status: res.statusCode });
  });
  req.on("timeout", () => req.destroy(Object.assign(new Error("timeout"), { code: "ETIMEDOUT" })));
  req.on("error", (e) => resolve({ status: 0, error: String(e), code: e.code }));
  req.end();
});
// Errors that mean no server answered. Any other error (TLS, reset after
// connect, ...) means something is listening.
const CLOSED = new Set(["ENOTFOUND", "EAI_AGAIN", "ECONNREFUSED", "ETIMEDOUT", "EHOSTUNREACH", "ENETUNREACH"]);
const isOpen = (r) => r.status === 0 ? !CLOSED.has(r.code) : !(r.status === 401 || r.status === 403);
exports.isOpen = isOpen;
exports.handler = async () => {
  let reachable = 0;
  for (const url of (process.env.TARGETS || "").split(" ").filter(Boolean)) {
    const r = await probe(url);
    const open = isOpen(r);
    if (open) reachable++;
    console.log(JSON.stringify({ probe: "outside", url, status: r.status, error: r.error, open }));
  }
  emit("OutsideProbeReachable", reachable);
  return { reachable };
};
`;
