// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { LocaleProvider } from "../i18n/LocaleProvider";
import {
  TraceDetail,
  RuleWarningsSection,
  ShaclConformanceSection,
  getShaclStatus,
  shaclBadgeLabel,
} from "./TraceDetail";
import { groupViolations } from "@components/Chat/shacl-summary";
import type { TraceStep } from "@app-types";

const useTraceDataMock = vi.fn();
vi.mock("../api-hooks/use-trace-data", () => ({
  useTraceData: () => useTraceDataMock(),
}));

const setNamespaceMock = vi.fn();
vi.mock("../components/NamespaceProvider", () => ({
  useCurrentNamespace: () => ({
    setNamespace: setNamespaceMock,
    namespaceId: "",
    namespaces: [],
    current: undefined,
    isLoading: false,
  }),
}));

function traceData(overrides: {
  trace?: TraceStep[];
  guardrailBlocked?: boolean;
  namespace?: string;
  tier?: number;
  executionMode?: "standard" | "deep-reasoning";
}) {
  return {
    trace: overrides.trace ?? [],
    tier: overrides.tier ?? 3,
    content: "Answer",
    guardrailBlocked: overrides.guardrailBlocked ?? false,
    executionMode: overrides.executionMode,
    metadata: overrides.namespace ? { namespace: overrides.namespace } : {},
    requestId: "req-abc",
    userQuery: "What is the SLA?",
  };
}

