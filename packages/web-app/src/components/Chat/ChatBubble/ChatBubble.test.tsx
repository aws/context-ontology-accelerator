// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { render, screen } from "@testing-library/react";
import { ChatBubble, ResultTable } from "./ChatBubble";

describe("ChatBubble", () => {
  const baseProps = {
    content: "Hello world",
    timestamp: new Date("2026-01-01T12:00:00Z"),
  };

  describe("user messages", () => {
    it("renders user content as plain text", () => {
      render(<ChatBubble role="user" state="success" {...baseProps} />);
      expect(screen.getByText("Hello world")).toBeInTheDocument();
    });
  });

  describe("assistant messages - loading state", () => {
    it("renders LiveSteps with 'Resolving query' when no steps", () => {
      render(<ChatBubble role="assistant" state="loading" {...baseProps} />);
      expect(screen.getByText("Resolving query")).toBeInTheDocument();
    });

    it("renders 'Resolving query' with current step label when steps are provided", () => {
      render(
        <ChatBubble
          role="assistant"
          state="loading"
          {...baseProps}
          liveTraceSteps={[
            { step: "t1.metric_match", status: "success", durationMs: 42 },
          ]}
        />,
      );
      expect(
        screen.getByText("Resolving query · Searching metric catalog"),
      ).toBeInTheDocument();
    });

    it("shows the last step label when multiple steps provided", () => {
      render(
        <ChatBubble
          role="assistant"
          state="loading"
          {...baseProps}
          liveTraceSteps={[
            { step: "t1.metric_match", status: "miss", durationMs: 10 },
            { step: "t3.vector_search", status: "active", durationMs: 0 },
          ]}
        />,
      );
      expect(
        screen.getByText("Resolving query · Searching knowledge base"),
      ).toBeInTheDocument();
    });
  });

  describe("assistant messages - error state", () => {
    it("renders error message with StatusIndicator", () => {
      render(
        <ChatBubble
          role="assistant"
          state="error"
          {...baseProps}
          errorMessage="Connection failed"
        />,
      );
      expect(screen.getByText("Connection failed")).toBeInTheDocument();
    });

    it("falls back to content when no errorMessage provided", () => {
      render(
        <ChatBubble
          role="assistant"
          state="error"
          content="Fallback error"
          timestamp={baseProps.timestamp}
        />,
      );
      expect(screen.getByText("Fallback error")).toBeInTheDocument();
    });
  });

  describe("assistant messages - guardrail blocked state", () => {
    const guardrailResponse = {
      tier: 0,
      confidence: 0,
      rationale: "Prompt injection detected",
      synthesizedAnswer:
        "Blocked by Guardrails. Event logged for red-team review.",
      guardrailBlocked: true,
    };

    it("renders guardrail blocked message with warning indicator", () => {
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={guardrailResponse}
        />,
      );
      expect(
        screen.getByText(guardrailResponse.synthesizedAnswer),
      ).toBeInTheDocument();
    });

    it("renders the blocked answer through Markdown (headings/lists/code) rather than raw text", () => {
      const markdownAnswer =
        "## Analysis\n\n- point one\n- point two\n\nSee `columnDenylist` for details.";
      const { container } = render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={{ ...guardrailResponse, synthesizedAnswer: markdownAnswer }}
        />,
      );
      // Markdown is parsed into real elements, not raw "##"/"-"/"`" text.
      expect(container.querySelector("h2")?.textContent).toBe("Analysis");
      expect(container.querySelectorAll("ul > li").length).toBe(2);
      expect(container.querySelector("code")?.textContent).toBe(
        "columnDenylist",
      );
      // The literal Markdown syntax must NOT appear as visible text.
      expect(container.textContent).not.toContain("## Analysis");
    });
  });

  describe("assistant messages - success state", () => {
    const response = {
      tier: 3,
      confidence: 0.95,
      rationale: "Resolved via ontology",
      synthesizedAnswer: "The loss ratio is 71.3%",
      latencyMs: 120,
    };

    it("renders synthesized answer via Markdown", () => {
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={response}
        />,
      );
      expect(screen.getByText("The loss ratio is 71.3%")).toBeInTheDocument();
    });

    it("renders the SHACL denial explanation under the answer when present", () => {
      const explainResponse = {
        ...response,
        synthesizedAnswer: "1 claim flagged: C004",
        trace: [
          {
            step: "shacl_validate",
            status: "success",
            durationMs: 8,
            detail: {
              violationCount: 2,
              shaclExplanation: {
                explanation:
                  "Claim C004 was flagged because the $15,000 amount exceeds the $8,000 coverage limit.",
                violation_summary:
                  "C004 exceeds net coverage limit (ClaimsFlatC004Shape).",
              },
            },
          },
        ],
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={explainResponse}
        />,
      );
      expect(
        screen.getByText("Why this result was flagged"),
      ).toBeInTheDocument();
      expect(
        screen.getByText(
          "Claim C004 was flagged because the $15,000 amount exceeds the $8,000 coverage limit.",
        ),
      ).toBeInTheDocument();
      // The technical "Validation details" panel is a developer diagnostic,
      // default OFF (VITE_SHACL_DEV_TRACE unset) — it must NOT render for an
      // end user, so neither the panel header nor the internal summary appears.
      expect(screen.queryByText("Validation details")).not.toBeInTheDocument();
      expect(
        screen.queryByText(
          "C004 exceeds net coverage limit (ClaimsFlatC004Shape).",
        ),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByText(
          /Technical summary of the rules that flagged this result/i,
        ),
      ).not.toBeInTheDocument();
    });

    it("renders the technical Validation details panel when VITE_SHACL_DEV_TRACE=true", () => {
      vi.stubEnv("VITE_SHACL_DEV_TRACE", "true");
      const explainResponse = {
        ...response,
        synthesizedAnswer: "1 claim flagged: C004",
        trace: [
          {
            step: "shacl_validate",
            status: "success",
            durationMs: 8,
            detail: {
              violationCount: 2,
              shaclExplanation: {
                explanation:
                  "Claim C004 was flagged because the $15,000 amount exceeds the $8,000 coverage limit.",
                violation_summary:
                  "C004 exceeds net coverage limit (ClaimsFlatC004Shape).",
              },
            },
          },
        ],
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={explainResponse}
        />,
      );
      // plain-language explanation still present (always on)
      expect(
        screen.getByText("Why this result was flagged"),
      ).toBeInTheDocument();
      // with the dev flag on, the technical panel + its internal summary render
      expect(screen.getByText("Validation details")).toBeInTheDocument();
      expect(
        screen.getByText(
          "C004 exceeds net coverage limit (ClaimsFlatC004Shape).",
        ),
      ).toBeInTheDocument();
      expect(
        screen.getByText(
          /Technical summary of the rules that flagged this result/i,
        ),
      ).toBeInTheDocument();
      vi.unstubAllEnvs();
    });

    it("renders the answer-faithfulness caveat when the gate reports a contradiction", () => {
      const contradictory = {
        ...response,
        synthesizedAnswer: "Request TR-1002 is approved and may proceed.",
        trace: [
          {
            step: "shacl_validate",
            status: "success",
            durationMs: 8,
            detail: {
              violationCount: 5,
              source: "tier3-graph",
              answerFaithfulness: {
                verdict: "contradictory",
                rationale:
                  "Answer indicates approval for entity that failed SHACL validation: req-TR-1002-bad.",
                contradictingEntities: ["req-TR-1002-bad"],
              },
            },
          },
        ],
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={contradictory}
        />,
      );
      expect(
        screen.getByText("This answer may not be trustworthy"),
      ).toBeInTheDocument();
      // names the specific contradicting entity so the reviewer knows what to check
      expect(screen.getByText(/req-TR-1002-bad/)).toBeInTheDocument();
      // Vocabulary guardrail: the CUSTOMER-FACING trust banner must say
      // "rule", never leak the internal term "SHACL". (The gated
      // "Internal developer view" drill-down may still say SHACL — it's labeled
      // not-for-customers — so scope this assertion to the trust Alert body.)
      expect(
        screen.getByText(/rule\s+validation found blocking violations/i),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(/but SHACL validation found blocking/i),
      ).not.toBeInTheDocument();
    });

    it("does not render the faithfulness caveat when the verdict is consistent", () => {
      const consistent = {
        ...response,
        synthesizedAnswer: "Request TR-1002 is declined.",
        trace: [
          {
            step: "shacl_validate",
            status: "success",
            durationMs: 8,
            detail: {
              violationCount: 5,
              source: "tier3-graph",
              answerFaithfulness: { verdict: "consistent" },
            },
          },
        ],
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={consistent}
        />,
      );
      expect(
        screen.queryByText("This answer may not be trustworthy"),
      ).not.toBeInTheDocument();
    });

    it("does not render the explanation panel when shaclExplanation is absent", () => {
      const noExplain = {
        ...response,
        trace: [
          {
            step: "shacl_validate",
            status: "success",
            durationMs: 8,
            detail: { violationCount: 0 },
          },
        ],
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={noExplain}
        />,
      );
      expect(
        screen.queryByText("Why this result was flagged"),
      ).not.toBeInTheDocument();
    });

    it("renders table when resultRows are present", () => {
      const tableResponse = {
        ...response,
        synthesizedAnswer: "47 open claims",
        resultRows: [
          { claim_id: "CL-44201", status: "Open", amount: "$14,200" },
          { claim_id: "CL-44318", status: "Open", amount: "$6,800" },
        ],
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={tableResponse}
        />,
      );
      expect(screen.getByText("CL-44201")).toBeInTheDocument();
      expect(screen.getByText("$14,200")).toBeInTheDocument();
    });

    it("renders suppressed rows count", () => {
      const suppressedResponse = {
        ...response,
        synthesizedAnswer: "47 open claims",
        suppressedRows: 14333,
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={suppressedResponse}
        />,
      );
      expect(
        screen.getByText(/14,333 suppressed by SQL Firewall/),
      ).toBeInTheDocument();
    });

    it("renders 'Show trace' button when onRationaleClick is provided", () => {
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={response}
          onRationaleClick={() => {}}
        />,
      );
      expect(screen.getByText("Show trace")).toBeInTheDocument();
    });

    it.each([
      [
        "does not render 'Show trace' button when onRationaleClick is not provided",
        "Show trace",
      ],
      [
        "does not render compiled artifacts when neither sparql nor query present",
        "Compiled artifacts",
      ],
    ] as const)("%s", (_title, actual) => {
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={response}
        />,
      );
      expect(screen.queryByText(actual)).not.toBeInTheDocument();
    });

    it("renders copy button", () => {
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={response}
        />,
      );
      expect(screen.getByLabelText("Copy answer")).toBeInTheDocument();
    });

    it("renders 'Compiled artifacts' section when sparqlGenerated is present", () => {
      const artifactsResponse = {
        ...response,
        sparqlGenerated: "SELECT ?x WHERE { ?x rdf:type :Claim }",
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={artifactsResponse}
        />,
      );
      expect(screen.getByText("Compiled artifacts")).toBeInTheDocument();
      expect(
        screen.getByText("SELECT ?x WHERE { ?x rdf:type :Claim }"),
      ).toBeInTheDocument();
    });

    it("renders only the SPARQL block (no SQL) for a native graph result", () => {
      // nl_to_sparql: sparqlGenerated present, queryUsed absent → SPARQL block
      // shows, no SQL block, and the caption says it ran directly against the graph.
      const nativeResponse = {
        ...response,
        sparqlGenerated: "SELECT ?a WHERE { ?a a :Alliance }",
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={nativeResponse}
        />,
      );
      expect(screen.getByText("Compiled artifacts")).toBeInTheDocument();
      expect(screen.getByText("SPARQL")).toBeInTheDocument();
      expect(screen.queryByText("SQL")).not.toBeInTheDocument();
      expect(
        screen.getByText(/executed directly against the graph/i),
      ).toBeInTheDocument();
    });

    it("renders 'Compiled artifacts' section when queryUsed is present", () => {
      const artifactsResponse = {
        ...response,
        queryUsed: "SELECT * FROM claims WHERE status = 'Open'",
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={artifactsResponse}
        />,
      );
      expect(screen.getByText("Compiled artifacts")).toBeInTheDocument();
      expect(
        screen.getByText("SELECT * FROM claims WHERE status = 'Open'"),
      ).toBeInTheDocument();
    });

    it("renders both SPARQL and SQL labels in compiled artifacts", () => {
      const artifactsResponse = {
        ...response,
        sparqlGenerated: "SELECT ?x WHERE { ?x rdf:type :Claim }",
        queryUsed: "SELECT * FROM claims",
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={artifactsResponse}
        />,
      );
      expect(screen.getByText("SPARQL")).toBeInTheDocument();
      expect(screen.getByText("SQL")).toBeInTheDocument();
    });

    it("shows Tier 2 caption with the executing engine when sparqlGenerated is present", () => {
      const artifactsResponse = {
        ...response,
        sparqlGenerated: "SELECT ?x WHERE { ?x rdf:type :Claim }",
        queryUsed: "SELECT * FROM claims",
        trace: [
          {
            step: "t2.sql.execute",
            status: "success",
            durationMs: 5,
            detail: { engine: "athena" },
          },
        ],
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={artifactsResponse}
        />,
      );
      expect(
        screen.getByText(
          "The SPARQL the LLM emitted (Tier 2) and the SQL Athena executed.",
        ),
      ).toBeInTheDocument();
    });

    it("drops the '(Tier 2)' framing in the caption for Deep Reasoning artifacts", () => {
      // Deep Reasoning emits SPARQL+SQL but not via the Tier-2 cascade.
      const artifactsResponse = {
        ...response,
        sparqlGenerated: "SELECT ?x WHERE { ?x rdf:type :Claim }",
        queryUsed: "SELECT * FROM claims",
        executionMode: "deep-reasoning" as const,
        trace: [
          {
            step: "t2.sql.execute",
            status: "success",
            durationMs: 5,
            detail: { engine: "athena" },
          },
        ],
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={artifactsResponse}
        />,
      );
      expect(
        screen.getByText(
          "The SPARQL and SQL Deep Reasoning generated and Athena executed.",
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText(/\(Tier 2\)/)).not.toBeInTheDocument();
    });

    it("shows SQL-only caption naming the ATHENA engine from the trace tag", () => {
      const artifactsResponse = {
        ...response,
        tier: 1,
        queryUsed: "SELECT COUNT(*) FROM claims",
        trace: [
          {
            step: "t1.execute",
            status: "success",
            durationMs: 5,
            detail: { engine: "athena" },
          },
        ],
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={artifactsResponse}
        />,
      );
      expect(screen.getByText("The SQL Athena executed.")).toBeInTheDocument();
      expect(
        screen.queryByText(/SPARQL/i, { selector: "*" }),
      ).not.toBeInTheDocument();
    });

    it.each([
      [
        "names the REDSHIFT engine in the caption when the trace engine tag is redshift",
        "t1.execute",
        "redshift",
        "The SQL Redshift executed.",
      ],
      [
        "names the JDBC engine in the caption when the trace engine tag is jdbc",
        "t2.sql.execute",
        "jdbc",
        "The SQL the JDBC engine executed.",
      ],
    ] as const)("%s", (_title, caseStep, caseEngine, actual) => {
      const artifactsResponse = {
        ...response,
        tier: 1,
        queryUsed: "SELECT COUNT(*) FROM claims",
        trace: [
          {
            step: caseStep,
            status: "success",
            durationMs: 5,
            detail: { engine: caseEngine },
          },
        ],
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={artifactsResponse}
        />,
      );
      expect(screen.getByText(actual)).toBeInTheDocument();
    });

    it("falls back to a neutral engine label when no trace engine tag is present", () => {
      const artifactsResponse = {
        ...response,
        tier: 1,
        queryUsed: "SELECT COUNT(*) FROM claims",
      };
      render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={artifactsResponse}
        />,
      );
      expect(
        screen.getByText("The SQL the query engine executed."),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(/SPARQL/i, { selector: "*" }),
      ).not.toBeInTheDocument();
    });

    it("returns null when response is undefined in success state", () => {
      const { container } = render(
        <ChatBubble role="assistant" state="success" {...baseProps} />,
      );
      expect(container.firstChild).toBeNull();
    });
  });

  describe("markdown rendering", () => {
    const markdownResponse = (answer: string) => ({
      tier: 3,
      confidence: 0.9,
      rationale: "test",
      synthesizedAnswer: answer,
    });

    it("renders GFM tables as HTML table elements", () => {
      const tableMarkdown =
        "| Metric | Value |\n| --- | --- |\n| Loss Ratio | 71% |";
      const { container } = render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={markdownResponse(tableMarkdown)}
        />,
      );
      const table = container.querySelector("table");
      expect(table).not.toBeNull();
      expect(table?.querySelector("th")?.textContent).toBe("Metric");
      expect(table?.querySelector("td")?.textContent).toBe("Loss Ratio");
    });

    it("renders strikethrough via GFM", () => {
      const { container } = render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={markdownResponse("~~deprecated~~ current")}
        />,
      );
      expect(container.querySelector("del")?.textContent).toBe("deprecated");
    });

    it("renders bullet lists as ul elements", () => {
      const listMarkdown = "Key findings:\n\n- Item one\n- Item two";
      const { container } = render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={markdownResponse(listMarkdown)}
        />,
      );
      const items = container.querySelectorAll("ul > li");
      expect(items.length).toBe(2);
      expect(items[0]?.textContent).toBe("Item one");
    });

    it("renders headings with correct hierarchy", () => {
      const headingMarkdown = "## Summary\n\nContent here";
      const { container } = render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={markdownResponse(headingMarkdown)}
        />,
      );
      expect(container.querySelector("h2")?.textContent).toBe("Summary");
    });

    it("wraps markdown output in TextContent for Cloudscape styling", () => {
      const { container } = render(
        <ChatBubble
          role="assistant"
          state="success"
          {...baseProps}
          response={markdownResponse("Simple text")}
        />,
      );
      // TextContent renders a div with a specific Cloudscape class
      const textContentDiv = container.querySelector('[class*="text-content"]');
      expect(textContentDiv).not.toBeNull();
    });
  });
});

describe("ResultTable flagged marks", () => {
  const rows = Array.from({ length: 60 }, (_, i) => ({ id: `row-${i}` }));

  it("marks a shown row listed in flaggedRows even with no warning for it", () => {
    render(<ResultTable rows={rows} flagged={new Set([49])} />);
    expect(screen.getAllByText("Flagged").length).toBe(2); // header + one mark
  });

  it("says more rows were flagged than marked when the list is capped", () => {
    render(<ResultTable rows={rows} flagged={new Set([1])} moreFlagged />);
    expect(
      screen.getByText("More rows were flagged than are marked here."),
    ).toBeInTheDocument();
  });

  it("says nothing extra when every flagged row is listed", () => {
    render(<ResultTable rows={rows} flagged={new Set([1])} />);
    expect(
      screen.queryByText("More rows were flagged than are marked here."),
    ).toBeNull();
  });
});
