// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Configuration resolver. Tries env vars first, falls back to SSM.
 */

import { SSMClient, GetParameterCommand } from "@aws-sdk/client-ssm";

export interface ProxyConfig {
  clientId: string;
  issuer: string;
  runtimeArn: string;
  runtimeUrl: string;
  region: string;
  /** Space-delimited OAuth scopes to request (standard scopes plus any the deploy added). */
  scope: string;
}

export async function resolveConfig(): Promise<ProxyConfig> {
  const region = process.env.AWS_REGION || "us-east-1";
  // RESOURCE_PREFIX (default "coa") sets the SSM parameter prefix.
  const resourcePrefix = process.env.RESOURCE_PREFIX || "coa";
  const prefix = process.env.SCL_PREFIX || `/${resourcePrefix}`;

  let clientId = process.env.SCL_CLIENT_ID || "";
  let issuer = process.env.SCL_ISSUER || "";
  let runtimeArn = process.env.SCL_RUNTIME_ARN || "";
  let runtimeUrl = process.env.SCL_RUNTIME_URL || "";
  let scope = process.env.SCL_SCOPE || "";

  if (!clientId || !issuer || (!runtimeArn && !runtimeUrl) || !scope) {
    process.stderr.write("Discovering configuration from SSM...\n");
    const ssm = new SSMClient({ region });

    const getParam = async (name: string): Promise<string> => {
      try {
        const resp = await ssm.send(new GetParameterCommand({ Name: name }));
        return resp.Parameter?.Value || "";
      } catch (err) {
        // Missing param / access-denied / network fault — return empty so the
        // caller can try the next source, but surface why SSM discovery failed
        // (otherwise the final "could not resolve" error hides the real cause).
        process.stderr.write(
          `SSM parameter ${name} unavailable: ${err instanceof Error ? err.message : String(err)}\n`,
        );
        return "";
      }
    };

    if (!clientId) clientId = await getParam(`${prefix}/mcp-client-id`);
    if (!issuer) issuer = await getParam(`${prefix}/issuer`);
    if (!runtimeArn && !runtimeUrl) runtimeArn = await getParam(`${prefix}/mcp/runtime-arn`);
    if (!scope) scope = await getParam(`${prefix}/authentication-scopes`);
  }

  if (!clientId) throw new Error("Could not resolve SCL_CLIENT_ID (set env var or check SSM)");
  if (!issuer) throw new Error("Could not resolve SCL_ISSUER (set env var or check SSM)");
  if (!runtimeArn && !runtimeUrl) throw new Error("Could not resolve runtime ARN (set env var or check SSM)");

  if (!runtimeUrl) {
    runtimeUrl = buildRuntimeUrl(region, runtimeArn, process.env.SCL_AGENTCORE_BASE_URL);
  }

  // SSM is always consulted for the scope above when it's missing (e.g. an
  // older deployment whose auth stack predates the authentication-scopes
  // parameter) — this is the final fallback when SSM has no value either.
  if (!scope) {
    process.stderr.write(
      "No SCL_SCOPE or SSM authentication-scopes; requesting default scopes 'openid email profile'\n",
    );
    scope = "openid email profile";
  }

  return { clientId, issuer, runtimeArn, runtimeUrl, region, scope };
}

/**
 * AgentCore invocations URL for the MCP runtime.
 *
 * `agentcoreBaseUrl` (env `SCL_AGENTCORE_BASE_URL`) is for private deployment
 * mode (#1769): the internal ALB's AgentCore path, e.g.
 * `https://coa.corp.example.com/agentcore`. Without it the public AgentCore
 * host is used. Only `https://` base URLs are accepted.
 */
export function buildRuntimeUrl(region: string, runtimeArn: string, agentcoreBaseUrl?: string): string {
  const path = `/runtimes/${encodeURIComponent(runtimeArn)}/invocations?qualifier=DEFAULT`;
  if (!agentcoreBaseUrl) {
    return `https://bedrock-agentcore.${region}.amazonaws.com${path}`;
  }
  let base: URL;
  try {
    base = new URL(agentcoreBaseUrl);
  } catch {
    throw new Error(`SCL_AGENTCORE_BASE_URL is not a URL: ${agentcoreBaseUrl}`);
  }
  if (base.protocol !== "https:" || base.search || base.hash) {
    throw new Error(`SCL_AGENTCORE_BASE_URL must be an https:// URL with no query: ${agentcoreBaseUrl}`);
  }
  return `${base.origin}${base.pathname.replace(/\/+$/, "")}${path}`;
}