function renderTraceDetail() {
  return render(
    <MemoryRouter initialEntries={["/playground/trace/session-1/req-abc"]}>
      <Routes>
        <Route
          path="/playground/trace/:sessionId/:requestId"
          element={<TraceDetail />}
        />
        <Route path="/playground" element={<div>PLAYGROUND</div>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("TraceDetail — Guardrails boundary badge", () => {
  beforeEach(() => {
    useTraceDataMock.mockReset();
  });

  it("renders Guardrails: passed when the t3.guardrail step succeeded", () => {
    useTraceDataMock.mockReturnValue({
      data: traceData({
        trace: [
          { step: "t3.synthesize", status: "success", durationMs: 800 },
          { step: "t3.guardrail", status: "success", durationMs: 0 },
        ],
      }),
      loading: false,
      error: null,
      retry: () => {},
    });
    renderTraceDetail();
    expect(screen.getByText("Guardrails: passed")).toBeInTheDocument();
  });

  it("renders Guardrails: blocked when the t3.guardrail step was denied", () => {
    useTraceDataMock.mockReturnValue({
      data: traceData({
        trace: [{ step: "t3.guardrail", status: "denied", durationMs: 0 }],
        guardrailBlocked: true,
      }),
      loading: false,
      error: null,
      retry: () => {},
    });
    renderTraceDetail();
    expect(screen.getByText("Guardrails: blocked")).toBeInTheDocument();
  });

  it("renders Guardrails: n/a when no guardrail step is present", () => {
    useTraceDataMock.mockReturnValue({
      data: traceData({
        trace: [{ step: "t3.synthesize", status: "success", durationMs: 100 }],
      }),
      loading: false,
      error: null,
      retry: () => {},
    });
    renderTraceDetail();
    expect(screen.getByText("Guardrails: n/a")).toBeInTheDocument();
  });

  it("falls back to guardrailBlocked=true → blocked for legacy traces without the step", () => {
    useTraceDataMock.mockReturnValue({
      data: traceData({
        trace: [{ step: "t3.synthesize", status: "success", durationMs: 100 }],
        guardrailBlocked: true,
      }),
      loading: false,
      error: null,
      retry: () => {},
    });
    renderTraceDetail();
    expect(screen.getByText("Guardrails: blocked")).toBeInTheDocument();
  });
});

describe("TraceDetail — Back to Playground", () => {
  beforeEach(() => {
    useTraceDataMock.mockReset();
    setNamespaceMock.mockReset();
  });

  it("renders a back-navigation control on the success path", () => {
    useTraceDataMock.mockReturnValue({
      data: traceData({ trace: [] }),
      loading: false,
      error: null,
      retry: () => {},
    });
    renderTraceDetail();
    expect(
      screen.getByRole("button", { name: /Back to Playground/i }),
    ).toBeInTheDocument();
  });

  it("preserves the namespace via setNamespace before navigating to /playground", async () => {
    useTraceDataMock.mockReturnValue({
      data: traceData({ trace: [], namespace: "insurance-prod" }),
      loading: false,
      error: null,
      retry: () => {},
    });
    renderTraceDetail();
    await userEvent.click(
      screen.getByRole("button", { name: /Back to Playground/i }),
    );
    expect(setNamespaceMock).toHaveBeenCalledWith("insurance-prod");
    expect(screen.getByText("PLAYGROUND")).toBeInTheDocument();
  });

  it("navigates to /playground without setNamespace when metadata.namespace is missing", async () => {
    useTraceDataMock.mockReturnValue({
      data: traceData({ trace: [] }),
      loading: false,
      error: null,
      retry: () => {},
    });
    renderTraceDetail();
    await userEvent.click(
      screen.getByRole("button", { name: /Back to Playground/i }),
    );
    expect(setNamespaceMock).not.toHaveBeenCalled();
    expect(screen.getByText("PLAYGROUND")).toBeInTheDocument();
  });
});

const NL_TO_SQL_TRACE: TraceStep[] = [
  { step: "t1.metric_match", status: "miss", durationMs: 20 },
  { step: "t2.sql.generate", status: "success", durationMs: 5800 },
  { step: "t2.sql.execute", status: "success", durationMs: 1900 },
];

const VKG_TRACE: TraceStep[] = [
  { step: "t2.vkg.translate", status: "success", durationMs: 900 },
  { step: "t2.vkg.execute", status: "success", durationMs: 700 },
];

function renderWith(data: ReturnType<typeof traceData>) {
  useTraceDataMock.mockReturnValue({
    data,
    loading: false,
    error: null,
    retry: () => {},
  });
  renderTraceDetail();
}

describe("TraceDetail — Tier outcome names the Tier 2 strategy that ran", () => {
  beforeEach(() => {
    useTraceDataMock.mockReset();
  });

  it("labels an NL→SQL answer as a structured query, not ontology", () => {
    renderWith(traceData({ tier: 2, trace: NL_TO_SQL_TRACE }));
    expect(
      screen.getByText("Tier 2 — Structured Query (NL→SQL)"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Tier 2 — ontology/)).not.toBeInTheDocument();
  });

  it("labels an Ontop answer with the VKG strategy", () => {
    renderWith(traceData({ tier: 2, trace: VKG_TRACE }));
    expect(
      screen.getByText("Tier 2 — Structured Query (VKG (Ontop))"),
    ).toBeInTheDocument();
  });

  it("names both strategies when NL→SQL and VKG both ran", () => {
    renderWith(
      traceData({ tier: 2, trace: [...NL_TO_SQL_TRACE, ...VKG_TRACE] }),
    );
    expect(
      screen.getByText("Tier 2 — Structured Query (NL→SQL + VKG (Ontop))"),
    ).toBeInTheDocument();
  });

  it("keeps the Tier 1 label", () => {
    renderWith(traceData({ tier: 1 }));
    expect(screen.getByText("Tier 1 — metric")).toBeInTheDocument();
  });

  it("keeps the Tier 3 label", () => {
    renderWith(traceData({ tier: 3 }));
    expect(screen.getByText("Tier 3 — knowledge")).toBeInTheDocument();
  });

  it("labels a Deep Reasoning answer by mode, not by its tier", () => {
    renderWith(traceData({ tier: 3, executionMode: "deep-reasoning" }));
    expect(screen.getByText("Deep Reasoning")).toBeInTheDocument();
    expect(screen.queryByText("Tier 3 — knowledge")).not.toBeInTheDocument();
  });

  it("keeps the tier label for a standard-mode tier 3 answer", () => {
    renderWith(traceData({ tier: 3, executionMode: "standard" }));
    expect(screen.getByText("Tier 3 — knowledge")).toBeInTheDocument();
    expect(screen.queryByText("Deep Reasoning")).not.toBeInTheDocument();
  });
});

describe("TraceDetail — Tier outcome in Japanese", () => {
  beforeEach(() => {
    useTraceDataMock.mockReset();
    window.localStorage.setItem("scl.locale", "ja");
  });

  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  function renderJapanese(data: ReturnType<typeof traceData>) {
    useTraceDataMock.mockReturnValue({
      data,
      loading: false,
      error: null,
      retry: () => {},
    });
    return render(
      <LocaleProvider>
        <MemoryRouter initialEntries={["/playground/trace/session-1/req-abc"]}>
          <Routes>
            <Route
              path="/playground/trace/:sessionId/:requestId"
              element={<TraceDetail />}
            />
          </Routes>
        </MemoryRouter>
      </LocaleProvider>,
    );
  }

  it("names the Tier 2 strategies through the shared localized title", async () => {
    renderJapanese(
      traceData({ tier: 2, trace: [...NL_TO_SQL_TRACE, ...VKG_TRACE] }),
    );
    expect(
      await screen.findByText("Tier 2 — 構造化クエリ（NL→SQL + VKG (Ontop)）"),
    ).toBeInTheDocument();
  });

  it("localizes the Tier 1 and Tier 3 labels", async () => {
    const { unmount } = renderJapanese(traceData({ tier: 1 }));
    expect(await screen.findByText("Tier 1 — メトリクス")).toBeInTheDocument();
    unmount();
    renderJapanese(traceData({ tier: 3 }));
    expect(await screen.findByText("Tier 3 — ナレッジ")).toBeInTheDocument();
  });

  it("shows the rule badge and the rule warnings section in Japanese", async () => {
    renderJapanese(
      traceData({
        tier: 2,
        trace: [
          ...NL_TO_SQL_TRACE,
          {
            step: "shacl_validate",
            status: "success",
            durationMs: 255,
            detail: { rowsValidated: 8, violationCount: 1 },
            conformanceWarnings: [
              {
                row: 0,
                shape: "https://ex.org/ont#claimAmount_claimAmount",
                message: "Value is not > Literal('1500')",
              },
            ],
          },
        ],
      }),
    );
    expect(await screen.findByText("ルール警告")).toBeInTheDocument();
    expect(screen.getByText(/^ルール：/)).toBeInTheDocument();
    expect(screen.queryByText("Rule warnings")).not.toBeInTheDocument();
    expect(screen.queryByText(/^Rules: /)).not.toBeInTheDocument();
  });
});

describe("TraceDetail — RuleWarningsSection", () => {
  it("renders an actionable per-row table when the shacl step has warnings", () => {
    const trace: TraceStep[] = [
      { step: "t2.vkg.execute", status: "success", durationMs: 100 },
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 255,
        detail: { rowsValidated: 8, violationCount: 2 },
        conformanceWarnings: [
          {
            row: 0,
            shape: "https://ex.org/ont#claimAmount_claimAmount",
            message: "Value is not > Literal('1500')",
          },
          {
            row: 3,
            shape: "https://ex.org/ont#claimAmount_claimAmount",
            message: "Value is not > Literal('1500')",
          },
        ],
      },
    ];
    render(<RuleWarningsSection trace={trace} />);
    // Section header with count
    expect(screen.getByText("Rule warnings")).toBeInTheDocument();
    expect(screen.getByText("(2)")).toBeInTheDocument();
    // Per-row actionable detail: which row, which constraint, why
    expect(screen.getByText("Row 0")).toBeInTheDocument();
    expect(screen.getByText("Row 3")).toBeInTheDocument();
    // Shape URI shortened to its local name (constraint column)
    expect(screen.getAllByText("claimAmount_claimAmount").length).toBe(2);
    // The pyshacl reason is surfaced verbatim
    expect(screen.getAllByText(/Value is not > Literal\('1500'\)/).length).toBe(
      2,
    );
  });

  it("names the rule that flagged each entity or row, and falls back to the shape without a name", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 5,
        detail: {
          instancesValidated: 28,
          source: "tier3-graph",
          violationCount: 2,
        },
        conformanceWarnings: [
          {
            row: 0,
            shape: "shacl_rules:cross-field rule",
            message: "breaks a cross-field rule",
            focusNode: "https://example.org/coa/trust#req-TR-1002-bad",
            rule: "Permitted use must match trust tuition permission",
          },
          {
            row: 1,
            shape: "shacl_rules:cross-field rule",
            message: "breaks a cross-field rule",
            focusNode: "https://example.org/coa/trust#req-TR-1003",
          },
        ],
      },
    ];
    render(<RuleWarningsSection trace={trace} />);
    expect(screen.getByText("req-TR-1002-bad")).toBeInTheDocument();
    expect(
      screen.getByText("Permitted use must match trust tuition permission"),
    ).toBeInTheDocument();
    // The unnamed warning keeps the label it always had.
    expect(
      screen.getByText("shacl_rules:cross-field rule"),
    ).toBeInTheDocument();
  });

  it("renders the WORST shacl step's violations when an earlier step was clean", () => {
    // A trace can carry multiple shacl_validate steps. The detail
    // table used trace.find (FIRST step), so a clean first step hid a later
    // violation under a silent panel. The table must now surface the WORST step.
    const trace: TraceStep[] = [
      { step: "t2.vkg.execute", status: "success", durationMs: 100 },
      {
        // FIRST shacl step: ran clean, zero violations.
        step: "shacl_validate",
        status: "success",
        durationMs: 40,
        detail: { rowsValidated: 5, violationCount: 0, constraintsChecked: 3 },
        conformanceWarnings: [],
      },
      { step: "t3.synthesize", status: "success", durationMs: 100 },
      {
        // LATER shacl step: real violations the first-step `find` would have hidden.
        step: "shacl_validate",
        status: "success",
        durationMs: 255,
        detail: { rowsValidated: 8, violationCount: 2 },
        conformanceWarnings: [
          {
            row: 2,
            shape: "https://ex.org/ont#lateViolationShape",
            message: "Value fails the later constraint",
          },
          {
            row: 6,
            shape: "https://ex.org/ont#lateViolationShape",
            message: "Value fails the later constraint",
          },
        ],
      },
    ];
    render(<RuleWarningsSection trace={trace} />);
    // The panel must appear with the LATER step's count, not render empty from the
    // clean first step.
    expect(screen.getByText("Rule warnings")).toBeInTheDocument();
    expect(screen.getByText("(2)")).toBeInTheDocument();
    expect(screen.getByText("Row 2")).toBeInTheDocument();
    expect(screen.getByText("Row 6")).toBeInTheDocument();
    expect(screen.getAllByText(/Value fails the later constraint/).length).toBe(
      2,
    );
  });

  it("renders the Tier-3 graph source as an Entity table (focusNode IRI, not Row N)", () => {
    // The unstructured path has no result rows — each warning
    // names the namespace instance (focusNode) that failed. The table must show
    // the entity, not "Row 0", and must not read row-centric copy.
    const trace: TraceStep[] = [
      { step: "t3.synthesize", status: "success", durationMs: 100 },
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 502,
        detail: {
          source: "tier3-graph",
          instancesValidated: 1,
          violationCount: 2,
        },
        conformanceWarnings: [
          {
            row: 0,
            shape: "shacl_constraints:https://example.org/coa/trust#age",
            message: "age: below the allowed minimum",
            component: "MinInclusiveConstraintComponent",
            focusNode: "https://example.org/coa/trust#req-TR-1003-cond-bad",
          },
          {
            row: 0,
            shape: "https://example.org/coa/trust#DistributionRequestRuleShape",
            message: "fails the distribution eligibility rule",
            component: "SPARQLConstraintComponent",
            focusNode: "https://example.org/coa/trust#req-TR-1002-bad",
          },
        ],
      },
    ];
    render(<RuleWarningsSection trace={trace} />);
    expect(screen.getByText("Rule warnings")).toBeInTheDocument();
    // Entity column, not "Result row"
    expect(screen.getByText("Entity")).toBeInTheDocument();
    expect(screen.queryByText("Result row")).not.toBeInTheDocument();
    // The offending entities are surfaced by IRI local name
    expect(screen.getByText("req-TR-1003-cond-bad")).toBeInTheDocument();
    expect(screen.getByText("req-TR-1002-bad")).toBeInTheDocument();
    // No row-centric label
    expect(screen.queryByText(/^Row \d/)).not.toBeInTheDocument();
  });

  it("renders nothing when there is no shacl step", () => {
    const trace: TraceStep[] = [
      { step: "t1.execute", status: "success", durationMs: 10 },
    ];
    const { container } = render(<RuleWarningsSection trace={trace} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing when the shacl step conformed (no warnings)", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 20,
        detail: { rowsValidated: 5, violationCount: 0 },
        conformanceWarnings: [],
      },
    ];
    const { container } = render(<RuleWarningsSection trace={trace} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("flags a rule-derived violation so it is not read as bad source data", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 30,
        detail: { rowsValidated: 1, violationCount: 1 },
        conformanceWarnings: [
          {
            row: 0,
            shape: "shacl_rules:https://ex.org/ont#band",
            message: "Value not in ('LOW','MED')",
            derived: true,
          },
        ],
      },
    ];
    render(<RuleWarningsSection trace={trace} />);
    expect(screen.getByText("(rule-derived)")).toBeInTheDocument();
  });

  it("omits the derived marker for a violation on an asserted row value", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 30,
        detail: { rowsValidated: 1, violationCount: 1 },
        conformanceWarnings: [
          {
            row: 0,
            shape: "shacl_constraints:https://ex.org/ont#amount",
            message: "Value is not <= 100",
          },
        ],
      },
    ];
    render(<RuleWarningsSection trace={trace} />);
    expect(screen.queryByText("(rule-derived)")).not.toBeInTheDocument();
  });

  it("discloses unvalidated columns even when nothing violated", () => {
    // The dangerous case: zero warnings would otherwise render an empty panel
    // that reads as "everything checked out".
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 20,
        detail: {
          rowsValidated: 5,
          violationCount: 0,
          unvalidatedColumns: ["ssn", "notes"],
          unvalidatedColumnCount: 2,
        },
        conformanceWarnings: [],
      },
    ];
    render(<RuleWarningsSection trace={trace} />);
    expect(screen.getByText(/ssn, notes/)).toBeInTheDocument();
    expect(
      screen.getByText(/does not mean the values are\s+correct/),
    ).toBeInTheDocument();
  });

  it("reports the exact total when the column list was capped", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 20,
        detail: {
          rowsValidated: 5,
          violationCount: 0,
          unvalidatedColumns: ["a", "b"],
          unvalidatedColumnCount: 7,
        },
        conformanceWarnings: [],
      },
    ];
    render(<RuleWarningsSection trace={trace} />);
    expect(screen.getByText(/\(\+5 more\)/)).toBeInTheDocument();
  });
});

