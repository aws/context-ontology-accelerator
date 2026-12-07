// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { readFileSync } from "node:fs";
import path from "node:path";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";
import definition from "@test-fixtures/definition-text.json";
import { GraphMetricDetail } from "./GraphMetricDetail";
import type { StoredGraphMetric } from "../api-hooks/use-graph-definitions";
import type { GovernedDocument } from "./graph-metric-documents";
import { ApiError } from "@components/ApiClientProvider";

const S = "https://example.test/affinity/schema/";
const HOUSEHOLD = {
  kind: "entity" as const,
  key: "household",
  document: {
    name: "household",
    identity: {
      kind: "RDF_IRI",
      class: `${S}Household`,
      memberVariable: "member",
    },
  },
};
let mockStored: StoredGraphMetric | undefined;
let mockStoredError: Error | null = null;
let mockCatalog: unknown = undefined;
let mockCatalogError: Error | null = null;
/** What ExportCoaNative answers for the one segment: the route's own text, which the tab must show unchanged. */
const ROUTE_TEXT = {
  json: '{\n  "documents": [\n    {\n      "key": "appAffinityAtLeast"\n    }\n  ]\n}\n',
  yaml: "documents:\n- key: appAffinityAtLeast\n",
};
const mockGet = vi.fn(async (path: string) => ({
  content: path.endsWith("as=yaml") ? ROUTE_TEXT.yaml : ROUTE_TEXT.json,
}));
const mockDel = vi.fn(async () => undefined);

// The stored metric and vocabulary are stand-ins; the Definition text path and fetch are the real ones, over
// the mocked API client below.
vi.mock("../api-hooks/use-graph-definitions", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("../api-hooks/use-graph-definitions")
  >()),
  useStoredGraphMetric: () => ({
    stored: mockStoredError ? undefined : mockStored,
    loaded: !mockStoredError,
    isLoading: false,
    error: mockStoredError,
  }),
  useOntologyVocabulary: () => ({
    classes: [{ uri: `${S}Household`, label: "Household" }],
    properties: [
      { uri: `${S}appAffinity`, label: "App affinity", kind: "object" },
      { uri: `${S}target`, label: "Target", kind: "object" },
      { uri: `${S}score`, label: "Score", kind: "datatype" },
    ],
    isLoading: false,
  }),
}));
vi.mock("@components/ApiClientProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@components/ApiClientProvider")>()),
  useApiClient: () => ({ get: mockGet, post: vi.fn(), del: mockDel }),
}));
// The Evaluate catalog, read only when the definition is withheld (a namespace id is passed).
vi.mock("../api-hooks/use-evaluate-metrics", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("../api-hooks/use-evaluate-metrics")
  >()),
  useEvaluateCatalog: (namespaceId: string) => ({
    data: namespaceId ? mockCatalog : undefined,
    error: mockCatalogError,
    isLoading: false,
  }),
}));

let mockMayAuthor = true;
vi.mock("@api-hooks/use-authoring-access", () => ({
  useMayAuthor: () => mockMayAuthor,
}));

