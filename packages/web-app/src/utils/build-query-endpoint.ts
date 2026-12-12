// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { agentCoreInvocationsUrl } from "./agentcore-url";

/** Build the AgentCore /invocations URL from runtime ARN + region.
 *
 * AgentCore Runtime exposes a single POST /invocations endpoint. The URL is
 * derived from the runtime ARN (stored in runtime-config.json) plus the
 * deployment region. Returns undefined if the ARN is missing or the region
 * format is invalid (prevents URL injection via tampered config).
 */
export function buildQueryEndpoint(
  ctx:
    | { region: string; serveRuntimeArn?: string; agentcoreBaseUrl?: string }
    | undefined,
): string | undefined {
  if (!ctx?.serveRuntimeArn) return undefined;
  // agentCoreInvocationsUrl validates the region (and, in private mode, the
  // same-origin base path) to prevent URL injection via tampered config.
  return agentCoreInvocationsUrl({
    region: ctx.region,
    runtimeArn: ctx.serveRuntimeArn,
    agentcoreBaseUrl: ctx.agentcoreBaseUrl,
  });
}