describe("TraceDetail — getShaclStatus (Boundary controls badge)", () => {
  it("reports 'conforms' when the shacl step ran with no violations", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 6,
        detail: { rowsValidated: 5, violationCount: 0, constraintsChecked: 3 },
        conformanceWarnings: [],
      },
    ];
    expect(getShaclStatus(trace)).toBe("conforms");
  });

  it("reports 'warnings' when the shacl step found violations", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 8,
        detail: { rowsValidated: 8, violationCount: 2 },
        conformanceWarnings: [
          { row: 0, shape: "x", message: "m" },
          { row: 3, shape: "x", message: "m" },
        ],
      },
    ];
    expect(getShaclStatus(trace)).toBe("warnings");
  });

  it("reports 'n/a' when the shacl step skipped (no shapes published)", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "skipped",
        durationMs: 0,
        detail: {
          rowsValidated: 5,
          violationCount: 0,
          skipReason: "no_shapes",
        },
      },
    ];
    expect(getShaclStatus(trace)).toBe("n/a");
  });

  it("reports 'n/a' when there is no shacl step at all", () => {
    const trace: TraceStep[] = [
      { step: "t1.execute", status: "success", durationMs: 10 },
    ];
    expect(getShaclStatus(trace)).toBe("n/a");
  });

  it("reports 'suppressed' + a 'N rows suppressed' label when strict-mode blocking withheld rows", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 8,
        detail: { rowsValidated: 4, violationCount: 2 },
      },
      {
        step: "shacl_blocking",
        status: "success",
        durationMs: 1,
        detail: { blocking: true, rowsWithheld: 2, rowsReturned: 2 },
      },
    ];
    // Blocking suppression takes precedence over the informational "warnings" state.
    expect(getShaclStatus(trace)).toBe("suppressed");
    expect(shaclBadgeLabel(trace, "suppressed")).toBe("2 rows suppressed");
  });
});

