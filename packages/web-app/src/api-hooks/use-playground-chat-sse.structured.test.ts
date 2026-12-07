// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * A structured sample prompt sends its EvaluateMetrics call as `structuredRequest`. Like every Playground body,
 * it asks for the compiled query (`options.includeDebugInfo: true`, see buildOptions); serve decides who sees it.
 */
import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, it, expect, vi } from "vitest";
import type { PlaygroundRequest } from "@app-types/playground";
import { usePlaygroundChatSSE } from "./use-playground-chat-sse";

const submit = vi.fn<(request: PlaygroundRequest) => void>();

vi.mock("./use-playground-stream", () => ({
  usePlaygroundStream: () => ({ submit, isStreaming: false, cancel: vi.fn() }),
}));

vi.mock("./use-sessions", () => ({
  useSessions: () => ({
    sessionId: null,
    getSessionId: () => null,
    isRestoring: false,
    showRestoreSpinner: false,
    restoreTimedOut: false,
    dismissRestoreWarning: vi.fn(),
    hasMoreHistory: false,
    isLoadingOlderHistory: false,
    loadOlderHistory: vi.fn(),
    createSession: vi.fn(),
    captureSessionId: vi.fn(),
  }),
}));

const call = {
  entity: "household",
  metrics: ["member_count"],
  segments: [
    {
      segment: "appAffinity",
      params: {
        app: "https://example.test/affinity/id/app/youtube",
        minScore: 0.8,
      },
    },
  ],
};

function renderChat() {
  return renderHook(() =>
    usePlaygroundChatSSE({
      queryEndpoint: "/serve/invocations",
      oidcConfig: { authority: "https://idp.example.test", clientId: "c" },
      namespaceId: "55b0d5f3-72aa-4c02-850f-901ccb2140b0",
    }),
  );
}

describe("structured sample-prompt requests", () => {
  beforeEach(() => submit.mockClear());

  it("sends the structured request, asking for the compiled query like every Playground body", () => {
    const { result } = renderChat();
    act(() =>
      result.current.sendQuery("How many?", "standard", undefined, call),
    );
    expect(submit).toHaveBeenCalledTimes(1);
    const body = submit.mock.calls[0][0];
    expect(body.structuredRequest).toEqual(call);
    expect(body.options).toEqual({
      mode: "standard",
      includeDebugInfo: true,
      explainViolations: true,
    });
    expect(body.query).toBe("How many?");
  });

  it("sends a typed question without a structured request", () => {
    const { result } = renderChat();
    act(() => result.current.sendQuery("How many?", "standard"));
    const body = submit.mock.calls[0][0];
    expect(body).not.toHaveProperty("structuredRequest");
    expect(body.options).toEqual({
      mode: "standard",
      includeDebugInfo: true,
      explainViolations: true,
    });
  });

  it("re-sends the structured request on retry", () => {
    const { result } = renderChat();
    act(() =>
      result.current.sendQuery("How many?", "standard", undefined, call),
    );
    const assistant = result.current.state.messages.find(
      (m) => m.role === "assistant",
    );
    expect(assistant).toBeDefined();
    // The reducer keeps the reply loading until the stream ends; a retry is offered on a finished reply.
    act(() =>
      result.current.retryQuery(
        { ...assistant!, isLoading: false },
        "standard",
      ),
    );
    expect(submit).toHaveBeenCalledTimes(2);
    expect(submit.mock.calls[1][0].structuredRequest).toEqual(call);
    expect(submit.mock.calls[1][0].options).toEqual({
      mode: "standard",
      includeDebugInfo: true,
      explainViolations: true,
    });
  });
});
