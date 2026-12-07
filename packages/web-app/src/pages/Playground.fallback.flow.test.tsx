// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";
import { playgroundReducer } from "@api-hooks/playground-reducer";
import type { PlaygroundResponse } from "@app-types/playground";
import {
  ChatBubble,
  FALLBACK_TEXT,
} from "@components/Chat/ChatBubble/ChatBubble";
import { bubbleResponse } from "./Playground";

/**
 * The whole path: a raw server answer goes through the real reducer (normalizeResponse),
 * the Playground's own mapping and the bubble. Per-file tests missed the zero the normalizer added upstream.
 */
function bubbleFor(rawResult: Record<string, unknown>) {
  const state = playgroundReducer(
    {
      messages: [
        {
          id: "a1",
          role: "assistant",
          content: "",
          timestamp: new Date(),
          isLoading: true,
          requestId: "r1",
        },
      ],
    },
    {
      type: "DONE",
      requestId: "r1",
      response: { result: rawResult } as unknown as PlaygroundResponse,
    },
  );
  const msg = state.messages[0];
  render(
    <ChatBubble
      role="assistant"
      state="success"
      content={msg.content}
      timestamp={msg.timestamp}
      response={bubbleResponse(msg.response!)}
      onRationaleClick={vi.fn()}
    />,
  );
}

describe("a Tier 3 answer from the server to the bubble (end to end)", () => {
  const answer = {
    tier: 3,
    synthesizedAnswer: "From related documents.",
    trace: [],
    partial: false,
  };

  it("with no confidence, shows the fallback line and no 'Confidence' text", () => {
    bubbleFor(answer);
    expect(
      screen.getByText(FALLBACK_TEXT.relatedDocuments),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Confidence/)).not.toBeInTheDocument();
  });

  it("with a real 0.42, shows the Low band, not a percent", () => {
    bubbleFor({
      ...answer,
      confidence: { score: 0.42, rationale: "Agentic synthesis" },
    });
    expect(screen.getByText("Confidence: Low")).toBeInTheDocument();
  });
});