describe("TraceDetail — shaclBadgeLabel (violation count on badge)", () => {
  const warnStep = (violationCount: number, n: number): TraceStep[] => [
    {
      step: "shacl_validate",
      status: "success",
      durationMs: 3,
      detail: { rowsValidated: 10, violationCount },
      conformanceWarnings: Array.from({ length: n }, (_, i) => ({
        row: i,
        shape: "x",
        message: "m",
      })),
    },
  ];

  it("shows a singular '1 warning' count", () => {
    expect(shaclBadgeLabel(warnStep(1, 1), "warnings")).toBe("1 warning");
  });

  it("shows a plural warning count", () => {
    expect(shaclBadgeLabel(warnStep(3, 3), "warnings")).toBe("3 warnings");
  });

  it("passes through non-warning statuses unchanged", () => {
    expect(shaclBadgeLabel([], "conforms")).toBe("conforms");
    expect(shaclBadgeLabel([], "n/a")).toBe("n/a");
  });
});

describe("TraceDetail — groupViolations", () => {
  it("groups by (shape, component) and counts distinct rows", () => {
    const groups = groupViolations([
      {
        row: 0,
        shape: "shacl_constraints:https://ex#LossRatioMetricShape.loss_ratio",
        message: "m",
        component: "MaxInclusiveConstraintComponent",
      },
      {
        row: 1,
        shape: "shacl_constraints:https://ex#LossRatioMetricShape.loss_ratio",
        message: "m",
        component: "MaxInclusiveConstraintComponent",
      },
      {
        row: 0,
        shape: "shacl_constraints:https://ex#ClaimShape.status",
        message: "m",
        component: "MinCountConstraintComponent",
      },
    ]);
    // Two groups; the 2-row group sorts first.
    expect(groups).toHaveLength(2);
    expect(groups[0]).toEqual({
      label: "LossRatioMetricShape.loss_ratio",
      component: "MaxInclusiveConstraintComponent",
      rowCount: 2,
    });
    expect(groups[1]).toEqual({
      label: "ClaimShape.status",
      component: "MinCountConstraintComponent",
      rowCount: 1,
    });
  });

  it("does not double-count a row hitting two constraints in the same group", () => {
    const groups = groupViolations([
      { row: 0, shape: "s#a.x", message: "m", component: "C" },
      { row: 0, shape: "s#a.x", message: "m2", component: "C" },
    ]);
    expect(groups[0].rowCount).toBe(1);
  });
});

