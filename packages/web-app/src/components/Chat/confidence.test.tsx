// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { ChatMessage } from "@app-types";
import { renderWithAppProviders } from "../../../tests/helpers/render";
import { ChatBubble } from "./ChatBubble/ChatBubble";
import { RationalePanel } from "./RationalePanel/RationalePanel";
import { bubbleResponse } from "../../pages/Playground";
import { confidenceBand } from "./confidence";

/** One Tier 2 answer, as the bubble and the Rationale panel both receive it. */
function answer(score: number): ChatMessage {
  return {
    id: "a1",
    role: "assistant",
    content: "42",
    timestamp: new Date("2026-01-01T00:00:00Z"),
    response: {
      requestId: "r1",
      result: {
        tier: 2,
        confidence: { score, rationale: "" },
        synthesizedAnswer: "42",
        trace: [],
        partial: false,
      },
    },
  } as ChatMessage;
}

function renderBoth(message: ChatMessage) {
  renderWithAppProviders(
    <>
      <div data-testid="bubble">
        <ChatBubble
          role="assistant"
          state="success"
          content="42"
          timestamp={new Date()}
          response={bubbleResponse(message.response!)}
          onRationaleClick={() => undefined}
        />
      </div>
      <div data-testid="panel">
        <RationalePanel message={message} />
      </div>
    </>,
  );
}

afterEach(() => window.localStorage.removeItem("scl.locale"));

describe("an answer's confidence inline and in the Rationale panel", () => {
  it.each([
    ["en", 0.796, "High"],
    ["en", 0.795, "High"],
    ["en", 0.794, "Medium"],
    ["en", 0.496, "Medium"],
    ["en", 0.495, "Medium"],
    ["en", 0.494, "Low"],
    ["en", 1, "High"],
    ["en", 0, "Low"],
    ["en", 1.7, "High"],
    ["en", -0.2, "Low"],
    ["ja", 0.796, "高"],
    ["ja", 0.496, "中"],
    ["ja", 0.3, "低"],
  ] as const)(
    "%s score %s reads %s in both views",
    async (locale, score, band) => {
      window.localStorage.setItem("scl.locale", locale);
      renderBoth(answer(score));
      const bubble = screen.getByTestId("bubble");
      const prefix = locale === "ja" ? "信頼度" : "Confidence";
      expect(
        await within(bubble).findByText(`${prefix}: ${band}`),
      ).toBeInTheDocument();
      expect(bubble).not.toHaveTextContent("%");
      expect(
        within(screen.getByTestId("panel")).getByText(band),
      ).toBeInTheDocument();
    },
  );

  it.each([undefined, Number.NaN])("gives no band for %s", (score) => {
    expect(confidenceBand(score)).toBeNull();
  });
});