function Location() {
  return <div data-testid="location">{useLocation().pathname}</div>;
}

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter
        initialEntries={["/namespaces/ns-1/graph-metrics/appAffinityAtLeast"]}
      >
        <Routes>
          <Route
            path="/namespaces/:namespaceId/graph-metrics/:segmentId"
            element={<GraphMetricDetail />}
          />
          <Route path="*" element={null} />
        </Routes>
        <Location />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("a graph metric's page: its definition, query preview and export, and editing or deleting the metric", () => {
  beforeEach(() => {
    mockMayAuthor = true;
    mockStoredError = null;
    mockCatalog = undefined;
    mockCatalogError = null;
    mockStored = {
      segment: structuredClone(definition.entry) as GovernedDocument,
      entity: HOUSEHOLD,
      dataSourceId: "affinity_graph",
    };
  });

  it("shows the segment definition: class, mode, measure, conditions, SPARQL and parameters", () => {
    renderPage();
    expect(screen.getByText(`Household (${S}Household)`)).toBeInTheDocument();
    expect(screen.getByText("Aggregation")).toBeInTheDocument();
    expect(screen.getByText("COUNT of members")).toBeInTheDocument();
    expect(screen.getByText("No description")).toBeInTheDocument();
    const conditions = screen.getByTestId("graph-definition-conditions");
    expect(
      within(conditions).getByText("App affinity › Target = ?app"),
    ).toBeInTheDocument();
    expect(
      within(conditions).getByText("App affinity › Score >= ?minScore"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("graph-definition-sparql")).toHaveTextContent(
      `?member <${S}appAffinity> ?a .`,
    );
    const parameters = screen.getByTestId("graph-definition-parameters");
    expect(
      within(parameters).getByText("0 to 1, default 0.5, compared with >="),
    ).toBeInTheDocument();
  });

  it("names a segment that does not fit the builder Raw SPARQL (custom)", () => {
    const sparql = (
      mockStored!.segment.document.body as {
        sparql: { filters: Array<{ value: unknown }> };
      }
    ).sparql;
    sparql.filters[0].value = { var: "a" };
    renderPage();
    expect(screen.getByText("Raw SPARQL (custom)")).toBeInTheDocument();
    expect(screen.queryByTestId("graph-definition-conditions")).toBeNull();
  });

  it("lays the page out as a SQL metric's page: stacked sections in its order, no tabs", () => {
    renderPage();
    expect(screen.queryByRole("tablist")).toBeNull();
    const headings = screen
      .getAllByRole("heading")
      .map((h) => h.textContent ?? "");
    const order = [
      "appAffinityAtLeast",
      "Conditions and parameters",
      "SPARQL query",
      "Definition (JSON/YAML)",
    ].map((name) => headings.findIndex((h) => h.startsWith(name)));
    expect(order.every((at) => at >= 0)).toBe(true);
    expect([...order].sort((a, b) => a - b)).toEqual(order);
  });

  it("deletes the metric from its page: Delete beside Edit, its name typed, then the metrics list", async () => {
    renderPage();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Delete" }));
    await user.type(
      screen.getByPlaceholderText("appAffinityAtLeast"),
      "appAffinityAtLeast",
    );
    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/namespaces/ns-1/metrics",
      ),
    );
    expect(mockDel).toHaveBeenCalledWith(
      "/namespaces/ns-1/segments/appAffinityAtLeast",
    );
  });

  it("says the query shown is the console's preview, not the query Evaluate runs", () => {
    renderPage();
    expect(
      screen.getByText(
        "A preview the console builds from the definition, with parameter defaults filled in; a parameter with no default stays a variable. Evaluate builds and checks its own query, scoped to the source's graph, and the Evaluate page shows it with each answer. The body is shown as stored. Read-only.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Preview")).toBeInTheDocument();
  });

  it("shows a preview of the query, as the create preview writes it", async () => {
    renderPage();
    expect(screen.getByTestId("graph-definition-query").textContent).toBe(
      [
        `PREFIX : <${S}>`,
        "SELECT (COUNT(DISTINCT ?member) AS ?value) WHERE {",
        "  ?member a :Household .",
        "  ?member :appAffinity ?a .",
        "  ?a :target ?app .",
        "  ?a :score ?score .",
        "  FILTER (?score >= 0.5)",
        "}",
      ].join("\n"),
    );
  });

  it("shows the export route's own text for this one segment, byte for byte, in JSON and YAML", async () => {
    renderPage();
    const user = userEvent.setup();
    expect(
      (await screen.findByTestId("graph-definition-document")).textContent,
    ).toBe(ROUTE_TEXT.json);
    expect(mockGet).toHaveBeenCalledWith(
      "/namespaces/ns-1/export-metrics?documentFormat=coa-native&kind=segment&key=appAffinityAtLeast&as=json",
    );
    await user.click(screen.getByText("YAML"));
    await waitFor(() =>
      expect(screen.getByTestId("graph-definition-document").textContent).toBe(
        ROUTE_TEXT.yaml,
      ),
    );
    expect(mockGet).toHaveBeenCalledWith(
      "/namespaces/ns-1/export-metrics?documentFormat=coa-native&kind=segment&key=appAffinityAtLeast&as=yaml",
    );
  });

  it("keeps the line breaks of the query and definition text, with the shared stylesheet rules", async () => {
    renderPage();
    expect(await screen.findByTestId("graph-definition-document")).toHaveClass(
      "coa-definition-text",
    );
    expect(screen.getByTestId("graph-definition-sparql")).toHaveClass(
      "coa-definition-code",
    );
    // Vitest runs with `css: false`: read the stylesheet itself.
    const css = readFileSync(
      path.join(process.cwd(), "src/pages/pages.css"),
      "utf8",
    );
    expect(css).toMatch(
      /\.coa-definition-text\s*\{[^}]*white-space:\s*pre-wrap/,
    );
    expect(css).toMatch(
      /\.coa-definition-code\s*\{[^}]*white-space:\s*pre-wrap/,
    );
  });

  it("says in plain words that a graph metric other definitions use cannot be deleted", async () => {
    mockDel.mockRejectedValueOnce(
      new ApiError(409, "in_use", "The change cannot be completed"),
    );
    renderPage();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Delete" }));
    await user.type(
      screen.getByPlaceholderText("appAffinityAtLeast"),
      "appAffinityAtLeast",
    );
    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    expect(
      await within(dialog).findByText(
        "“appAffinityAtLeast” can't be deleted because other metric definitions use it. Remove it from them first.",
      ),
    ).toBeInTheDocument();
    expect(dialog.textContent).not.toContain("The change cannot be completed");
  });

  it("edits the metric in the graph form", async () => {
    renderPage();
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/namespaces/ns-1/graph-metrics/appAffinityAtLeast/edit",
    );
  });

  it("offers no Edit or Delete to a caller who may read the definition but not author metrics", () => {
    mockMayAuthor = false;
    renderPage();
    expect(screen.getByText("COUNT of members")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete" })).toBeNull();
  });

  it("says when the metric is not there", () => {
    mockStored = undefined;
    renderPage();
    expect(
      screen.getByText("Graph metric appAffinityAtLeast was not found."),
    ).toBeInTheDocument();
  });

  it("shows a caller who may not read definitions the metric's name and parameters, not an error", () => {
    mockStoredError = new ApiError(403, "FORBIDDEN", "User is not authorized");
    mockCatalog = {
      entities: [{ entityId: "household", name: "household" }],
      metrics: [],
      segments: [
        {
          segmentId: "appAffinityAtLeast",
          name: "appAffinityAtLeast",
          description: "Households with an affinity for an app",
          scope: { entityId: "household" },
          parameters: [{ name: "minScore", type: "number", default: "0.5" }],
          bodyKind: "sparql",
        },
      ],
    };
    renderPage();
    expect(screen.queryByText("User is not authorized")).toBeNull();
    expect(
      screen.getByTestId("graph-metric-definition-withheld"),
    ).toHaveTextContent(
      "Graph metric definitions are hidden for your role: you can see their names and parameters, not their queries.",
    );
    expect(
      screen.getByRole("heading", { name: "appAffinityAtLeast" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Households with an affinity for an app"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("graph-definition-parameters")).getByText(
        "minScore",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("graph-definition-sparql")).toBeNull();
    expect(screen.queryByTestId("graph-definition-document")).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
  });

  it.each([false, true])(
    "after export denial honors the scoped catalog (catalog read failed: %s)",
    (failed) => {
      if (failed) mockCatalogError = new Error("Catalog access denied");
      mockStoredError = new ApiError(403, "FORBIDDEN", "Export denied");
      mockCatalog = {
        entities: [],
        metrics: [],
        segments: [
          {
            segmentId: "appAffinityAtLeast",
            name: "Scoped metric",
            scope: {},
            body: {
              sparql: {
                memberVariable: "member",
                languageVersion: "1.0",
                pattern: [
                  {
                    s: { var: "member" },
                    p: "urn:readable",
                    o: { var: "value" },
                  },
                ],
              },
            },
          },
        ],
      };
      renderPage();
      if (failed) {
        expect(screen.getByText("Catalog access denied")).toBeInTheDocument();
        expect(screen.queryByTestId("graph-definition-sparql")).toBeNull();
      } else {
        expect(screen.getByTestId("graph-definition-sparql")).toHaveTextContent(
          "?member <urn:readable> ?value .",
        );
      }
      expect(
        screen.queryByTestId("graph-metric-definition-withheld"),
      ).toBeNull();
      expect(screen.queryByTestId("graph-definition-document")).toBeNull();
    },
  );

  it("says when the metric is not there for a caller who may not read definitions", () => {
    mockStoredError = new ApiError(403, "FORBIDDEN", "User is not authorized");
    mockCatalog = { entities: [], metrics: [], segments: [] };
    renderPage();
    expect(
      screen.getByText("Graph metric appAffinityAtLeast was not found."),
    ).toBeInTheDocument();
  });

  it("still shows another failure to read the definition as an error", () => {
    mockStoredError = new ApiError(
      503,
      "UNAVAILABLE",
      "the metric catalog is unavailable",
    );
    renderPage();
    expect(
      screen.getByText("the metric catalog is unavailable"),
    ).toBeInTheDocument();
  });
});
