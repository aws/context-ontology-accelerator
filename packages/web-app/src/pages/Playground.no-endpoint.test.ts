// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import * as playground from "./Playground";

/**
 * With no query endpoint the page showed a developer
 * instruction ("Add serveRuntimeArn to runtime-config.json.") and still let the user ask.
 */
const { playgroundNotice, canAskPlayground } = playground as unknown as {
  playgroundNotice: (queryEndpoint: string | undefined) => string | undefined;
  canAskPlayground: (s: {
    queryEndpoint: string | undefined;
    namespaceId: string | undefined;
    isRestoring: boolean;
    isStreaming: boolean;
  }) => boolean;
};

describe("Playground without a query endpoint", () => {
  it("tells the user in product terms, with no configuration instruction", () => {
    const notice = playgroundNotice(undefined);
    expect(notice).toBeTruthy();
    expect(notice).not.toMatch(/serveRuntimeArn|runtime-config/);
    expect(
      playgroundNotice("https://bedrock-agentcore.us-west-2.amazonaws.com/x"),
    ).toBeUndefined();
  });

  it("does not let the user ask until there is an endpoint", () => {
    const base = { namespaceId: "ns", isRestoring: false, isStreaming: false };
    expect(canAskPlayground({ ...base, queryEndpoint: undefined })).toBe(false);
    expect(
      canAskPlayground({ ...base, queryEndpoint: "/serve/invocations" }),
    ).toBe(true);
    expect(
      canAskPlayground({
        ...base,
        queryEndpoint: "/x",
        namespaceId: undefined,
      }),
    ).toBe(false);
    expect(
      canAskPlayground({ ...base, queryEndpoint: "/x", isStreaming: true }),
    ).toBe(false);
  });
});
