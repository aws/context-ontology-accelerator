// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, within } from "@testing-library/react";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import type { RuntimeContext } from "@components/RuntimeContext";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { MetricDetail } from "./MetricDetail";

// ---------------------------------------------------------------------------
// Mocks
// ---------------------------------------------------------------------------

let mockMetric: Record<string, unknown> | undefined;
let mockError: Error | null = null;

vi.mock("../api-hooks/use-metrics", () => ({
  useGetMetric: () => ({
    data: mockMetric ? { metric: mockMetric } : undefined,
    isLoading: false,
    error: mockError,
  }),
  useDeleteMetric: () => ({
    mutate: vi.fn(),
    reset: vi.fn(),
    isPending: false,
    isError: false,
  }),
}));

// The catalog lookup sends a SPARQL metric's name to its own page.
let mockCatalog: unknown = undefined;
vi.mock("../api-hooks/use-evaluate-metrics", () => ({
  useEvaluateCatalog: () => ({ data: mockCatalog }),
}));

// The Definition JSON/YAML text comes from the export route; this stand-in names the path it read.
vi.mock("../api-hooks/use-graph-definitions", () => ({
  definitionTextPath: (ns: string, m: { name: string }, format: string) =>
    `/namespaces/${ns}/export-metrics?documentFormat=metric-records&name=${m.name}&as=${format}`,
  useDefinitionText: (path: string) => ({ data: `route text of ${path}` }),
}));

vi.mock("../api-hooks/use-source-name-by-id", () => ({
  useSourceNameById: () =>
    new Map<string, string>([["ds-glue", "affinity-demo-glue"]]),
}));

function renderDetail(name: string, runtime?: RuntimeContext) {
  return render(
    <RuntimeConfigContext.Provider value={runtime}>
      <MemoryRouter initialEntries={[`/namespaces/ns-1/metrics/${name}`]}>
        <Routes>
          <Route
            path="/namespaces/:namespaceId/metrics/:metricName"
            element={<MetricDetail />}
          />
        </Routes>
      </MemoryRouter>
    </RuntimeConfigContext.Provider>,
  );
}

function sectionHeadings(): string[] {
  return screen
    .getAllByRole("heading", { level: 2 })
    .filter((h) => !h.closest('[role="dialog"]'))
    .map((h) => h.textContent ?? "");
}

function rowsOf(table: HTMLElement): string[][] {
  return within(table)
    .getAllByRole("row")
    .slice(1)
    .map((row) =>
      within(row)
        .getAllByRole("cell")
        .map((c) => (c.textContent ?? "").trim()),
    );
}

// The appAffinity metric exactly as the deployed GET /namespaces/{ns}/metrics/{name} returns it
// The stored SQL definition is reproduced with only its data-source id shortened.
const APP = "https://example.test/affinity/id/app/";
const fragmentMetric = {
  name: "appAffinity",
  description: "Households with an app affinity to the chosen app.",
  dataSourceId: "ds-glue",
  sourceTable: "households",
  returnType: "integer",
  definedBy: "import-worker",
  effectiveFrom: "2026-10-21",
  fragment: {
    memberKey: "h.household_id",
    joins: [
      {
        table: "app_scores",
        alias: "s",
        on: [{ left: "s.household_id", right: "h.household_id" }],
        relationship: "ONE_TO_MANY",
      },
    ],
    filters: [
      { column: "s.target", op: "EQ", param: "app" },
      { column: "s.score", op: "GT", param: "minScore" },
    ],
    parameters: [
      {
        name: "app",
        type: "ENUM",
        allowedValues: [`${APP}shortclips`, `${APP}streamflix`],
      },
      {
        name: "minScore",
        type: "NUMBER",
        defaultValue: "0.5",
        minimum: 0,
        maximum: 1,
      },
    ],
    dimensions: { dma: "h.dma" },
    subject: ["households"],
  },
};

const sqlMetric = {
  name: "total_revenue",
  description: "Sum of order totals.",
  dataSourceId: "ds-glue",
  sourceTable: "orders",
  expression: {
    dialects: [
      { dialect: "POSTGRESQL", expression: "SELECT SUM(total) FROM orders" },
    ],
  },
};

