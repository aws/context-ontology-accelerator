// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { RationalePanel } from "./RationalePanel";
import type { ChatMessage, QueryResult, TraceStep } from "@app-types";
import { normalizeResponse } from "@api-hooks/normalize-response";

function renderPanel(props: React.ComponentProps<typeof RationalePanel>) {
  return render(
    <MemoryRouter>
      <RationalePanel {...props} />
    </MemoryRouter>,
  );
}

describe("RationalePanel", () => {
  it("renders placeholder when message is undefined", () => {
    renderPanel({ message: undefined });
    expect(
      screen.getByText("Select a response to view its rationale."),
    ).toBeInTheDocument();
  });

  it("renders placeholder when message has no response", () => {
    const message: ChatMessage = {
      id: "msg-1",
      role: "assistant",
      content: "Hello",
      timestamp: new Date("2026-01-01T12:00:00Z"),
    };
    renderPanel({ message });
    expect(
      screen.getByText("Select a response to view its rationale."),
    ).toBeInTheDocument();
  });

  describe("with full response", () => {
    const message: ChatMessage = {
      id: "msg-2",
      role: "assistant",
      content: "The loss ratio is 71.3%",
      timestamp: new Date("2026-01-01T12:00:00Z"),
      response: {
        requestId: "req-abc-123",
        result: {
          tier: 2,
          confidence: { score: 0.92, rationale: "High confidence match" },
          synthesizedAnswer: "The loss ratio is 71.3%",
          trace: [
            { step: "t1.metric_match", status: "miss", durationMs: 15 },
            { step: "t2.vkg.context", status: "success", durationMs: 30 },
            { step: "t2.vkg.translate", status: "success", durationMs: 200 },
            { step: "t2.vkg.firewall", status: "success", durationMs: 5 },
            { step: "t2.vkg.execute", status: "success", durationMs: 120 },
          ],
          partial: false,
          dataSources: ["Athena", "Neptune"],
          supportingContent: [
            {
              chunkId: "chunk-1",
              text: "Loss ratio is calculated as claims paid divided by premium earned.",
              sourceDocumentId: "aws:tenant:source:underwriting-guide",
              sourceDocumentName: "underwriting-guide.pdf",
              relevanceScore: 0.88,
            },
          ],
          metadata: {
            namespace: "insurance-prod",
            modelId: "anthropic.claude-3-sonnet",
            principal: "user:jdoe@example.com",
          },
        },
      },
    };

    it("renders Resolution tier label consistently with the section header", () => {
      renderPanel({ message });
      expect(
        screen.getAllByText("Tier 2 — Structured Query (VKG (Ontop))").length,
      ).toBeGreaterThanOrEqual(2);
    });

    it("labels the Resolution 'Deep Reasoning' when executionMode is deep-reasoning, overriding the tier", () => {
      const drMessage: ChatMessage = {
        ...message,
        response: {
          ...message.response!,
          result: {
            ...message.response!.result,
            executionMode: "deep-reasoning",
          },
        },
      };
      renderPanel({ message: drMessage });
      expect(screen.getByText("Deep Reasoning")).toBeInTheDocument();
      // The Resolution field no longer shows the tier label; the header still does.
      expect(
        screen.queryAllByText("Tier 2 — Structured Query (VKG (Ontop))").length,
      ).toBeLessThanOrEqual(1);
    });

    it.each([
      ["renders latency computed from trace steps", "370ms"],
      ["renders model metadata", "anthropic.claude-3-sonnet"],
      ["renders principal metadata", "user:jdoe@example.com"],
      ["renders namespace metadata", "insurance-prod"],
      ["renders request ID", "req-abc-123"],
      // 0.92 → High. The band word is the only confidence signal shown (#1166):
      // the raw percentage is removed entirely so users read the band, not a number.
      [
        "renders confidence as a LOW/MEDIUM/HIGH band word, not a raw score, as the headline",
        "High",
      ],
      ["renders confidence rationale", "High confidence match"],
      ["renders 'Open full trace' link", "Open full trace"],
    ] as const)("%s", (_title, actual) => {
      renderPanel({ message });
      // 15 + 30 + 200 + 5 + 120 = 370
      expect(screen.getByText(actual)).toBeInTheDocument();
    });

    it("renders an unknown confidence as Unknown, not 0%", () => {
      const unknown: ChatMessage = {
        ...message,
        response: {
          ...message.response!,
          result: {
            ...message.response!.result,
            confidence: { rationale: "" },
          },
        },
      } as ChatMessage;
      renderPanel({ message: unknown });
      expect(screen.getByText("Unknown")).toBeInTheDocument();
      expect(screen.queryByText("0%")).not.toBeInTheDocument();
    });

    it("does not render the raw percentage at all (#1166)", () => {
      renderPanel({ message });
      expect(screen.queryByText("92%")).toBeNull();
    });

    it("renders confidence badge in green for high score (>=0.8)", () => {
      const { container } = renderPanel({ message });
      const badge = container.querySelector('[class*="badge-color-green"]');
      expect(badge).not.toBeNull();
      expect(badge?.textContent).toBe("High");
    });

    it("renders boundary control badges", () => {
      renderPanel({ message });
      expect(screen.getByText("Cedar: n/a")).toBeInTheDocument();
      expect(screen.getByText("SQL Firewall: ok")).toBeInTheDocument();
      expect(screen.getByText("Guardrails: n/a")).toBeInTheDocument();
    });

    it.each([
      [0.8, "High"],
      [0.95, "High"],
      [0.79, "Medium"],
      [0.5, "Medium"],
      [0.49, "Low"],
      [0.3, "Low"],
      [0, "Low"],
    ])(
      "maps score %s to the %s band (cutoffs: High>=0.8, Medium>=0.5, else Low)",
      (score, band) => {
        const scored: ChatMessage = {
          ...message,
          response: {
            ...message.response!,
            result: {
              ...message.response!.result,
              confidence: { score, rationale: "" },
            },
          },
        };
        renderPanel({ message: scored });
        expect(screen.getAllByText(band).length).toBeGreaterThanOrEqual(1);
      },
    );

    it.each([
      ["renders data source badges", "Athena", "Neptune"],
      [
        "renders supporting content section",
        "Supporting content (1)",
        "underwriting-guide.pdf",
      ],
    ] as const)("%s", (_title, actual, caseActual) => {
      renderPanel({ message });
      expect(screen.getByText(actual)).toBeInTheDocument();
      expect(screen.getByText(caseActual)).toBeInTheDocument();
    });

    it("renders the legacy sourceDoc fallback for older Tier-3 responses", () => {
      const legacyMessage: ChatMessage = {
        id: "msg-legacy-evidence",
        role: "assistant",
        content: "Legacy evidence",
        timestamp: new Date("2026-01-01T12:00:00Z"),
        response: {
          requestId: "req-legacy-evidence",
          result: {
            tier: 3,
            confidence: { score: 0.8, rationale: "Legacy response" },
            trace: [],
            partial: false,
            supportingContent: [
              {
                chunkId: "legacy-chunk",
                text: "Legacy evidence text",
                sourceDocumentId: "aws:tenant:source:legacy-guide",
                sourceDocumentName: "",
                sourceDoc: "legacy-guide.pdf",
                relevanceScore: 0.8,
              },
            ],
          },
        },
      };

      renderPanel({ message: legacyMessage });
      expect(screen.getByText("legacy-guide.pdf")).toBeInTheDocument();
    });

    it("renders execution plan with step names", () => {
      renderPanel({ message });
      expect(screen.getByText("Execution plan")).toBeInTheDocument();
      expect(screen.getByText("Match metric")).toBeInTheDocument();
      expect(screen.getByText("Assemble ontology context")).toBeInTheDocument();
      expect(screen.getByText("Generate SPARQL")).toBeInTheDocument();
      expect(screen.getByText("SQL Firewall")).toBeInTheDocument();
      expect(screen.getByText("Execute SQL via VKG")).toBeInTheDocument();
    });

    it("renders the VKG translate→SQL failure step that triggers the retry", () => {
      // Exact shape from a live sequential trace: NL→SQL errored, then VKG
      // generated/validated SPARQL, the SPARQL→SQL translation failed, retried,
      // and failed again. The translate failure step must be visible.
      const retryMessage: ChatMessage = {
        id: "msg-retry",
        role: "assistant",
        content: "answer",
        timestamp: new Date("2026-01-01T12:00:00Z"),
        response: {
          requestId: "req-retry",
          result: {
            tier: 3,
            confidence: { score: 0.4, rationale: "" },
            trace: [
              { step: "t1.metric_match", status: "miss", durationMs: 0 },
              { step: "query.embed", status: "success", durationMs: 100 },
              { step: "t2.sql.generate", status: "error", durationMs: 1500 },
              { step: "t2.vkg.context", status: "success", durationMs: 1300 },
              { step: "t2.vkg.translate", status: "success", durationMs: 8800 },
              { step: "t2.vkg.validate", status: "success", durationMs: 67 },
              {
                step: "t2.vkg.compile",
                status: "error",
                durationMs: 200,
                detail: { error: "vkg_translation_error" },
              },
              { step: "t2.vkg.context", status: "success", durationMs: 1200 },
              {
                step: "t2.vkg.translate",
                status: "success",
                durationMs: 10100,
              },
              { step: "t2.vkg.validate", status: "success", durationMs: 74 },
              {
                step: "t2.vkg.retry",
                status: "failed",
                durationMs: 14400,
                detail: { reason: "retry also failed: vkg_translation_error" },
              },
              { step: "t3.synthesize", status: "success", durationMs: 4400 },
            ],
            partial: false,
          },
        },
      };
      renderPanel({ message: retryMessage });
      expect(
        screen.getAllByText("Translate SPARQL → SQL").length,
      ).toBeGreaterThan(0);
      expect(
        screen.getByText(/Ontop could not translate SPARQL to SQL/),
      ).toBeInTheDocument();
    });

    it("renders compile step via the full normalize pipeline (both strategies ran)", () => {
      // Mirrors the live wire payload: NL→SQL fully executed (0 rows) AND VKG
      // ran with a translate failure + retry. Goes through normalizeResponse,
      // exactly like the WebSocket `done` path in production.
      const rawWire = {
        result: {
          tier: 3,
          confidence: { score: 0.2, rationale: "" },
          trace: [
            { step: "t1.metric_match", status: "miss", durationMs: 0 },
            { step: "query.embed", status: "success", durationMs: 116 },
            {
              step: "t2.sql.generate",
              status: "success",
              durationMs: 5700,
              detail: { confidence: 0.2, tables: ["cards"] },
            },
            { step: "t2.sql.authorize", status: "allow", durationMs: 0 },
            { step: "t2.sql.firewall", status: "success", durationMs: 0 },
            { step: "t2.sql.execute", status: "error", durationMs: 3900 },
            { step: "t2.vkg.context", status: "success", durationMs: 1300 },
            { step: "t2.vkg.translate", status: "success", durationMs: 9600 },
            { step: "t2.vkg.validate", status: "success", durationMs: 7 },
            {
              step: "t2.vkg.compile",
              status: "error",
              durationMs: 200,
              detail: { error: "vkg_translation_error" },
            },
            { step: "t2.vkg.context", status: "success", durationMs: 1200 },
            { step: "t2.vkg.translate", status: "success", durationMs: 9200 },
            { step: "t2.vkg.validate", status: "success", durationMs: 14 },
            {
              step: "t2.vkg.retry",
              status: "failed",
              durationMs: 13500,
              detail: { reason: "retry also failed: vkg_translation_error" },
            },
            { step: "t3.synthesize", status: "success", durationMs: 4400 },
          ],
          partial: false,
        },
        requestId: "req-wire",
      };
      const normalized = normalizeResponse(rawWire);
      expect(normalized).not.toBeNull();
      const msg: ChatMessage = {
        id: "msg-wire",
        role: "assistant",
        content: "answer",
        timestamp: new Date("2026-01-01T12:00:00Z"),
        response: normalized ?? undefined,
      };
      renderPanel({ message: msg });
      expect(
        screen.getAllByText("Translate SPARQL → SQL").length,
      ).toBeGreaterThan(0);
    });
  });

  describe("boundary controls - blocked state", () => {
    const blockedMessage: ChatMessage = {
      id: "msg-3",
      role: "assistant",
      content: "Blocked",
      timestamp: new Date("2026-01-01T12:00:00Z"),
      response: {
        requestId: "req-blocked",
        result: {
          tier: 0,
          confidence: { score: 0, rationale: "Blocked by guardrail" },
          guardrailBlocked: true,
          trace: [{ step: "t2.vkg.firewall", status: "error", durationMs: 2 }],
          partial: false,
        },
      },
    };

    it("renders guardrails as blocked", () => {
      renderPanel({ message: blockedMessage });
      expect(screen.getByText("Guardrails: blocked")).toBeInTheDocument();
    });

    it("renders confidence badge in red for low score (<0.5)", () => {
      const { container } = renderPanel({ message: blockedMessage });
      const badge = container.querySelector('[class*="badge-color-red"]');
      expect(badge).not.toBeNull();
      expect(badge?.textContent).toBe("Low");
    });

    it("renders SQL Firewall as blocked when step has error status", () => {
      renderPanel({ message: blockedMessage });
      expect(screen.getByText("SQL Firewall: blocked")).toBeInTheDocument();
    });
  });

  describe("boundary controls - guardrail passed state (Tier-3 answered)", () => {
    // A Tier-3 answer whose guardrail step passed renders "Guardrails: passed".
    const passedMessage: ChatMessage = {
      id: "msg-t3-passed",
      role: "assistant",
      content: "Claims SLA is 10 business days per Policy v2.3.",
      timestamp: new Date("2026-01-01T12:00:00Z"),
      response: {
        requestId: "req-t3",
        result: {
          tier: 3,
          confidence: { score: 0.85, rationale: "High confidence match" },
          guardrailBlocked: false,
          trace: [
            { step: "t3.vector_search", status: "success", durationMs: 40 },
            { step: "t3.graph_traverse", status: "success", durationMs: 55 },
            { step: "t3.synthesize", status: "success", durationMs: 800 },
            { step: "t3.guardrail", status: "success", durationMs: 0 },
          ],
          partial: false,
        },
      },
    };

    it("renders guardrails as passed when the t3.guardrail step succeeded", () => {
      renderPanel({ message: passedMessage });
      expect(screen.getByText("Guardrails: passed")).toBeInTheDocument();
    });
  });

  describe("missing optional fields", () => {
    const minimalMessage: ChatMessage = {
      id: "msg-4",
      role: "assistant",
      content: "Minimal",
      timestamp: new Date("2026-01-01T12:00:00Z"),
      response: {
        result: {
          tier: 1,
          confidence: { score: 0.5, rationale: "Low confidence" },
          trace: [],
          partial: false,
        },
      },
    };

    it("renders dash for missing model", () => {
      renderPanel({ message: minimalMessage });
      // Model, Principal, Namespace, Request ID all show dashes
      const dashes = screen.getAllByText("—");
      expect(dashes.length).toBeGreaterThanOrEqual(4);
    });

    it("renders confidence badge in amber for medium score (0.5-0.79)", () => {
      const { container } = renderPanel({ message: minimalMessage });
      const badge = container.querySelector(
        '[class*="badge-color-severity-medium"]',
      );
      expect(badge).not.toBeNull();
      expect(badge?.textContent).toBe("Medium");
    });

    it("does not render data sources section when empty", () => {
      renderPanel({ message: minimalMessage });
      expect(screen.queryByText("Data sources")).not.toBeInTheDocument();
    });

    it("does not render execution plan when trace is empty", () => {
      renderPanel({ message: minimalMessage });
      expect(screen.queryByText("Execution plan")).not.toBeInTheDocument();
    });

    it("does not render supporting content when not provided", () => {
      renderPanel({ message: minimalMessage });
      expect(screen.queryByText(/Supporting content/)).not.toBeInTheDocument();
    });
  });

  describe("Tier-2 native SPARQL (graph) answers", () => {
    function tier2Message(trace: TraceStep[]): ChatMessage {
      return {
        id: "msg-graph",
        role: "assistant",
        content: "3 tickets are open.",
        timestamp: new Date("2026-01-01T12:00:00Z"),
        response: {
          requestId: "req-graph",
          result: {
            tier: 2,
            confidence: { score: 0.9, rationale: "High confidence match" },
            trace,
            partial: false,
          },
        },
      };
    }

    const graphTrace: TraceStep[] = [
      { step: "t2.sparql.context", status: "success", durationMs: 30 },
      { step: "t2.sparql.translate", status: "success", durationMs: 200 },
      { step: "t2.sparql.firewall", status: "success", durationMs: 2 },
      { step: "t2.sparql.execute", status: "success", durationMs: 40 },
    ];

    it("labels the section NL→SPARQL (graph), not VKG (Ontop)", () => {
      renderPanel({ message: tier2Message(graphTrace) });
      expect(
        screen.getAllByText("Tier 2 — Structured Query (NL→SPARQL (graph))")
          .length,
      ).toBeGreaterThanOrEqual(1);
      expect(screen.queryByText(/VKG \(Ontop\)/)).not.toBeInTheDocument();
    });

    it("labels the firewall badge SPARQL Firewall", () => {
      renderPanel({ message: tier2Message(graphTrace) });
      // Badge and the execution-plan step name both read "SPARQL Firewall".
      expect(
        screen.getAllByText(/SPARQL Firewall/).length,
      ).toBeGreaterThanOrEqual(2);
      expect(screen.queryByText(/^SQL Firewall/)).not.toBeInTheDocument();
    });

    it("splits a mixed run into one subgroup per strategy", () => {
      renderPanel({
        message: tier2Message([
          { step: "t2.sql.generate", status: "success", durationMs: 100 },
          { step: "t2.sql.failed", status: "failed", durationMs: 0 },
          ...graphTrace,
        ]),
      });
      expect(
        screen.getAllByText(
          "Tier 2 — Structured Query (NL→SQL + NL→SPARQL (graph))",
        ).length,
      ).toBeGreaterThanOrEqual(1);
    });
  });

  describe("Why? and Show trace", () => {
    const traced: ChatMessage = {
      id: "msg-t",
      role: "assistant",
      content: "42",
      timestamp: new Date("2026-01-01T12:00:00Z"),
      response: {
        requestId: "req-t",
        result: {
          tier: 2,
          confidence: { score: 0.9, rationale: "matched by name" },
          synthesizedAnswer: "42",
          trace: [
            { step: "t2.vkg.execute", status: "success", durationMs: 12 },
          ],
          partial: false,
        },
      },
    };
    const untraced: ChatMessage = {
      ...traced,
      response: {
        ...traced.response!,
        result: { ...traced.response!.result, trace: [] },
      },
    };

    let scrolled: Element[] = [];
    const original = Element.prototype.scrollIntoView;
    beforeEach(() => {
      scrolled = [];
      Element.prototype.scrollIntoView = function (this: Element) {
        scrolled.push(this);
      };
    });
    afterEach(() => {
      Element.prototype.scrollIntoView = original;
    });

    const panel = (
      message: ChatMessage,
      focus: React.ComponentProps<typeof RationalePanel>["focus"],
    ) => (
      <MemoryRouter>
        <RationalePanel message={message} focus={focus} />
      </MemoryRouter>
    );

    it("Show trace brings the execution plan into view on each request, also with the panel open", () => {
      const { rerender } = render(
        panel(traced, { section: "trace", request: 1 }),
      );
      expect(scrolled).toHaveLength(1);
      expect(scrolled[0]).toHaveTextContent("Execution plan");
      rerender(panel(traced, { section: "trace", request: 2 }));
      expect(scrolled).toHaveLength(2);
      rerender(panel(traced, { section: "trace", request: 2 }));
      expect(scrolled).toHaveLength(2);
    });

    it("Why? brings the confidence into view, not the execution plan", () => {
      render(panel(traced, { section: "confidence", request: 1 }));
      expect(scrolled).toHaveLength(1);
      expect(scrolled[0]).toHaveTextContent("matched by name");
      expect(scrolled[0]).not.toHaveTextContent("Execution plan");
    });

    it("scrolls to a trace that arrives after Show trace was clicked", () => {
      const { rerender } = render(
        panel(untraced, { section: "trace", request: 1 }),
      );
      expect(scrolled).toHaveLength(0);
      rerender(panel(traced, { section: "trace", request: 1 }));
      expect(scrolled).toHaveLength(1);
      expect(scrolled[0]).toHaveTextContent("Execution plan");
    });
  });

  it("shows the routing decision in its own section, not under a tier", () => {
    const message: ChatMessage = {
      id: "msg-routing",
      role: "assistant",
      content: "No source in this namespace can answer this question.",
      timestamp: new Date("2026-01-01T12:00:00Z"),
      response: {
        requestId: "req-routing",
        result: {
          tier: 0,
          confidence: { score: 0, rationale: "No source" },
          trace: [{ step: "routing.select", status: "success", durationMs: 0 }],
          partial: false,
        },
      },
    };
    renderPanel({ message });
    expect(screen.getByText("Routing")).toBeInTheDocument();
    expect(
      screen.queryByText("Tier 3 — Knowledge Retrieval"),
    ).not.toBeInTheDocument();
  });

  describe("tier-0 Resolution label (not 'Tier 0')", () => {
    // serve returns tier 0 for every answer that did not resolve at a single
    // tier. The Resolution field must name what the answer actually is, derived
    // from the routing plan type / clarification / guardrail flag, never "Tier 0".
    function tier0Message(
      result: Partial<QueryResult>,
      extra?: Partial<ChatMessage>,
    ): ChatMessage {
      return {
        id: "msg-tier0",
        role: "assistant",
        content: "answer",
        timestamp: new Date("2026-01-01T12:00:00Z"),
        ...extra,
        response: {
          requestId: "req-tier0",
          result: {
            tier: 0,
            confidence: { score: 0, rationale: "" },
            trace: [],
            partial: false,
            ...result,
          },
        },
      };
    }

    it("labels a task plan 'Task plan'", () => {
      renderPanel({
        message: tier0Message({
          trace: [
            {
              step: "routing.select",
              status: "success",
              durationMs: 0,
              detail: { planType: "task" },
            },
          ],
        }),
      });
      expect(screen.getByText("Task plan")).toBeInTheDocument();
      expect(screen.queryByText("Tier 0")).not.toBeInTheDocument();
    });

    it("labels a compound answer 'Compound answer' even when its mode is deep-reasoning", () => {
      // A compound answer can carry executionMode deep-reasoning (one part ran the
      // loop). The plan type wins so it does not read "Deep Reasoning".
      renderPanel({
        message: tier0Message({
          executionMode: "deep-reasoning",
          trace: [
            {
              step: "routing.select",
              status: "success",
              durationMs: 0,
              detail: { planType: "compound" },
            },
          ],
        }),
      });
      expect(screen.getByText("Compound answer")).toBeInTheDocument();
      expect(screen.queryByText("Deep Reasoning")).not.toBeInTheDocument();
    });

    it("labels a clarification 'Follow-up question'", () => {
      renderPanel({
        message: tier0Message({
          trace: [
            {
              step: "routing.select",
              status: "success",
              durationMs: 0,
              detail: { planType: "clarify" },
            },
          ],
        }),
      });
      expect(screen.getByText("Follow-up question")).toBeInTheDocument();
    });

    it("labels a guardrail-blocked answer 'Blocked by guardrail'", () => {
      renderPanel({
        message: tier0Message({
          guardrailBlocked: true,
          trace: [
            {
              step: "routing.select",
              status: "success",
              durationMs: 0,
              detail: { planType: "task" },
            },
          ],
        }),
      });
      expect(screen.getByText("Blocked by guardrail")).toBeInTheDocument();
    });

    it("shows a neutral dash, not 'Tier 0', for a restored chat with no routing information", () => {
      renderPanel({
        message: tier0Message({ trace: [] }, { isRestored: true }),
      });
      expect(screen.queryByText("Tier 0")).not.toBeInTheDocument();
      // Resolution falls back to the same em dash the other empty metadata use.
      expect(screen.getAllByText("—").length).toBeGreaterThanOrEqual(1);
    });
  });
});