describe("TraceDetail — ShaclConformanceSection", () => {
  it("says when some rules could not be checked, even with no violations", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 3,
        detail: {
          violationCount: 0,
          constraintsChecked: 2,
          partial: true,
          partialError: "validator_timeout",
        },
      },
    ];
    const { container } = render(<ShaclConformanceSection trace={trace} />);
    expect(
      container.querySelector('[data-testid="shacl-partial"]')?.textContent,
    ).toContain("Some rules could not be checked");
  });

  it("renders the summary line and a grouped per-violation line", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 3,
        detail: {
          rowsValidated: 1,
          violationCount: 1,
          constraintsChecked: 2,
          shapesEvaluated: 1,
        },
        conformanceWarnings: [
          {
            row: 0,
            shape:
              "shacl_constraints:https://ex#LossRatioMetricShape.loss_ratio",
            message: "loss_ratio: above the allowed maximum",
            component: "MaxInclusiveConstraintComponent",
          },
        ],
      },
    ];
    const { container } = render(<ShaclConformanceSection trace={trace} />);
    expect(screen.getByText("Rule conformance")).toBeInTheDocument();
    const text = (container.textContent ?? "").replace(/\s+/g, " ");
    // Summary line: singularized counts + duration.
    expect(text).toContain("1 issue · 2 value rules checked · 3 ms");
    // Grouped violation line in plain language: the property, the row count
    // and what went wrong — never the shape or SHACL component id.
    expect(text).toContain("loss_ratio: 1 row — above the maximum");
    expect(text).not.toMatch(/ConstraintComponent|Shape/);
  });

  it("renders nothing on a clean pass (no violations)", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "success",
        durationMs: 2,
        detail: { rowsValidated: 5, violationCount: 0, constraintsChecked: 3 },
        conformanceWarnings: [],
      },
    ];
    const { container } = render(<ShaclConformanceSection trace={trace} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing when validation was skipped", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "skipped",
        durationMs: 0,
        detail: { violationCount: 0, skipReason: "no_shapes" },
      },
    ];
    const { container } = render(<ShaclConformanceSection trace={trace} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders a 'Skipped — <reason>' line for a notable skip (row_cap) with numbers", () => {
    const trace: TraceStep[] = [
      {
        step: "shacl_validate",
        status: "skipped",
        durationMs: 0,
        detail: {
          violationCount: 0,
          skipReason: "row_cap",
          resultRowCount: 52000,
          rowCap: 10000,
        },
      },
    ];
    const { container } = render(<ShaclConformanceSection trace={trace} />);
    const text = (container.textContent ?? "").replace(/\s+/g, " ");
    expect(text).toContain("Rule conformance");
    expect(text).toContain(
      "Skipped — result set (52,000 rows) exceeds the validation cap (10,000).",
    );
  });
});

