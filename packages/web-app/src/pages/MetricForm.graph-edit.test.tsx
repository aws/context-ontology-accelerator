// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi } from "vitest";
import definition from "@test-fixtures/definition-text.json";
import { MetricForm } from "./MetricForm";

const STORED = {
  segment: definition.entry,
  entity: { kind: "entity", key: "household", document: { name: "household" } },
  dataSourceId: "g1",
};
let mockLegacyError: Error | null = null;

vi.mock("../api-hooks/use-metrics", () => ({
  useGetMetric: () => ({ data: undefined, error: mockLegacyError }),
  useCreateMetric: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateMetric: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../api-hooks/use-graph-definitions", () => ({
  useStoredGraphMetric: (_ns: string, segmentId: string) =>
    segmentId
      ? { stored: STORED, loaded: true, isLoading: false, error: null }
      : { stored: undefined, loaded: false, isLoading: false, error: null },
}));
vi.mock("../api-hooks/use-evaluate-metrics", () => ({
  useEvaluateCatalog: (ns: string) => ({
    data: ns
      ? {
          entities: [],
          metrics: [],
          segments: [
            {
              segmentId: "appAffinityAtLeast",
              name: "appAffinityAtLeast",
              scope: { entityId: "household" },
              body: { sparql: {} },
            },
          ],
        }
      : undefined,
  }),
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
          ],
        },
      ],
    },
  }),
}));
// The SQL builder's column list; these tests do not choose a table.
vi.mock("../api-hooks/use-get-source-table", () => ({
  useGetSourceTable: () => ({ data: undefined, isFetching: false }),
}));
vi.mock("../api-hooks/use-list-source-tables", () => ({
  useListSourceTables: () => ({ data: { items: [] }, isFetching: false }),
}));
vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => ({ post: vi.fn(), get: vi.fn() }),
}));
vi.mock("../services/ontology-engine", () => ({ searchEntities: vi.fn() }));
vi.mock("./GraphMetricForm", () => ({
  GraphMetricForm: ({
    dataSourceId,
    name,
    stored,
  }: {
    dataSourceId: string;
    name: string;
    stored?: { segment: { key: string } };
  }) => (
    <div>
      graph form for {dataSourceId} named {name} editing{" "}
      {stored?.segment.key ?? "nothing"}
    </div>
  ),
}));

function renderAt(path: string) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route
            path="/namespaces/:namespaceId/metrics/:metricName/edit"
            element={<MetricForm />}
          />
          <Route
            path="/namespaces/:namespaceId/graph-metrics/:segmentId/edit"
            element={<MetricForm />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("editing a graph (SPARQL) metric", () => {
  it("opens the graph form prefilled from the stored segment, never the SQL fields", async () => {
    renderAt("/namespaces/ns-1/graph-metrics/appAffinityAtLeast/edit");
    expect(
      await screen.findByText(
        "graph form for g1 named appAffinityAtLeast editing appAffinityAtLeast",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Edit appAffinityAtLeast")).toBeInTheDocument();
    expect(
      screen.queryByLabelText("Display label (optional)"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Source table")).toBeNull();
    expect(screen.queryByText("Expressions")).toBeNull();
    expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull(); // the graph form has its own
  });

  it("sends a SPARQL metric's name on the SQL edit route to the graph form", async () => {
    mockLegacyError = new Error("metric not found");
    renderAt("/namespaces/ns-1/metrics/appAffinityAtLeast/edit");
    expect(
      await screen.findByText(/editing appAffinityAtLeast/),
    ).toBeInTheDocument();
    expect(
      screen.queryByLabelText("Display label (optional)"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Source table")).toBeNull();
    mockLegacyError = null;
  });
});
