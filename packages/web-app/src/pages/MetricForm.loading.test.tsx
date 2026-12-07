// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MetricForm } from "./MetricForm";

const update = vi.fn();
let data: { metric: Record<string, unknown> } | undefined;
let error: Error | null;

vi.mock("../api-hooks/use-metrics", () => ({
  useGetMetric: () => ({ data, error, isLoading: !data && !error }),
  useCreateMetric: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateMetric: () => ({ mutate: update, isPending: false }),
}));
vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({ data: { pages: [{ items: [] }] } }),
}));
vi.mock("../api-hooks/use-list-source-tables", () => ({
  useListSourceTables: () => ({ data: { items: [] }, isFetching: false }),
}));
vi.mock("../api-hooks/use-get-source-table", () => ({
  useGetSourceTable: () => ({ data: undefined }),
}));
vi.mock("../api-hooks/use-evaluate-metrics", () => ({
  useEvaluateCatalog: () => ({ data: undefined }),
}));
vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => ({ get: vi.fn() }),
}));
vi.mock("../services/ontology-engine", () => ({
  searchEntities: vi.fn().mockResolvedValue([]),
}));

function form(path = "/namespaces/ns/metrics/revenue") {
  return (
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route
            path="/namespaces/:namespaceId/metrics/:metricName"
            element={<MetricForm />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

describe("MetricForm waits for the record before saving edits", () => {
  beforeEach(() => {
    update.mockReset();
    data = undefined;
    error = null;
  });

  it("disables Save changes while the record is loading", () => {
    render(form());
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  });

  it("an early click causes no validation error and saving works after the record arrives", () => {
    const view = render(form());
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(screen.queryByText("Name is required")).not.toBeInTheDocument();
    expect(update).not.toHaveBeenCalled();

    data = {
      metric: {
        name: "revenue",
        description: "Total revenue",
        dataSourceId: "ds-1",
        sourceTable: "orders",
        expression: {
          dialects: [
            { dialect: "TRINO", expression: "SELECT SUM(x) FROM orders" },
          ],
        },
      },
    };
    view.rerender(form());
    expect(screen.getByDisplayValue("revenue")).toBeInTheDocument();
    const save = screen.getByRole("button", { name: "Save changes" });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    expect(update).toHaveBeenCalledTimes(1);
    expect(update).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "revenue",
        description: "Total revenue",
        dataSourceId: "ds-1",
        sourceTable: "orders",
      }),
      expect.anything(),
    );
  });

  it("keeps Save changes disabled if loading fails without a record", () => {
    error = new Error("record unavailable");
    render(form());
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  });

  it("still permits creating a new metric without an existing record", () => {
    render(form("/namespaces/ns/metrics/create"));
    expect(screen.getByRole("button", { name: "Create metric" })).toBeEnabled();
  });
});