describe("TraceDetail — tier-0 Tier outcome (not 'Tier 0')", () => {
  beforeEach(() => {
    useTraceDataMock.mockReset();
  });

  function routingTrace(planType: string): TraceStep[] {
    return [
      {
        step: "routing.select",
        status: "success",
        durationMs: 0,
        detail: { planType },
      },
    ];
  }

  it("labels a task plan 'Task plan'", () => {
    renderWith(traceData({ tier: 0, trace: routingTrace("task") }));
    expect(screen.getByText("Task plan")).toBeInTheDocument();
    expect(screen.queryByText(/Tier 0/)).not.toBeInTheDocument();
  });

  it("labels a compound answer 'Compound answer' even in deep-reasoning mode", () => {
    renderWith(
      traceData({
        tier: 0,
        trace: routingTrace("compound"),
        executionMode: "deep-reasoning",
      }),
    );
    expect(screen.getByText("Compound answer")).toBeInTheDocument();
    expect(screen.queryByText("Deep Reasoning")).not.toBeInTheDocument();
  });

  it("labels a clarification 'Follow-up question'", () => {
    renderWith(traceData({ tier: 0, trace: routingTrace("clarify") }));
    expect(screen.getByText("Follow-up question")).toBeInTheDocument();
  });

  it("labels a guardrail-blocked answer 'Blocked by guardrail'", () => {
    renderWith(
      traceData({
        tier: 0,
        trace: routingTrace("task"),
        guardrailBlocked: true,
      }),
    );
    expect(screen.getByText("Blocked by guardrail")).toBeInTheDocument();
  });

  it("never reads 'Tier 0 — knowledge' when no routing information is present", () => {
    renderWith(traceData({ tier: 0, trace: [] }));
    expect(screen.queryByText("Tier 0 — knowledge")).not.toBeInTheDocument();
    expect(screen.queryByText(/Tier 0/)).not.toBeInTheDocument();
  });
});

