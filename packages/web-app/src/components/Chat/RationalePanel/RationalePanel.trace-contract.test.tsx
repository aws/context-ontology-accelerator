// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// The console renders the trace serve really returns. The fixture is written by serve's
// test_j1_check3_trace.py from the real graph Tier 1 route, so a change on either side fails one of the two tests.

import React from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import contract from "@test-fixtures/tier1-graph-answer-trace.json";
import { normalizeResponse } from "@api-hooks/normalize-response";
import type { ChatMessage } from "@app-types";
import { RationalePanel } from "./RationalePanel";
import { ChatBubble } from "../ChatBubble/ChatBubble";
import { bubbleResponse } from "@pages/Playground";

// The orchestrator's source-composition gating step, recorded before Tier 1 runs (orchestrator.py ROUTING_SELECT).
const GATING = {
  step: "routing.select",
  status: "success",
  durationMs: 0,
  detail: {
    gating: "source_composition",
    hasStructuredSource: true,
    hasUnstructuredSource: false,
    skipped: ["tier3"],
  },
};

const normalized = normalizeResponse({
  requestId: "req-trace-contract",
  result: { ...contract.result, trace: [GATING, ...contract.result.trace] },
});

describe("the serve -> console trace contract", () => {
  it("normalizes the serve answer, keeping its SPARQL, principal and both Tier 1 steps", () => {
    expect(normalized).not.toBeNull();
    expect(normalized?.result.sparqlGenerated).toBe(
      contract.result.sparqlGenerated,
    );
    expect(normalized?.result.metadata?.principal).toBe("alice@example.com");
    expect(normalized?.result.trace.map((s) => s.step)).toEqual([
      "routing.select",
      "t1.graph_match",
      "t1.evaluate",
    ]);
  });

  it("the Why? panel shows Graph Match -> EvaluateMetrics with the metric, its parameters and the principal, and no Tier 3", () => {
    const message: ChatMessage = {
      id: "msg-trace-contract",
      role: "assistant",
      content: contract.result.synthesizedAnswer ?? "",
      timestamp: new Date("2026-10-23T02:00:00Z"),
      response: normalized ?? undefined,
    };
    render(
      <MemoryRouter>
        <RationalePanel message={message} />
      </MemoryRouter>,
    );
    expect(screen.queryByText(/Tier 3/)).not.toBeInTheDocument();
    expect(screen.getByText("Route intent")).toBeInTheDocument();
    expect(screen.getByText("Match graph segments")).toBeInTheDocument();
    expect(screen.getByText("COA EvaluateMetrics")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Matched appAffinity (app = youtube, minScore = 0.8) on household, counting members.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "COA EvaluateMetrics answered ok (1 execution) as alice@example.com.",
      ),
    ).toBeInTheDocument();
    expect(screen.getAllByText("alice@example.com").length).toBeGreaterThan(0);
  });

  it("the bubble, fed as the Playground feeds it (bubbleResponse), shows the executed SPARQL under Compiled artifacts", async () => {
    render(
      <ChatBubble
        role="assistant"
        state="success"
        content={contract.result.synthesizedAnswer ?? ""}
        timestamp={new Date("2026-10-23T02:00:00Z")}
        response={normalized ? bubbleResponse(normalized) : undefined}
      />,
    );
    await userEvent.click(screen.getByText("Compiled artifacts"));
    expect(
      screen.getAllByText(
        (_, el) => el?.textContent === contract.result.sparqlGenerated,
      ).length,
    ).toBeGreaterThan(0);
  });
});

// A cascade answer after a Tier-2 gate drop, as serve returns it to a caller
// who cannot see the schema: step `detail` and the dropped query are withheld,
// `message` and `droppedResult`'s counts are kept. The texts are the ones serve's
// test_wi1774_tier2_drop_visibility.py asserts (tier2/strategy.py
// deferral_message, orchestrator.py _record_tier2_drop plus the answer source).
const FALLBACK_ANSWER = {
  requestId: "req-trace-contract-fallback",
  result: {
    tier: 3,
    confidence: { score: 0.7, rationale: "Grounded in two documents" },
    synthesizedAnswer: "Orders grew in the last quarter.",
    partial: false,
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
    trace: [
      { step: "t2.sql.generate", status: "success", durationMs: 12 },
      {
        step: "t2.sql.failed",
        status: "deferred",
        durationMs: 0,
        message:
          "NL→SQL returned 42 rows at confidence 0.15 (below 0.3); kept as a fallback in case no other Tier-2 engine answers.",
      },
      {
        step: "t2.dropped",
        status: "skipped",
        durationMs: 0,
        message:
          "Tier 2 (NL→SQL) found 42 rows, but its confidence (0.15) is below the 0.3 threshold, so they were not used. The answer came from Tier 3.",
      },
      { step: "t3.synthesize", status: "success", durationMs: 30 },
    ],
  },
};

describe("the serve -> console Tier-2 fallback contract", () => {
  const fallback = normalizeResponse(FALLBACK_ANSWER);

  it("normalizes the drop fields and keeps each step's message", () => {
    expect(fallback?.result.fallback).toBe(true);
    expect(fallback?.result.fallbackReason).toBe("tier2_low_confidence");
    expect(fallback?.result.droppedResult).toEqual(
      FALLBACK_ANSWER.result.droppedResult,
    );
    expect(fallback?.result.trace.map((s) => s.message)).toEqual(
      FALLBACK_ANSWER.result.trace.map((s) => s.message),
    );
  });

  it("the Why? panel shows the banner, the deferral as kept and the drop step, without step detail", () => {
    const message: ChatMessage = {
      id: "msg-trace-contract-fallback",
      role: "assistant",
      content: FALLBACK_ANSWER.result.synthesizedAnswer,
      timestamp: new Date("2026-12-03T00:00:00Z"),
      response: fallback ?? undefined,
    };
    render(
      <MemoryRouter>
        <RationalePanel message={message} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("rationale-fallback-banner")).toHaveTextContent(
      "Tier 2 result not used: 42 rows at confidence 0.15, below the 0.3 threshold",
    );
    expect(
      screen.getByText("NL→SQL result kept as fallback"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Tier 2 result not used (low confidence)"),
    ).toBeInTheDocument();
    expect(
      screen.getAllByText(/The answer came from Tier 3\.$/).length,
    ).toBeGreaterThan(0);
  });
});