describe("MetricDetail fragment view", () => {
  beforeEach(() => {
    mockMetric = undefined;
  });

  it("shows a fragment metric's member key, subject, joins, filters, parameters and dimensions", () => {
    mockMetric = fragmentMetric;
    renderDetail("appAffinity");

    const body = screen.getByTestId("metric-fragment");
    expect(within(body).getByText("h.household_id")).toBeTruthy();
    expect(within(body).getByText("households")).toBeTruthy();

    const [joins, filters, parameters, dimensions] =
      within(body).getAllByRole("table");
    expect(rowsOf(joins)).toEqual([
      ["app_scores", "s", "s.household_id = h.household_id", "ONE_TO_MANY"],
    ]);
    expect(rowsOf(filters)).toEqual([
      ["s.target", "=", ":app"],
      ["s.score", ">", ":minScore"],
    ]);
    expect(rowsOf(parameters)).toEqual([
      ["app", "ENUM", "—", "—", `${APP}shortclips${APP}streamflix`],
      ["minScore", "NUMBER", "0.5", "0 – 1", "—"],
    ]);
    expect(rowsOf(dimensions)).toEqual([["dma", "h.dma"]]);
  });

  it("does not show an empty Expressions table for a fragment metric", () => {
    mockMetric = fragmentMetric;
    renderDetail("appAffinity");

    expect(sectionHeadings()).toEqual([
      "Source",
      "Member definition (fragment)",
      "Ontology Links",
      "Definition (JSON/YAML)",
    ]);
  });

  it("renders an SQL metric as before: Expressions table, no fragment section", () => {
    mockMetric = sqlMetric;
    renderDetail("total_revenue");

    expect(sectionHeadings()).toEqual([
      "Source",
      "Expressions",
      "Ontology Links",
      "Definition (JSON/YAML)",
    ]);
    expect(screen.queryByTestId("metric-fragment")).toBeNull();
    const tables = screen.getAllByRole("table");
    expect(tables).toHaveLength(1);
    expect(rowsOf(tables[0])).toEqual([
      ["POSTGRESQL", "SELECT SUM(total) FROM orders"],
    ]);
  });
});

describe("MetricDetail, where a SQL metric is answered", () => {
  it("names Evaluate metrics only when the Evaluate page is turned on", () => {
    mockMetric = {
      name: "monthly_revenue",
      description: "Total revenue",
      dataSourceId: "ds-glue",
      sourceTable: "orders",
      expression: {
        dialects: [
          { dialect: "TRINO", expression: "SELECT SUM(amount) FROM orders" },
        ],
      },
    };
    renderDetail("monthly_revenue", {
      evaluatePanel: true,
    } as RuntimeContext);
    expect(
      screen.getByTestId("metric-answered-in-playground"),
    ).toHaveTextContent(
      "Evaluate metrics runs graph metrics and aggregate metrics.",
    );
  });

  it("says the metric is answered in the Playground, links there, and does not promise an immediate answer", () => {
    mockMetric = {
      name: "monthly_revenue",
      description: "Total revenue",
      dataSourceId: "ds-glue",
      sourceTable: "orders",
      expression: {
        dialects: [
          { dialect: "TRINO", expression: "SELECT SUM(amount) FROM orders" },
        ],
      },
    };
    renderDetail("monthly_revenue");
    const note = screen.getByTestId("metric-answered-in-playground");
    expect(note).toHaveTextContent(
      "Ask for this SQL metric by name in the Playground.",
    );
    // The Evaluate page is off by default, so the note does not send the reader to it.
    expect(note).not.toHaveTextContent(/Evaluate metrics/);
    expect(note).toHaveTextContent(
      "A metric you just created can take up to 5 minutes to be found.",
    );
    expect(note).not.toHaveTextContent(/immediately|right away|instantly/i);
    expect(
      within(note).getByRole("link", { name: "Open the Playground" }),
    ).toHaveAttribute("href", "/playground");
  });
});

const COMPILED =
  "SELECT COUNT(DISTINCT h.household_id) FROM households h JOIN app_scores s ON s.household_id = h.household_id";