describe("TraceDetail — ShaclConformanceSection names the rules", () => {
  const TUITION = "Permitted use must match trust tuition permission";
  const STATUS = "Order status is a known value";
  const step = (detail: Record<string, unknown>): TraceStep[] => [
    { step: "shacl_validate", status: "success", durationMs: 3, detail },
  ];

  it("lists each rule with its result, and labels the violation by its rule", () => {
    render(
      <ShaclConformanceSection
        trace={step({
          instancesValidated: 28,
          violationCount: 1,
          source: "tier3-graph",
          violationsByGroup: [
            {
              shape: "shacl_rules:cross-field rule",
              component: "SPARQLConstraintComponent",
              rowCount: 1,
              rule: TUITION,
            },
          ],
          rulesApplied: [
            { name: STATUS, result: "passed" },
            { name: TUITION, result: "violated" },
          ],
          rulesAppliedCount: 2,
        })}
      />,
    );
    expect(screen.getByText("Rules checked:")).toBeInTheDocument();
    expect(
      screen.getByText(new RegExp(`${STATUS} — passed`)),
    ).toBeInTheDocument();
    expect(
      screen.getByText(new RegExp(`${TUITION} — 1 instance flagged`)),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        new RegExp(`${TUITION}: 1 instance — breaks a cross-field rule`),
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/^cross-field rule:/)).not.toBeInTheDocument();
  });

  it("shows the section for a run where every rule passed", () => {
    render(
      <ShaclConformanceSection
        trace={step({
          rowsValidated: 5,
          violationCount: 0,
          rulesApplied: [{ name: STATUS, result: "passed" }],
        })}
      />,
    );
    expect(
      screen.getByText("The rules checked on this result."),
    ).toBeInTheDocument();
    expect(
      screen.getByText(new RegExp(`${STATUS} — passed`)),
    ).toBeInTheDocument();
  });

  it("still renders nothing for an all-passed run that names no rules", () => {
    const { container } = render(
      <ShaclConformanceSection
        trace={step({ rowsValidated: 5, violationCount: 0 })}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("renders a rule name as text, never as markup", () => {
    const hostile = "<img src=x onerror=alert(1)> rule";
    const { container } = render(
      <ShaclConformanceSection
        trace={step({
          rowsValidated: 1,
          violationCount: 0,
          rulesApplied: [{ name: hostile, result: "passed" }],
        })}
      />,
    );
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toContain(hostile);
  });
});
