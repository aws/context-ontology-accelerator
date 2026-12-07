// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * A reply to a clarification sends its own query and `answersClarification`,
 * shows the user's words as their turn, and is resent unchanged on retry.
 */
import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ClarificationReply } from "@app-types/playground";

const submit = vi.fn();
const session = { isRestoring: false };
vi.mock("./use-playground-stream", () => ({
  usePlaygroundStream: () => ({ submit, isStreaming: false, cancel: vi.fn() }),
}));
vi.mock("./use-sessions", () => ({
  useSessions: () => ({
    sessionId: "s1",
    getSessionId: () => "s1",
    isRestoring: session.isRestoring,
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

const { usePlaygroundChatSSE } = await import("./use-playground-chat-sse");

function renderChat() {
  return renderHook(() =>
    usePlaygroundChatSSE({
      queryEndpoint: "https://example.test/query",
      oidcConfig: undefined,
      namespaceId: "ns",
    }),
  );
}

const TYPED: ClarificationReply = {
  query: "What was revenue in Q3?",
  answersClarification: { id: "clr_1", text: "the net one" },
  display: "the net one",
};

describe("usePlaygroundChatSSE — clarification replies", () => {
  beforeEach(() => {
    submit.mockReset();
    session.isRestoring = false;
  });

  it("sends the reply's query and answersClarification, and shows the user's words", () => {
    const { result } = renderChat();
    act(() => result.current.sendClarificationReply(TYPED, "standard"));
    expect(submit).toHaveBeenCalledWith(
      expect.objectContaining({
        query: "What was revenue in Q3?",
        options: {
          mode: "standard",
          includeDebugInfo: true,
          explainViolations: true,
          answersClarification: { id: "clr_1", text: "the net one" },
        },
      }),
    );
    expect(result.current.state.messages[0].content).toBe("the net one");
  });

  it("resends the same reply on retry", () => {
    const { result } = renderChat();
    act(() => result.current.sendClarificationReply(TYPED, "standard"));
    const assistant = result.current.state.messages[1];
    submit.mockReset();
    act(() =>
      result.current.retryQuery({ ...assistant, isLoading: false }, "standard"),
    );
    expect(submit).toHaveBeenCalledWith(
      expect.objectContaining({
        query: "What was revenue in Q3?",
        options: expect.objectContaining({
          answersClarification: { id: "clr_1", text: "the net one" },
        }),
      }),
    );
  });

  it("sends a first question without answersClarification", () => {
    const { result } = renderChat();
    act(() => result.current.sendQuery("What was revenue in Q3?", "standard"));
    const sent = submit.mock.calls[0][0];
    expect(sent.query).toBe("What was revenue in Q3?");
    expect(sent.options).not.toHaveProperty("answersClarification");
    expect(result.current.state.messages[0]).not.toHaveProperty("request");
  });

  it("reports whether the reply went out", () => {
    const { result } = renderChat();
    let sent = false;
    act(() => {
      sent = result.current.sendClarificationReply(TYPED, "standard");
    });
    expect(sent).toBe(true);
  });

  it("sends nothing and says so while the session is restoring", () => {
    session.isRestoring = true;
    const { result } = renderChat();
    let sent = true;
    act(() => {
      sent = result.current.sendClarificationReply(TYPED, "standard");
    });
    expect(sent).toBe(false);
    expect(submit).not.toHaveBeenCalled();
    expect(result.current.state.messages).toHaveLength(0);
  });
});
