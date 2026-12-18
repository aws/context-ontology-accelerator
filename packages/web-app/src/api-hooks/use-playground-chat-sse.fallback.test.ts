// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Live `step` events keep serve's plain-language `message`, and a deferred
 * strategy step keeps its `deferred` status, so the live trace reads the same as
 * the finished one.
 */
import { act, renderHook } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";
import type { StreamingEvent } from "@app-types/playground";
import { usePlaygroundChatSSE } from "./use-playground-chat-sse";

const streamOptions: { onEvent?: (event: StreamingEvent) => void } = {};

vi.mock("./use-playground-stream", () => ({
  usePlaygroundStream: (options: {
    onEvent: (event: StreamingEvent) => void;
  }) => {
    streamOptions.onEvent = options.onEvent;
    return { submit: vi.fn(), isStreaming: false, cancel: vi.fn() };
  },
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

const DEFERRAL_MESSAGE =
  "NL→SQL returned 42 rows at confidence 0.15 (below 0.3); kept as a fallback in case no other Tier-2 engine answers.";

describe("live step events", () => {
  it("copy the step message and the deferred status into the live trace", () => {
    const { result } = renderHook(() =>
      usePlaygroundChatSSE({
        queryEndpoint: "/serve/invocations",
        oidcConfig: { authority: "https://idp.example.test", clientId: "c" },
        namespaceId: "55b0d5f3-72aa-4c02-850f-901ccb2140b0",
      }),
    );
    act(() => result.current.sendQuery("How many orders?", "standard"));
    const assistant = result.current.state.messages.find(
      (m) => m.role === "assistant",
    );
    expect(assistant?.requestId).toBeDefined();

    act(() =>
      streamOptions.onEvent?.({
        type: "step",
        requestId: assistant?.requestId ?? "",
        timestamp: "2026-12-03T00:00:00Z",
        payload: {
          stepName: "t2.sql.failed",
          status: "deferred",
          durationMs: 0,
          message: DEFERRAL_MESSAGE,
        },
      }),
    );

    const live = result.current.state.messages.find(
      (m) => m.role === "assistant",
    )?.liveTraceSteps;
    expect(live).toEqual([
      expect.objectContaining({
        step: "t2.sql.failed",
        status: "deferred",
        message: DEFERRAL_MESSAGE,
      }),
    ]);
  });
});
