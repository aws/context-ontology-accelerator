// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * An answer from our engine (a structured sample prompt) names the engine and always shows its compiled
 * query, expanded, with a caption that says the engine compiled it (not an LLM).
 */
import { render, screen } from "@testing-library/react";
import { ChatBubble } from "./ChatBubble";

const baseProps = {
  content: "",
  timestamp: new Date("2026-10-21T12:00:00Z"),
};

const engineAnswer = {
  tier: 1,
  confidence: 1,
  synthesizedAnswer: "member_count: 9",
  resultRows: [{ member_count: 9 }],
  engineLabel: "COA EvaluateMetrics",
};

function compiledHeader(): HTMLElement {
  return screen.getByRole("button", { name: /Compiled artifacts/ });
}

describe("ChatBubble engine answers", () => {
  it("shows the engine label", () => {
    render(
      <ChatBubble
        role="assistant"
        state="success"
        {...baseProps}
        response={{ ...engineAnswer, queryUsed: "SELECT 1" }}
      />,
    );
    expect(screen.getByText("COA EvaluateMetrics")).toBeInTheDocument();
  });

  it("expands the compiled SQL and says the engine compiled it", () => {
    render(
      <ChatBubble
        role="assistant"
        state="success"
        {...baseProps}
        response={{
          ...engineAnswer,
          queryUsed: "SELECT COUNT(DISTINCT f.household_id) FROM households f",
        }}
      />,
    );
    expect(compiledHeader()).toHaveAttribute("aria-expanded", "true");
    expect(
      screen.getByText("The SQL COA EvaluateMetrics compiled and ran."),
    ).toBeInTheDocument();
  });

  it("expands the compiled SPARQL without crediting an LLM", () => {
    render(
      <ChatBubble
        role="assistant"
        state="success"
        {...baseProps}
        response={{
          ...engineAnswer,
          sparqlGenerated:
            "SELECT (COUNT(DISTINCT ?member) AS ?count) WHERE { ?member a ?c }",
        }}
      />,
    );
    expect(compiledHeader()).toHaveAttribute("aria-expanded", "true");
    expect(
      screen.getByText("The SPARQL COA EvaluateMetrics compiled and ran."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/the LLM emitted/)).not.toBeInTheDocument();
  });

  it("leaves other answers' compiled artifacts collapsed, as before", () => {
    render(
      <ChatBubble
        role="assistant"
        state="success"
        {...baseProps}
        response={{ tier: 2, confidence: 0.8, queryUsed: "SELECT 1" }}
      />,
    );
    expect(compiledHeader()).toHaveAttribute("aria-expanded", "false");
  });
});

describe("ChatBubble engine qualifiers", () => {
  it("says whether grouped counts overlap", () => {
    render(
      <ChatBubble
        role="assistant"
        state="success"
        {...baseProps}
        response={{
          ...engineAnswer,
          resultRows: [{ "households.dma": "Lakeside", member_count: 2 }],
          qualifiers: { overlap: true },
        }}
      />,
    );
    expect(screen.getByText("Groups overlap: yes")).toBeInTheDocument();
  });

  it("shows the grain and resolved range", () => {
    render(
      <ChatBubble
        role="assistant"
        state="success"
        {...baseProps}
        response={{
          ...engineAnswer,
          qualifiers: {
            overlap: false,
            grain: "month",
            resolvedRange: { start: "2026-01-01", end: "2026-02-01" },
          },
        }}
      />,
    );
    expect(screen.getByText("Groups overlap: no")).toBeInTheDocument();
    expect(screen.getByText("Grain: month")).toBeInTheDocument();
    expect(
      screen.getByText("Range: 2026-01-01 to 2026-02-01"),
    ).toBeInTheDocument();
  });

  it("does not name a language it could not read", () => {
    render(
      <ChatBubble
        role="assistant"
        state="success"
        {...baseProps}
        response={{
          ...engineAnswer,
          queryUsed: "SELECT ?x WHERE { ?x ex:p ?y }",
          queryLanguage: "unknown",
        }}
      />,
    );
    expect(
      screen.getByText("The query COA EvaluateMetrics compiled and ran."),
    ).toBeInTheDocument();
  });
});