describe("RationalePanel — rule names", () => {
  function panelWithRuleStep(detail: Record<string, unknown>) {
    const message: ChatMessage = {
      id: "msg-rules",
      role: "assistant",
      content: "No.",
      timestamp: new Date("2026-01-01T12:00:00Z"),
      response: {
        requestId: "req-rules",
        result: {
          tier: 3,
          confidence: { score: 0.9, rationale: "ok" },
          trace: [
            {
              step: "shacl_validate",
              status: "success",
              durationMs: 12,
              toolUsed: "pyshacl",
              detail,
            },
          ],
        },
      },
    };
    return renderPanel({ message });
  }

  it("names each rule the answer was checked against and which one flagged it", () => {
    panelWithRuleStep({
      instancesValidated: 28,
      source: "tier3-graph",
      violationCount: 1,
      violationsByGroup: [
        {
          shape: "shacl_rules:cross-field rule",
          component: "SPARQLConstraintComponent",
          rowCount: 1,
          rule: "Permitted use must match trust tuition permission",
        },
      ],
      rulesApplied: [
        {
          name: "Permitted use must match trust tuition permission",
          result: "violated",
        },
        {
          name: "Trust cannot both exclude and permit tuition",
          result: "passed",
        },
      ],
    });
    expect(screen.getByText("Rules checked:")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Permitted use must match trust tuition permission — 1 instance flagged",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Trust cannot both exclude and permit tuition — passed"),
    ).toBeInTheDocument();
  });

  it("shows no rule list for a trace that names no rules", () => {
    panelWithRuleStep({
      instancesValidated: 28,
      violationCount: 0,
      rulesChecked: 2,
    });
    expect(screen.queryByText("Rules checked:")).not.toBeInTheDocument();
  });
});
