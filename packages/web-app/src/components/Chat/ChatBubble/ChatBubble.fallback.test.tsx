// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, it, expect, vi } from "vitest";
import { ChatBubble } from "./ChatBubble";

/**
 * An answer that did not come from Tier 1 says so in the
 * bubble, with its confidence band and a "Why?" link to the trace, so a fallback does not read as a refusal.
 * A Tier 1 answer is unchanged.
 */
const GENERATED =
  "No saved metric matched this question; this answer comes from a generated query.";
const DOCUMENTS =
  "No saved metric matched this question; this answer comes from related documents.";

function bubble(
  tier: number,
  confidence: number | undefined,
  onRationaleClick?: () => void,
) {
  render(
    <ChatBubble
      role="assistant"
      state="success"
      content="Based on the provided context, I cannot answer this question."
      timestamp={new Date()}
      response={{
        tier,
        confidence,
        synthesizedAnswer:
          "Based on the provided context, I cannot answer this question.",
      }}
      onRationaleClick={onRationaleClick}
    />,
  );
}

describe("ChatBubble, the fallback indicator", () => {
  it.each([2, 2.5])(
    "a Tier %s answer says it comes from a generated query, with its confidence",
    (tier) => {
      bubble(tier, 0.25, vi.fn());
      expect(screen.getByText(GENERATED)).toBeInTheDocument();
      expect(screen.getByText("Confidence: Low")).toBeInTheDocument();
    },
  );

  it("a Tier 3 answer says it comes from related documents, with its confidence", () => {
    bubble(3, 0, vi.fn());
    expect(screen.getByText(DOCUMENTS)).toBeInTheDocument();
    expect(screen.getByText("Confidence: Low")).toBeInTheDocument();
  });

  it("'Why?' opens the rationale at its confidence; 'Show trace' at the trace", async () => {
    const open = vi.fn();
    bubble(3, 0.9, open);
    await userEvent.click(screen.getByRole("button", { name: "Why?" }));
    expect(open).toHaveBeenLastCalledWith("confidence");
    await userEvent.click(screen.getByRole("button", { name: "Show trace" }));
    expect(open).toHaveBeenLastCalledWith("trace");
    expect(open).toHaveBeenCalledTimes(2);
  });

  it("a Tier 1 answer shows no fallback line and no 'Why?'", () => {
    bubble(1, 1, vi.fn());
    expect(screen.queryByText(GENERATED)).not.toBeInTheDocument();
    expect(screen.queryByText(DOCUMENTS)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Why?" }),
    ).not.toBeInTheDocument();
  });

  it("with no trace to open, the line has no 'Why?' link", () => {
    bubble(2, 0.5);
    expect(screen.getByText(GENERATED)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Why?" }),
    ).not.toBeInTheDocument();
  });

  it.each([undefined, Number.NaN, Number.POSITIVE_INFINITY])(
    "an unknown confidence (%s) shows the line but no confidence",
    (confidence) => {
      bubble(3, confidence, vi.fn());
      expect(screen.getByText(DOCUMENTS)).toBeInTheDocument();
      expect(screen.queryByText(/^Confidence/)).not.toBeInTheDocument();
    },
  );

  it.each([
    [1.7, "Confidence: High"],
    [-0.2, "Confidence: Low"],
    [0.996, "Confidence: High"],
    [0.5, "Confidence: Medium"],
  ])(
    "a confidence of %s is clamped to 0-1 before banding: %s",
    (confidence, shown) => {
      bubble(2, confidence, vi.fn());
      expect(screen.getByText(shown)).toBeInTheDocument();
      expect(screen.queryByText(/%/)).not.toBeInTheDocument();
    },
  );

  it("a guardrail-blocked answer is unchanged", () => {
    render(
      <ChatBubble
        role="assistant"
        state="success"
        content="Blocked."
        timestamp={new Date()}
        response={{
          tier: 3,
          confidence: 0,
          guardrailBlocked: true,
          synthesizedAnswer: "Blocked.",
        }}
      />,
    );
    expect(screen.queryByText(DOCUMENTS)).not.toBeInTheDocument();
  });
});
