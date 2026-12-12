// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { agentCoreInvocationsUrl } from "./agentcore-url";
import { buildMcpEndpoint } from "./build-mcp-endpoint";
import { buildQueryEndpoint } from "./build-query-endpoint";

const ARN = "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/cm-abc";
const PATH = `/runtimes/${encodeURIComponent(ARN)}/invocations?qualifier=DEFAULT`;
const ORIGIN = "https://coa.corp.example.com";

describe("agentCoreInvocationsUrl", () => {
  it("uses the public AgentCore host without a base path", () => {
    expect(
      agentCoreInvocationsUrl({ region: "us-east-1", runtimeArn: ARN }),
    ).toBe(`https://bedrock-agentcore.us-east-1.amazonaws.com${PATH}`);
  });

  it("uses the page origin and base path in private mode (#1769)", () => {
    expect(
      agentCoreInvocationsUrl({
        region: "us-east-1",
        runtimeArn: ARN,
        agentcoreBaseUrl: "/agentcore",
        origin: ORIGIN,
      }),
    ).toBe(`${ORIGIN}/agentcore${PATH}`);
  });

  it("drops a trailing slash on the base path", () => {
    expect(
      agentCoreInvocationsUrl({
        region: "us-east-1",
        runtimeArn: ARN,
        agentcoreBaseUrl: "/agentcore/",
        origin: ORIGIN,
      }),
    ).toBe(`${ORIGIN}/agentcore${PATH}`);
  });

  it("defaults the origin to the page's own", () => {
    expect(
      agentCoreInvocationsUrl({
        region: "us-east-1",
        runtimeArn: ARN,
        agentcoreBaseUrl: "/agentcore",
      }),
    ).toBe(`${window.location.origin}/agentcore${PATH}`);
  });

  it.each([
    "https://evil.example.com/agentcore",
    "//evil.example.com/agentcore",
    "agentcore",
    "/agentcore?x=1",
    "/agent core",
  ])("rejects a base path that is not same-origin: %s", (agentcoreBaseUrl) => {
    expect(
      agentCoreInvocationsUrl({
        region: "us-east-1",
        runtimeArn: ARN,
        agentcoreBaseUrl,
        origin: ORIGIN,
      }),
    ).toBeUndefined();
  });

  it("rejects a malformed region in both modes", () => {
    for (const agentcoreBaseUrl of [undefined, "/agentcore"]) {
      expect(
        agentCoreInvocationsUrl({
          region: "evil.example.com/",
          runtimeArn: ARN,
          agentcoreBaseUrl,
          origin: ORIGIN,
        }),
      ).toBeUndefined();
    }
  });
});

describe("query and MCP endpoints in private mode", () => {
  const ctx = { region: "us-east-1", agentcoreBaseUrl: "/agentcore" };

  it("routes the query endpoint through the front door", () => {
    expect(buildQueryEndpoint({ ...ctx, serveRuntimeArn: ARN })).toBe(
      `${window.location.origin}/agentcore${PATH}`,
    );
  });

  it("routes the MCP endpoint through the front door", () => {
    expect(buildMcpEndpoint({ ...ctx, mcpRuntimeArn: ARN })).toBe(
      `${window.location.origin}/agentcore${PATH}`,
    );
  });
});