describe("a fragment metric whose GET also returns its compiled SQL", () => {
  beforeEach(() => {
    mockMetric = {
      ...fragmentMetric,
      expression: { dialects: [{ dialect: "TRINO", expression: COMPILED }] },
    };
  });

  it("shows the fragment first and the dialects as read-only compiled SQL, not as Expressions", () => {
    renderDetail("appAffinity");
    expect(sectionHeadings()).toEqual([
      "Source",
      "Member definition (fragment)",
      "Compiled SQL",
      "Ontology Links",
      "Definition (JSON/YAML)",
    ]);
    expect(screen.getByText(COMPILED)).toBeInTheDocument();
  });
});

describe("a SPARQL metric's name on the SQL page", () => {
  it("opens the graph metric's own page", () => {
    mockMetric = undefined;
    mockError = new Error("metric not found");
    mockCatalog = {
      entities: [],
      metrics: [],
      segments: [
        {
          segmentId: "appAffinity",
          name: "appAffinity",
          scope: { entityId: "household" },
          body: { sparql: {} },
        },
      ],
    };
    render(
      <MemoryRouter initialEntries={["/namespaces/ns-1/metrics/appAffinity"]}>
        <Routes>
          <Route
            path="/namespaces/:namespaceId/metrics/:metricName"
            element={<MetricDetail />}
          />
          <Route
            path="/namespaces/:namespaceId/graph-metrics/:segmentId"
            element={<div>graph metric page</div>}
          />
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.getByText("graph metric page")).toBeInTheDocument();
    mockError = null;
    mockCatalog = undefined;
  });
});

describe("a SQL metric's definition", () => {
  it("shows the record route's own text for this one metric, in JSON and YAML", async () => {
    mockMetric = sqlMetric;
    renderDetail("total_revenue");
    expect(screen.getByTestId("metric-definition-document").textContent).toBe(
      "route text of /namespaces/ns-1/export-metrics?documentFormat=metric-records&name=total_revenue&as=json",
    );
    await userEvent.click(screen.getByText("YAML"));
    expect(screen.getByTestId("metric-definition-document").textContent).toBe(
      "route text of /namespaces/ns-1/export-metrics?documentFormat=metric-records&name=total_revenue&as=yaml",
    );
  });

  it.each([
    ["SELECT SUM(o.total) AS value FROM orders o", "Aggregation"],
    ["SELECT SUM(total) FROM orders", "Raw SQL (custom)"],
  ])("says how %j is defined: %s", (expression, mode) => {
    mockMetric = {
      ...sqlMetric,
      expression: { dialects: [{ dialect: "POSTGRESQL", expression }] },
    };
    renderDetail("total_revenue");
    expect(screen.getByTestId("metric-definition-mode").textContent).toBe(mode);
  });

  const MYSQL =
    "SELECT SUM(o.total) AS value FROM orders o WHERE o.path = 'C:\\\\new'";
  const TRINO =
    "SELECT SUM(o.total) AS value FROM orders o WHERE o.path = 'C:\\new'";
  it.each([
    [
      "a MySQL SELECT saved with its Trino form",
      [
        { dialect: "MYSQL", expression: MYSQL },
        { dialect: "TRINO", expression: TRINO },
      ],
      "Aggregation",
    ],
    [
      "a MySQL SELECT saved with its Trino form, labelled in lower case",
      [
        { dialect: "mysql", expression: MYSQL },
        { dialect: "trino", expression: TRINO },
      ],
      "Aggregation",
    ],
    [
      "an older one-entry MySQL SELECT Tier 1 misreads",
      [{ dialect: "MYSQL", expression: MYSQL }],
      "Raw SQL (custom)",
    ],
  ])("says how %s is defined", (_name, dialects, mode) => {
    mockMetric = { ...sqlMetric, expression: { dialects } };
    renderDetail("total_revenue");
    expect(screen.getByTestId("metric-definition-mode").textContent).toBe(mode);
  });

  it("says a fragment metric is defined by its fragment", () => {
    mockMetric = fragmentMetric;
    renderDetail("appAffinity");
    expect(screen.getByTestId("metric-definition-mode").textContent).toBe(
      "Fragment",
    );
  });
});
