// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { render, screen, fireEvent } from "@testing-library/react";
import { TracePanel } from "./TracePanel";
import type { TraceStep } from "@app-types";

describe("TracePanel", () => {
  it("renders nothing when no steps and not live", () => {
    const { container } = render(<TracePanel steps={[]} isLive={false} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("shows user-meaningful steps and hides internal plumbing on the happy path", () => {
    const steps: TraceStep[] = [
      { step: "t1.metric_match", status: "miss", durationMs: 0 },
      { step: "query.embed", status: "success", durationMs: 100 },
      { step: "t2.sql.generate", status: "success", durationMs: 500 },
      { step: "t2.sql.authorize", status: "allow", durationMs: 1 },
    ];
    render(<TracePanel steps={steps} isLive={false} />);
    expect(screen.getByText("Metric Match")).toBeInTheDocument();
    expect(screen.getByText("Sql Generate")).toBeInTheDocument();
    expect(screen.queryByText("Embed")).not.toBeInTheDocument();
    expect(screen.queryByText("Sql Authorize")).not.toBeInTheDocument();
  });

  it("reveals a hidden step when it is denied/errored", () => {
    const steps: TraceStep[] = [
      { step: "t2.sql.authorize", status: "denied", durationMs: 2 },
    ];
    render(<TracePanel steps={steps} isLive={false} />);
    expect(screen.getByText("Sql Authorize")).toBeInTheDocument();
  });

  it("renders the t3.retrieve group with wall time and nested parallel children", () => {
    const steps: TraceStep[] = [
      {
        step: "t3.retrieve",
        status: "success",
        durationMs: 0,
        wallMs: 790,
        detail: { sources: ["vector_search", "graph_traverse"] },
      },
      {
        step: "t3.vector_search",
        status: "success",
        durationMs: 610,
        toolUsed: "opensearch",
        parallelGroup: "t3.retrieve",
      },
      {
        step: "t3.graph_traverse",
        status: "success",
        durationMs: 790,
        toolUsed: "neptune",
        parallelGroup: "t3.retrieve",
      },
    ];
    render(<TracePanel steps={steps} isLive={false} />);
    expect(screen.getByText("790ms wall")).toBeInTheDocument();
    expect(screen.getByText("Vector Search")).toBeInTheDocument();
    expect(screen.getByText("Graph Traverse")).toBeInTheDocument();
  });

  it("hides a successful t3.guardrail row (the badge surfaces the pass, not the timeline)", () => {
    const steps: TraceStep[] = [
      { step: "t3.synthesize", status: "success", durationMs: 800 },
      { step: "t3.guardrail", status: "success", durationMs: 0 },
    ];
    render(<TracePanel steps={steps} isLive={false} />);
    expect(screen.getByText("Synthesize")).toBeInTheDocument();
    expect(screen.queryByText("Guardrail")).not.toBeInTheDocument();
  });

  it("reveals the t3.guardrail row when the guardrail denied the response", () => {
    const steps: TraceStep[] = [
      { step: "t3.guardrail", status: "denied", durationMs: 0 },
    ];
    render(<TracePanel steps={steps} isLive={false} />);
    expect(screen.getByText("Guardrail")).toBeInTheDocument();
  });

  it("counts only visible steps in the header", () => {
    const steps: TraceStep[] = [
      { step: "t1.metric_match", status: "miss", durationMs: 0 },
      { step: "query.embed", status: "success", durationMs: 100 }, // hidden
      { step: "t2.sql.generate", status: "success", durationMs: 500 },
    ];
    render(<TracePanel steps={steps} isLive={false} />);
    expect(
      screen.getByText(/Processing trace \(2 steps\)/),
    ).toBeInTheDocument();
  });

  it("renders the shacl_validate step with a curated label + warning badge and grouped warnings", () => {
    const steps: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 42,
        toolUsed: "pyshacl",
        detail: {
          rowsValidated: 8,
          violationCount: 2,
          shapesWithViolations: 1,
          violationsByGroup: [
            {
              shape: "https://ex.org/ont#claimAmount_claimAmount",
              component: "MinExclusiveConstraintComponent",
              rowCount: 2,
            },
          ],
        },
        conformanceWarnings: [
          {
            row: 0,
            shape: "https://ex.org/ont#claimAmount_claimAmount",
            message: "claim_amount: at or below the allowed minimum",
            component: "MinExclusiveConstraintComponent",
          },
          {
            row: 3,
            shape: "https://ex.org/ont#claimAmount_claimAmount",
            message: "claim_amount: at or below the allowed minimum",
            component: "MinExclusiveConstraintComponent",
          },
        ],
      },
    ];
    const { container } = render(<TracePanel steps={steps} isLive={false} />);
    // Curated label, not the raw "Shacl Validate" humanization.
    expect(screen.getByText("Rule validation")).toBeInTheDocument();
    // Warning count badge visible at a glance (not expanded).
    expect(screen.getByText(/2 rule warnings/)).toBeInTheDocument();
    // Expand the row to reveal the GROUPED warning summary (shape.path: N rows).
    fireEvent.click(screen.getByText("Rule validation"));
    // Shape shortened to its local name, shown once as a group (not per-row),
    // with the failure in plain language instead of the SHACL component id.
    const text = (container.textContent ?? "").replace(/\s+/g, " ");
    expect(text).toContain(
      "claimAmount_claimAmount: 2 rows — below the minimum",
    );
    expect(text).not.toContain("ConstraintComponent");
    // Grouped, not per-row: no "Row 0"/"Row 3" lines.
    expect(text).not.toContain("Row 0");
  });

  it("shows a clean shacl_validate step with no warning badge when all rows conform", () => {
    const steps: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 20,
        toolUsed: "pyshacl",
        detail: { rowsValidated: 5, violationCount: 0 },
        conformanceWarnings: [],
      },
    ];
    render(<TracePanel steps={steps} isLive={false} />);
    expect(screen.getByText("Rule validation")).toBeInTheDocument();
    expect(screen.queryByText(/rule warning/)).not.toBeInTheDocument();
  });
});

describe("TracePanel — rule names", () => {
  const shacl = (detail: Record<string, unknown>): TraceStep[] => [
    {
      step: "shacl_validate",
      status: "success",
      durationMs: 20,
      toolUsed: "pyshacl",
      detail,
    },
  ];

  it("names the rules checked on a clean run", () => {
    render(
      <TracePanel
        steps={shacl({
          rowsValidated: 5,
          violationCount: 0,
          rulesApplied: [
            { name: "Amount is positive", result: "passed" },
            { name: "Region is set", result: "not_checked" },
          ],
        })}
        isLive={false}
      />,
    );
    fireEvent.click(screen.getByText("Rule validation"));
    expect(screen.getByText("Rules checked:")).toBeInTheDocument();
    expect(screen.getByText("Amount is positive — passed")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Region is set — not checked (a column it reads was not returned)",
      ),
    ).toBeInTheDocument();
  });

  it("labels a violation by its rule and keeps the warning heading", () => {
    render(
      <TracePanel
        steps={shacl({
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
          ],
        })}
        isLive={false}
      />,
    );
    fireEvent.click(screen.getByText("Rule validation"));
    expect(
      screen.getByText(
        "Permitted use must match trust tuition permission: 1 instance — breaks a cross-field rule",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/Rule warnings/)).toBeInTheDocument();
  });
});
