// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Create metric shows only the fields that apply to the workspace's kind. A workspace whose sources are all
 * graph (RDF_SPARQL) is a graph workspace; one with no graph source is a SQL workspace; a mixed one asks for the data
 * source first and shows a kind's fields only once its source is chosen.
 */

import React from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { MetricForm } from "./MetricForm";

const GRAPH = {
  sourceId: "g1",
  name: "affinity graph",
  status: "APPROVED",
  sourceSubType: "RDF_SPARQL",
};
const GRAPH_2 = { ...GRAPH, sourceId: "g2", name: "second graph" };
const SQL = {
  sourceId: "s1",
  name: "orders db",
  status: "APPROVED",
  sourceSubType: "GLUE_DATABASE",
};

let mockSources: Array<Record<string, string>> = [];

vi.mock("../api-hooks/use-metrics", () => ({
  useGetMetric: () => ({ data: undefined }),
  useCreateMetric: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateMetric: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({ data: { pages: [{ items: mockSources }] } }),
}));
// The SQL builder's column list; these tests do not choose a table.
vi.mock("../api-hooks/use-get-source-table", () => ({
  useGetSourceTable: () => ({ data: undefined, isFetching: false }),
}));
vi.mock("../api-hooks/use-list-source-tables", () => ({
  useListSourceTables: () => ({ data: { items: [] }, isFetching: false }),
}));
vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => ({
    post: vi.fn(),
    get: vi.fn(),
    put: vi.fn(),
    del: vi.fn(),
  }),
}));
vi.mock("../services/ontology-engine", () => ({ searchEntities: vi.fn() }));
vi.mock("./GraphMetricForm", () => ({
  GraphMetricForm: ({ dataSourceId }: { dataSourceId: string }) => (
    <div>graph form for [{dataSourceId}]</div>
  ),
}));

function renderCreate() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/namespaces/ns-1/metrics/create"]}>
        <Routes>
          <Route
            path="/namespaces/:namespaceId/metrics/create"
            element={<MetricForm />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

// The SQL definition is headed "Definition", with its Aggregation and Raw SQL modes.
const SQL_ONLY = [
  "Display label (optional)",
  "Source table",
  "Definition",
  "Raw SQL",
  "Synonyms",
  "Instructions",
];

function expectNoSqlFields() {
  for (const text of SQL_ONLY)
    expect(screen.queryByText(text)).not.toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Create metric" }),
  ).not.toBeInTheDocument();
}

describe("Create metric shows only the fields of the workspace's kind", () => {
  beforeEach(() => {
    mockSources = [];
  });

  it("a graph workspace shows no SQL field before or after its source is chosen", async () => {
    mockSources = [GRAPH, GRAPH_2];
    renderCreate();
    expectNoSqlFields();
    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: /select a data source/i }),
    );
    await user.click(screen.getByText("second graph"));
    expect(screen.getByText("graph form for [g2]")).toBeInTheDocument();
    expectNoSqlFields();
  });

  it("a SQL workspace shows the SQL fields and never the graph form", () => {
    mockSources = [SQL];
    renderCreate();
    for (const text of SQL_ONLY)
      expect(screen.getByText(text)).toBeInTheDocument();
    expect(screen.queryByText(/graph form/)).not.toBeInTheDocument();
  });

  it("a mixed workspace asks for the data source before showing either kind's fields", async () => {
    mockSources = [GRAPH, SQL];
    renderCreate();
    expectNoSqlFields();
    expect(screen.queryByText(/graph form/)).not.toBeInTheDocument();
    expect(screen.getByText("Data source")).toBeInTheDocument();
    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: /select a data source/i }),
    );
    await user.click(screen.getByText("orders db"));
    for (const text of SQL_ONLY)
      expect(screen.getByText(text)).toBeInTheDocument();
  });
});

describe("graph metric display labels", () => {
  it("hides the unsupported label for graph metrics and preserves a draft SQL label across source changes", async () => {
    mockSources = [GRAPH, SQL];
    renderCreate();
    const user = userEvent.setup();
    const choose = async (name: string) => {
      await user.click(
        screen.getByRole("button", {
          name: /select a data source|orders db|affinity graph/i,
        }),
      );
      await user.click(screen.getByText(name));
    };
    await choose("orders db");
    const label = screen.getByLabelText("Display label (optional)");
    await user.type(label, "Order total");
    await choose("affinity graph");
    expect(
      screen.queryByLabelText("Display label (optional)"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("graph form for [g1]")).toBeInTheDocument();
    await choose("orders db");
    expect(screen.getByLabelText("Display label (optional)")).toHaveValue(
      "Order total",
    );
  });
});
