// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * In Japanese, the engine's compiled-query caption reads as one Japanese sentence: the engine, then the noun,
 * which is translated when it is the generic "query".
 */
import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { ChatBubble } from "./ChatBubble";

const engineAnswer = {
  tier: 1,
  confidence: 1,
  synthesizedAnswer: "member_count: 9",
  resultRows: [{ member_count: 9 }],
  engineLabel: "COA EvaluateMetrics",
};

function renderJa(response: object) {
  render(
    <LocaleProvider>
      <ChatBubble
        role="assistant"
        state="success"
        content=""
        timestamp={new Date("2026-10-21T12:00:00Z")}
        response={{ ...engineAnswer, ...response }}
      />
    </LocaleProvider>,
  );
}

describe("ChatBubble engine caption in Japanese", () => {
  beforeEach(() => window.localStorage.setItem("scl.locale", "ja"));
  afterEach(() => window.localStorage.removeItem("scl.locale"));

  it("names a query of unknown language クエリ", async () => {
    renderJa({ queryUsed: "SELECT 1", queryLanguage: "unknown" });
    expect(
      await screen.findByText(
        "COA EvaluateMetrics がコンパイルして実行した クエリ。",
      ),
    ).toBeInTheDocument();
  });

  it("keeps SQL as written", async () => {
    renderJa({ queryUsed: "SELECT COUNT(*) FROM households" });
    expect(
      await screen.findByText(
        "COA EvaluateMetrics がコンパイルして実行した SQL。",
      ),
    ).toBeInTheDocument();
  });
});
