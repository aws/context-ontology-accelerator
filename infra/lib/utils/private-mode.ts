// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import { Node } from "constructs";
import {
  CTX_AGENTCORE_VPC_ENDPOINT_ID,
  CTX_DEPLOYMENT_MODE,
  CTX_INGRESS_CIDRS,
  CTX_PRIVATE_WAF,
  CTX_PRIVATE_ZONE_ID,
} from "../constants";

/**
 * How COA's entry points are exposed (#1769, #626).
 *
 * - `public` (default): today's deployment — CloudFront web app, REGIONAL API,
 *   public AgentCore URL. Nothing changes.
 * - `private`: no public entry point. One internal ALB on a customer domain is
 *   the only front door; API Gateway and AgentCore accept calls only through
 *   COA's VPC endpoints. Being built in stages; until the front door lands,
 *   the web stack refuses private mode.
 */
export type DeploymentMode = "public" | "private";

export const DEPLOYMENT_MODES: readonly DeploymentMode[] = [
  "public",
  "private",
];

/** Settings that only apply in private mode. */
export interface PrivateModeConfig {
  /** Customer domain for the internal ALB, e.g. `coa.acme.internal` (context `ui_domain`). */
  readonly uiDomainName: string;
  /** ACM certificate for {@link uiDomainName}, in the deploy region (context `ui_cert_arn`). */
  readonly uiCertificateArn: string;
  /** CIDRs allowed to reach the internal ALB on 443 (context `ingress_cidrs`). */
  readonly ingressCidrs: readonly string[];
  /** Optional private hosted zone for the ALB record (context `private_zone_id`). */
  readonly privateZoneId?: string;
  /** REGIONAL WAF on the ALB (context `private_waf`, default on). */
  readonly wafEnabled: boolean;
}

const ENV_HINT: Record<string, string> = {
  [CTX_DEPLOYMENT_MODE]: "SCL_DEPLOYMENT_MODE",
  [CTX_INGRESS_CIDRS]: "SCL_INGRESS_CIDRS",
  [CTX_PRIVATE_ZONE_ID]: "SCL_PRIVATE_ZONE_ID",
  [CTX_PRIVATE_WAF]: "SCL_PRIVATE_WAF",
  [CTX_AGENTCORE_VPC_ENDPOINT_ID]: "SCL_AGENTCORE_VPC_ENDPOINT_ID",
  ui_domain: "SCL_UI_DOMAIN",
  ui_cert_arn: "SCL_UI_CERT_ARN",
};

/** `context `<key>` (env SCL_...)`, for error messages. */
export function contextHint(key: string): string {
  const env = ENV_HINT[key];
  return env ? `context \`${key}\` (env ${env})` : `context \`${key}\``;
}

function ctxString(node: Node, key: string): string | undefined {
  const raw = node.tryGetContext(key) as unknown;
  if (raw === undefined || raw === null) return undefined;
  const s = String(raw).trim();
  return s ? s : undefined;
}

/**
 * Read `deployment_mode`. Unset means `public`, so existing deployments are
 * unaffected. Any other value fails the synth rather than silently falling back.
 */
export function resolveDeploymentMode(node: Node): DeploymentMode {
  const raw = ctxString(node, CTX_DEPLOYMENT_MODE);
  if (raw === undefined) return "public";
  const mode = raw.toLowerCase();
  if ((DEPLOYMENT_MODES as readonly string[]).includes(mode)) {
    return mode as DeploymentMode;
  }
  throw new Error(
    `${contextHint(CTX_DEPLOYMENT_MODE)} must be one of ${DEPLOYMENT_MODES.join(", ")}, got "${raw}"`,
  );
}

const IPV4_CIDR = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\/(\d{1,2})$/;
const IPV6_CIDR = /^([0-9a-fA-F:]+)\/(\d{1,3})$/;

/** True for a syntactically valid IPv4 or IPv6 CIDR. */
export function isCidr(value: string): boolean {
  const v4 = IPV4_CIDR.exec(value);
  if (v4) {
    const octets = v4.slice(1, 5).map(Number);
    const prefix = Number(v4[5]);
    return (
      octets.every((o) => o >= 0 && o <= 255) && prefix >= 0 && prefix <= 32
    );
  }
  const v6 = IPV6_CIDR.exec(value);
  if (v6) {
    const prefix = Number(v6[2]);
    const groups = v6[1].split("::");
    return (
      groups.length <= 2 && v6[1].includes(":") && prefix >= 0 && prefix <= 128
    );
  }
  return false;
}

