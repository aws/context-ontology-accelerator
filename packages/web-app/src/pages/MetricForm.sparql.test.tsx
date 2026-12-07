// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi } from "vitest";
import { MetricForm } from "./MetricForm";

vi.mock("../api-hooks/use-metrics", () => ({
  useGetMetric: () => ({ data: undefined }),
  useCreateMetric: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateMetric: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({
    data: {
      pages: [
        {
          items: [
            {
              sourceId: "g1",
              name: "affinity graph",
              status: "APPROVED",
              sourceSubType: "RDF_SPARQL",
            },
            {
              sourceId: "s1",
              name: "orders db",
              status: "APPROVED",
              sourceSubType: "GLUE_DATABASE",
            },
          ],
        },
      ],
    },
  }),
}));
const mockTables = vi.fn((_ns: string, _source: string) => ({
  data: { items: [] },
  isFetching: false,
}));
// The SQL builder's column list; these tests do not choose a table.
vi.mock("../api-hooks/use-get-source-table", () => ({
  useGetSourceTable: () => ({ data: undefined, isFetching: false }),
}));
vi.mock("../api-hooks/use-list-source-tables", () => ({
  useListSourceTables: (ns: string, source: string) => mockTables(ns, source),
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
  GraphMetricForm: ({
    dataSourceId,
    name,
    description,
  }: {
    dataSourceId: string;
    name: string;
    description: string;
  }) => (
    <div>
      graph form for {dataSourceId} named {name} described {description}
    </div>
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

async function chooseSource(label: string) {
  const user = userEvent.setup();
  await user.click(
    screen.getByRole("button", { name: /select a data source/i }),
  );
  await user.click(screen.getByText(label));
  return user;
}

describe("MetricForm with a graph (SPARQL) source", () => {
  it("an RDF_SPARQL source switches the create page to the graph form", async () => {
    renderCreate();
    const user = await chooseSource("affinity graph");
    await user.type(screen.getByLabelText("Name"), "streamflixFan");
    expect(
      screen.getByText(/^graph form for g1 named streamflixFan/),
    ).toBeInTheDocument();
    expect(screen.queryByText("Source table")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Create metric" }),
    ).not.toBeInTheDocument();
  });

  it("a SQL source keeps the SQL form", async () => {
    renderCreate();
    await chooseSource("orders db");
    expect(screen.getByText("Source table")).toBeInTheDocument();
    expect(screen.queryByText(/graph form/)).not.toBeInTheDocument();
    expect(
      within(document.body).getByRole("button", { name: "Create metric" }),
    ).toBeInTheDocument();
  });
});

describe("MetricForm hints", () => {
  it("the Return type hint and placeholder name the values the API documents (integer, decimal)", async () => {
    renderCreate();
    await chooseSource("orders db");
    expect(
      screen.getByText(
        'Data type of the value the metric returns, for example "integer" or "decimal".',
      ),
    ).toBeInTheDocument();
    expect(screen.getByPlaceholderText("decimal")).toBeInTheDocument();
    expect(
      screen.queryByPlaceholderText("xsd:decimal"),
    ).not.toBeInTheDocument();
  });
});

describe("MetricForm in graph mode", () => {
  it("never asks for the graph source's tables (it has none)", async () => {
    mockTables.mockClear();
    renderCreate();
    await chooseSource("affinity graph");
    expect(mockTables).not.toHaveBeenCalledWith("ns-1", "g1");
  });

  it("keeps the Description in graph mode, editable, with no warning", async () => {
    renderCreate();
    await chooseSource("affinity graph");
    const field = screen.getByPlaceholderText(
      "Total revenue from all orders in a calendar month",
    );
    expect(field).not.toHaveAttribute("readonly");
    expect(
      screen.queryByText(
        "A graph metric does not store a description yet: this text will not be saved.",
      ),
    ).not.toBeInTheDocument();
  });

  it("hands the typed Description to the graph form", async () => {
    renderCreate();
    const user = userEvent.setup();
    await user.type(
      screen.getByPlaceholderText(
        "Total revenue from all orders in a calendar month",
      ),
      "households that stream",
    );
    await chooseSource("affinity graph");
    expect(
      screen.getByText(/described households that stream/),
    ).toBeInTheDocument();
  });
});
