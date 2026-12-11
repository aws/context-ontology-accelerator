// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, it, expect } from "vitest";
import type { ChatMessage, QueryResult } from "@app-types";
import { RationalePanel } from "./RationalePanel";

const DEFERRAL =
  "NL→SQL returned 42 rows at confidence 0.15 (below 0.3); kept as a fallback in case no other Tier-2 engine answers.";
const DROP =
  "Tier 2 (NL→SQL) found 42 rows, but its confidence (0.15) is below the 0.3 threshold, so they were not used. The answer came from Tier 3.";

function message(result: Partial<QueryResult>): ChatMessage {
  return {
    id: "msg-fallback",
    role: "assistant",
    content: "From the documents…",
    timestamp: new Date("2026-12-03T00:00:00Z"),
    response: {
      requestId: "req-fallback",
      result: {
        tier: 3,
        confidence: { score: 0.7, rationale: "" },
        partial: false,
        // As a caller who cannot see the schema gets it: no step detail.
        trace: [
          { step: "t2.sql.generate", status: "success", durationMs: 5 },
          {
            step: "t2.sql.failed",
            status: "deferred",
            durationMs: 0,
            message: DEFERRAL,
          },
          {
            step: "t2.dropped",
            status: "skipped",
            durationMs: 0,
            message: DROP,
          },
          { step: "t3.synthesize", status: "success", durationMs: 9 },
        ],
        ...result,
      },
    },
  };
}

function renderPanel(m: ChatMessage) {
  return render(
    <MemoryRouter>
      <RationalePanel message={m} />
    </MemoryRouter>,
  );
}

describe("RationalePanel: Tier-2 fallback", () => {
  it("shows a banner from droppedResult and the completed drop message", () => {
    renderPanel(
      message({
        fallback: true,
        fallbackReason: "tier2_low_confidence",
        droppedResult: {
          tier: 2,
          strategy: "nl_to_sql",
          confidence: 0.15,
          threshold: 0.3,
          rowCount: 42,
          truncated: false,
        },
      }),
    );
    const banner = screen.getByTestId("rationale-fallback-banner");
    expect(banner).toHaveTextContent(
      "Tier 2 result not used: 42 rows at confidence 0.15, below the 0.3 threshold",
    );
    expect(banner).toHaveTextContent("The answer came from Tier 3.");
  });

  it("says the rows were capped when droppedResult is truncated", () => {
    renderPanel(
      message({
        fallback: true,
        droppedResult: {
          confidence: 0.1,
          threshold: 0.3,
          rowCount: 1000,
          truncated: true,
        },
      }),
    );
    expect(screen.getByTestId("rationale-fallback-banner")).toHaveTextContent(
      "Tier 2 result not used: 1,000 rows (capped) at confidence 0.1, below the 0.3 threshold",
    );
  });

  it("shows no banner when nothing was dropped", () => {
    renderPanel(message({}));
    expect(
      screen.queryByTestId("rationale-fallback-banner"),
    ).not.toBeInTheDocument();
  });

  it("labels the deferred and dropped steps and shows their messages without detail", () => {
    renderPanel(message({ fallback: true }));
    expect(
      screen.getByText("NL→SQL result kept as fallback"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("NL→SQL strategy failed"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("Tier 2 result not used (low confidence)"),
    ).toBeInTheDocument();
    expect(screen.getByText(DEFERRAL)).toBeInTheDocument();
    // The drop message is in the step list as well as in the banner.
    expect(screen.getAllByText(DROP).length).toBe(2);
  });

  it("keeps the dropped step visible when Tier 2 is split by strategy", () => {
    renderPanel(
      message({
        trace: [
          { step: "t2.sql.generate", status: "success", durationMs: 5 },
          { step: "t2.vkg.translate", status: "success", durationMs: 5 },
          {
            step: "t2.dropped",
            status: "skipped",
            durationMs: 0,
            message: DROP,
          },
        ],
      }),
    );
    expect(
      screen.getByText("Tier 2 result not used (low confidence)"),
    ).toBeInTheDocument();
  });
});
