// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** A same-origin path such as `/agentcore`: one leading slash, no host, no query. */
const SAME_ORIGIN_PATH = /^\/(?!\/)[A-Za-z0-9._~\-/]*$/;

/**
 * AgentCore `/invocations` URL for a runtime.
 *
 * Public mode: `https://bedrock-agentcore.<region>.amazonaws.com/...`.
 * Private mode (#1769): `<origin><agentcoreBaseUrl>/...`, where the internal ALB
 * forwards `agentcoreBaseUrl` to AgentCore through the VPC endpoint.
 *
 * Returns undefined when the region or the base path is malformed, so a
 * tampered runtime-config cannot point the browser at another host.
 */
export function agentCoreInvocationsUrl(args: {
  region: string;
  runtimeArn: string;
  agentcoreBaseUrl?: string;
  origin?: string;
}): string | undefined {
  const { region, runtimeArn, agentcoreBaseUrl } = args;
  if (!/^[a-z]{2}-[a-z]+-\d+$/.test(region)) return undefined;
  const path = `/runtimes/${encodeURIComponent(runtimeArn)}/invocations?qualifier=DEFAULT`;
  if (agentcoreBaseUrl === undefined) {
    return `https://bedrock-agentcore.${region}.amazonaws.com${path}`;
  }
  if (!SAME_ORIGIN_PATH.test(agentcoreBaseUrl)) return undefined;
  const origin =
    args.origin ??
    (typeof window !== "undefined" ? window.location.origin : undefined);
  if (!origin) return undefined;
  return `${origin}${agentcoreBaseUrl.replace(/\/+$/, "")}${path}`;
}
