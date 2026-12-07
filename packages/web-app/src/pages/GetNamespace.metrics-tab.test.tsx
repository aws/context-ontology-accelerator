// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, it, expect, vi } from "vitest";
import { GetNamespace } from "./GetNamespace";
import { SCHEMA_MEASURES } from "../../tests/helpers/mixed-catalog";
import {
  RuntimeConfigContext,
  type RuntimeContext,
} from "../components/RuntimeContext";

/** The namespace page's Metrics tab counts and lists every kind of metric the metrics page shows: the metric
 *  store's SQL metrics, the graph metrics and the governed metrics (the last two from the Evaluate catalog). */

vi.mock("../api-hooks/use-get-namespace", () => ({
  useGetNamespace: () => ({
    data: {
      namespace: {
        namespaceId: "ns-1",
        name: "graph-ns",
        displayName: "Graph namespace",
        status: "ACTIVE",
        owner: "admin@example.com",
        sourceCount: 1,
        createdAt: "2026-01-01T00:00:00Z",
        updatedAt: "2026-05-01T00:00:00Z",
      },
    },
    isLoading: false,
    error: null,
  }),
}));
vi.mock("../api-hooks/use-update-namespace", () => ({
  useUpdateNamespace: () => ({ mutate: vi.fn(), isPending: false }),
}));
const GRAPH_SOURCE = {
  sourceId: "affinity_graph",
  name: "affinity_graph",
  status: "APPROVED",
  sourceSubType: "RDF_SPARQL",
};
let sourceItems: Record<string, unknown>[] = [GRAPH_SOURCE];
vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({
    data: { pages: [{ items: sourceItems }] },
    isLoading: false,
    error: null,
  }),
}));
const refetchMetrics = vi.fn();
const refetchCatalog = vi.fn();
let catalogError: Error | null = null;
let mixedCatalog: Record<string, unknown> | null = null;
let mixedMetrics: unknown[] | null = null;

vi.mock("../api-hooks/use-metrics", () => ({
  useListMetrics: () => ({
    data: {
      pages: [
        {
          metrics: mixedMetrics ?? [
            {
              name: "total_revenue",
              description: "Revenue",
              dataSourceId: "s1",
              sourceTable: "orders",
            },
          ],
        },
      ],
    },
    isLoading: false,
    error: null,
    refetch: refetchMetrics,
    isFetching: false,
  }),
}));
vi.mock("../api-hooks/use-evaluate-metrics", () => ({
  useEvaluateCatalog: () => ({
    refetch: refetchCatalog,
    isFetching: false,
    ...(catalogError
      ? { data: CATALOG.data, isLoading: false, error: catalogError }
      : mixedCatalog
        ? { data: mixedCatalog, isLoading: false, error: null }
        : CATALOG),
  }),
}));
const CATALOG = {
  data: {
    segments: [
      {
        segmentId: "seg-1",
        name: "appAffinity",
        description: "Households with an app affinity",
        scope: { entityId: "household" },
        parameters: [],
        body: { sparql: { text: "?member ?p ?o" } },
      },
      {
        segmentId: "seg-sql",
        name: "sqlSegment",
        scope: { dataset: "orders" },
        parameters: [],
        body: { sql: { text: "1 = 1" } },
      },
    ],
    metrics: [
      {
        metricId: "m-1",
        name: "score_avg",
        description: "The average score",
        measure: { agg: "AVG" },
      },
    ],
    entities: [],
  },
  isLoading: false,
  error: null,
};
vi.mock("../components/ApiClientProvider", () => ({
  useApiClient: () => ({ get: vi.fn().mockResolvedValue([]) }),
}));
vi.mock("../services/ontology-engine", () => ({
  listOntologies: vi.fn().mockResolvedValue([]),
}));
vi.mock("@coa/control-plane-client", () => ({
  NamespaceStatus: { ACTIVE: "ACTIVE" },
  SourceStatus: { APPROVED: "APPROVED" },
  SourceType: { DATABASE: "DATABASE", DOCUMENTS: "DOCUMENTS" },
  VkgHealthStatus: { UNKNOWN: "UNKNOWN" },
}));

const RUNTIME_CONFIG: RuntimeContext = {
  region: "us-east-1",
  authority: "https://issuer.example.com",
  clientId: "client-abc",
  oidcConfig: {
    authority: "https://issuer.example.com",
    clientId: "client-abc",
  },
};

const wrapperWith =
  (config: RuntimeContext) =>
  ({ children }: { children: React.ReactNode }) => (
    <RuntimeConfigContext.Provider value={config}>
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/namespaces/ns-1"]}>
          <Routes>
            <Route path="/namespaces/:namespaceId" element={children} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </RuntimeConfigContext.Provider>
  );

const wrapper = wrapperWith(RUNTIME_CONFIG);

