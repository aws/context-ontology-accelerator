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