/** True for a CIDR that admits every address (`0.0.0.0/0`, `::/0`, or any `/0`). */
export function isOpenCidr(value: string): boolean {
  return /\/0$/.test(value.trim());
}

function parseIngressCidrs(node: Node): string[] {
  const raw = ctxString(node, CTX_INGRESS_CIDRS);
  if (raw === undefined) {
    throw new Error(
      `Private mode requires ${contextHint(CTX_INGRESS_CIDRS)}: the CIDRs allowed to reach COA, e.g. "10.20.0.0/16,10.30.0.0/16".`,
    );
  }
  const cidrs = raw
    .split(",")
    .map((c) => c.trim())
    .filter(Boolean);
  if (cidrs.length === 0) {
    throw new Error(
      `Private mode requires at least one CIDR in ${contextHint(CTX_INGRESS_CIDRS)}.`,
    );
  }
  for (const c of cidrs) {
    if (!isCidr(c)) {
      throw new Error(
        `${contextHint(CTX_INGRESS_CIDRS)} has an invalid CIDR: "${c}".`,
      );
    }
    if (isOpenCidr(c)) {
      throw new Error(
        `${contextHint(CTX_INGRESS_CIDRS)} must not include "${c}": private mode admits only the customer's own ranges.`,
      );
    }
  }
  return cidrs;
}

function parseWaf(node: Node): boolean {
  const raw = ctxString(node, CTX_PRIVATE_WAF);
  if (raw === undefined) return true;
  const v = raw.toLowerCase();
  if (["on", "true", "1", "yes"].includes(v)) return true;
  if (["off", "false", "0", "no"].includes(v)) return false;
  throw new Error(
    `${contextHint(CTX_PRIVATE_WAF)} must be on or off, got "${raw}".`,
  );
}

/**
 * Region of an ACM certificate ARN, or undefined when the ARN is a token or
 * not an ACM ARN (the caller then skips the region check).
 */
export function certificateRegion(arn: string): string | undefined {
  if (cdk.Token.isUnresolved(arn)) return undefined;
  const m = /^arn:aws[a-zA-Z-]*:acm:([a-z0-9-]+):\d{12}:certificate\/.+$/.exec(
    arn,
  );
  return m ? m[1] : undefined;
}

/**
 * Read and validate the private-mode settings. Call only when
 * {@link resolveDeploymentMode} returned `private`.
 *
 * Fails the synth if the domain or certificate is missing, the certificate is
 * in another region than the deployment, or the ingress CIDRs are missing,
 * invalid or open to the internet (design §8).
 *
 * @param deployRegion the region the app deploys to; the ALB certificate must
 *   live there. Pass undefined to skip the check (credentialless synth).
 */
export function resolvePrivateModeConfig(
  node: Node,
  deployRegion: string | undefined,
): PrivateModeConfig {
  const uiDomainName = ctxString(node, "ui_domain");
  if (!uiDomainName) {
    throw new Error(
      `Private mode requires ${contextHint("ui_domain")}: the customer's private name for COA, e.g. coa.acme.internal.`,
    );
  }
  const uiCertificateArn = ctxString(node, "ui_cert_arn");
  if (!uiCertificateArn) {
    throw new Error(
      `Private mode requires ${contextHint("ui_cert_arn")}: an ACM certificate for ${uiDomainName} in the deploy region.`,
    );
  }
  const certRegion = certificateRegion(uiCertificateArn);
  if (deployRegion && certRegion && certRegion !== deployRegion) {
    throw new Error(
      `${contextHint("ui_cert_arn")} is in ${certRegion}, but private mode needs it in the deploy region ${deployRegion} (the internal ALB uses it; CloudFront is not used).`,
    );
  }
  const privateZoneId = ctxString(node, CTX_PRIVATE_ZONE_ID);
  return {
    uiDomainName,
    uiCertificateArn,
    ingressCidrs: parseIngressCidrs(node),
    ...(privateZoneId && { privateZoneId }),
    wafEnabled: parseWaf(node),
  };
}
