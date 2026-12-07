// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// A Tier 1 graph answer's "Why?" shows Graph Match -> EvaluateMetrics with the metric and its
// parameters, the principal, and no Tier 3 section (source gating's "Route intent" folds into Tier 1).

import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { RationalePanel } from "./RationalePanel";
import type { ChatMessage } from "@app-types";

const CALL = {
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

const message: ChatMessage = {
  id: "msg-t1-graph",
  role: "assistant",
  content: "9 households",
  timestamp: new Date("2026-10-23T01:00:00Z"),
  response: {
    requestId: "req-t1-graph",
    result: {
      tier: 1,
      confidence: {
        score: 1.0,
        rationale: "Deterministic: COA EvaluateMetrics",
      },
      synthesizedAnswer: "9 households",
      trace: [
        {
          step: "routing.select",
          status: "success",
          durationMs: 0,
          detail: { gating: "source_composition", skipped: ["tier2", "tier3"] },
        },
        {
          step: "t1.graph_match",
          status: "success",
          durationMs: 4,
          detail: {
            call: CALL,
            spans: ["YouTube affinity above 0.8"],
            segments: ["appAffinity"],
          },
        },
        {
          step: "t1.evaluate",
          status: "success",
          durationMs: 220,
          detail: {
            engineStatus: "ok",
            answerExecutions: 1,
            principal: "alice@example.com",
          },
        },
      ],
      partial: false,
      metadata: { namespace: "affinity-demo", principal: "alice@example.com" },
    },
  },
};

function renderPanel() {
  return render(
    <MemoryRouter>
      <RationalePanel message={message} />
    </MemoryRouter>,
  );
}

describe("RationalePanel, a Tier 1 graph answer", () => {
  it("shows no Tier 3 section, and source gating's Route intent sits under Tier 1", () => {
    renderPanel();
    expect(screen.queryByText(/Tier 3/)).not.toBeInTheDocument();
    expect(screen.getAllByText(/Tier 1/).length).toBeGreaterThan(0);
    expect(screen.getByText("Route intent")).toBeInTheDocument();
  });

  it.each([
    [
      "names the matched graph metric, each parameter and the entity",
      "Matched appAffinity (app = youtube, minScore = 0.8) on household, counting members.",
    ],
    [
      "says EvaluateMetrics answered, how many executions, and as whom",
      "COA EvaluateMetrics answered ok (1 execution) as alice@example.com.",
    ],
  ] as const)("%s", (_title, actual) => {
    renderPanel();
    expect(screen.getByText(actual)).toBeInTheDocument();
  });

  it("shows the principal", () => {
    renderPanel();
    expect(screen.getAllByText("alice@example.com").length).toBeGreaterThan(0);
  });
});
