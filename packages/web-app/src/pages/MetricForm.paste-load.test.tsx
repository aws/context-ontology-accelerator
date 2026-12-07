// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, it, expect, vi } from "vitest";
import { MetricForm } from "./MetricForm";

/** The paste parser is loaded on demand; if its chunk can't be loaded, the dialog says so rather than loading forever. */

vi.mock("./definition-paste", () => {
  throw new Error("chunk failed to load");
});
vi.mock("../api-hooks/use-metrics", () => ({
  useGetMetric: () => ({ data: undefined, error: null }),
  useCreateMetric: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateMetric: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../api-hooks/use-graph-definitions", () => ({
  useStoredGraphMetric: () => ({ stored: undefined, loaded: false }),
}));
vi.mock("../api-hooks/use-evaluate-metrics", () => ({
  useEvaluateCatalog: () => ({ data: undefined }),
}));
vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({ data: { pages: [{ items: [] }] } }),
}));
vi.mock("../api-hooks/use-list-source-tables", () => ({
  useListSourceTables: () => ({ data: { items: [] }, isFetching: false }),
}));
vi.mock("../api-hooks/use-get-source-table", () => ({
  useGetSourceTable: () => ({ data: { columns: [] }, isFetching: false }),
}));
vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => ({ get: vi.fn() }),
}));
vi.mock("../services/ontology-engine", () => ({ searchEntities: vi.fn() }));

describe("MetricForm paste parser load failure", () => {
  it("says pasting is unavailable when the parser can't be loaded", async () => {
    const consoleError = vi
      .spyOn(console, "error")
      .mockImplementation(() => undefined);
    render(
      <MemoryRouter initialEntries={["/namespaces/ns-1/metrics/create"]}>
        <Routes>
          <Route
            path="/namespaces/:namespaceId/metrics/create"
            element={<MetricForm />}
          />
        </Routes>
      </MemoryRouter>,
    );
    await userEvent
      .setup()
      .click(
        screen.getByRole("button", { name: "Import or paste a definition" }),
      );
    expect(
      await screen.findByText(
        "Pasting is unavailable: the definition reader could not be loaded. Reload the page to try again.",
      ),
    ).toBeTruthy();
    expect(consoleError).toHaveBeenCalledWith(
      "MetricForm: the definition reader could not be loaded",
      expect.any(Error),
    );
    consoleError.mockRestore();
  });
});