describe("the namespace page's Metrics tab", () => {
  beforeEach(() => {
    sourceItems = [GRAPH_SOURCE];
    catalogError = null;
    mixedCatalog = null;
    mixedMetrics = null;
    refetchMetrics.mockReset();
    refetchCatalog.mockReset();
  });

  const openTab = async () => {
    render(<GetNamespace />, { wrapper });
    await userEvent.click(screen.getByRole("tab", { name: /metrics/i }));
    return screen.getByRole("table");
  };

  it("lists a graph metric whose query is withheld exactly once", async () => {
    mixedCatalog = {
      entities: [],
      metrics: [],
      segments: [
        {
          segmentId: "withheld-id",
          name: "hidden_graph",
          scope: { entityId: "household" },
          parameters: [{ name: "minScore", type: "number" }],
          bodyKind: "sparql",
        },
      ],
    };
    const table = await openTab();
    expect(
      screen.getByRole("heading", { name: /Metrics \(2\)/ }),
    ).toBeInTheDocument();
    const links = within(table).getAllByRole("link", { name: "hidden_graph" });
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAttribute(
      "href",
      "/namespaces/ns-1/graph-metrics/withheld-id",
    );
    expect(within(table).getByText("Graph metric")).toBeInTheDocument();
    expect(table).not.toHaveTextContent("?member");
  });

  it.each(SCHEMA_MEASURES)(
    "lists SQL and aggregate metrics once when schema is $schema",
    async ({ rawMeasure, fragmentMeasure, sparqlMeasure }) => {
      mixedMetrics = [{ name: "raw_total" }, { name: "fragment_total" }];
      mixedCatalog = {
        entities: [],
        segments: [],
        metrics: [
          { metricId: "raw", name: "raw_total", measure: rawMeasure },
          {
            metricId: "fragment",
            name: "fragment_total",
            measure: fragmentMeasure,
          },
          {
            metricId: "later",
            name: "next_page_total",
            measure: fragmentMeasure,
          },
          {
            metricId: "graph-aggregate",
            name: "graph_avg",
            measure: { agg: "AVG" },
          },
          {
            metricId: "relational-aggregate",
            name: "relational_avg",
            dataset: "orders",
            measure: { agg: "AVG", field: "orders.amount" },
          },
          {
            metricId: "raw-sparql",
            name: "stored_query",
            measure: sparqlMeasure,
          },
        ],
      };
      const table = await openTab();
      expect(
        screen.getByRole("heading", { name: /Metrics \(6\)/ }),
      ).toBeInTheDocument();
      for (const name of [
        "raw_total",
        "fragment_total",
        "graph_avg",
        "relational_avg",
        "stored_query",
      ]) {
        expect(within(table).getAllByRole("link", { name })).toHaveLength(1);
      }
      expect(
        within(table).getByRole("link", { name: "next_page_total" }),
      ).toHaveAttribute("href", "/namespaces/ns-1/metrics/next_page_total");
      expect(within(table).getAllByText("SQL metric")).toHaveLength(3);
      expect(within(table).getAllByText("Aggregate metric")).toHaveLength(2);
      expect(within(table).getByText("SPARQL query")).toBeInTheDocument();
    },
  );

  it("counts the SQL, graph and governed metrics the metrics page shows", async () => {
    await openTab();
    expect(
      screen.getByRole("heading", { name: /Metrics \(3\)/ }),
    ).toBeInTheDocument();
  });

  it("says each metric's kind, and links each name to where it is shown", async () => {
    const table = await openTab();
    const row = (name: string) =>
      within(table).getByRole("link", { name }).closest("tr")!;
    expect(row("total_revenue")).toHaveTextContent("SQL metric");
    expect(row("appAffinity")).toHaveTextContent("Graph metric");
    expect(row("score_avg")).toHaveTextContent("Aggregate metric");
    expect(
      within(table).getByRole("link", { name: "total_revenue" }),
    ).toHaveAttribute("href", "/namespaces/ns-1/metrics/total_revenue");
    expect(
      within(table).getByRole("link", { name: "appAffinity" }),
    ).toHaveAttribute("href", "/namespaces/ns-1/graph-metrics/seg-1");
    // A governed metric has no page of its own: its name opens the metrics page, which lists it.
    expect(
      within(table).getByRole("link", { name: "score_avg" }),
    ).toHaveAttribute("href", "/namespaces/ns-1/metrics");
    expect(within(table).queryByText("sqlSegment")).toBeNull();
  });

  it("says the graph and governed metrics could not be read when the catalog fails, and counts only the SQL metrics", async () => {
    catalogError = new Error("Service Unavailable");
    await openTab();
    expect(
      screen.getByText(
        "The graph metrics could not be read: Service Unavailable. Only the SQL metrics are listed.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: /Metrics \(1\)/ }),
    ).toBeInTheDocument();
  });

  it("says nothing about graph metrics when the catalog fails in a namespace with no graph source", async () => {
    sourceItems = [
      {
        sourceId: "orders",
        name: "orders",
        status: "APPROVED",
        sourceSubType: "GLUE_TABLE",
      },
    ];
    catalogError = new Error("Service Unavailable");
    await openTab();
    expect(
      screen.queryByText(/The graph metrics could not be read/),
    ).not.toBeInTheDocument();
  });

  it("reads both the metric store and the catalog again on Refresh", async () => {
    await openTab();
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(refetchMetrics).toHaveBeenCalledTimes(1);
    expect(refetchCatalog).toHaveBeenCalledTimes(1);
  });
});
