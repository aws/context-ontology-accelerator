// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, it, expect, vi } from "vitest";
import { MetricForm } from "./MetricForm";

/** Once Get returns a fragment metric's compiled SQL in expression.dialects, editing it stays a fragment
 *  edit. The fragment decides the mode; the compiled SQL is shown read-only and never blocks the save. */

const FRAGMENT = { memberKey: "h.household_id", subject: ["households"] };
const COMPILED = "SELECT COUNT(DISTINCT h.household_id) FROM households h";
const mockUpdate = vi.fn();

// One object for every render, as react-query keeps a query's data: a new object each render would re-run the
// form's load effect forever.
const GOT = {
  metric: {
    name: "appAffinity",
    description: "Households with an app affinity.",
    dataSourceId: "ds-glue",
    sourceTable: "households",
    fragment: FRAGMENT,
    expression: { dialects: [{ dialect: "TRINO", expression: COMPILED }] },
  },
};

// No compiled SQL, as an older server answers.
const GOT_BEFORE_C3 = {
  metric: { ...GOT.metric, expression: undefined },
};
let mockGot: typeof GOT | typeof GOT_BEFORE_C3 = GOT;

vi.mock("../api-hooks/use-metrics", () => ({
  useGetMetric: (_ns: string, name: string) => ({
    data: name ? mockGot : undefined,
    error: null,
  }),
  useCreateMetric: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateMetric: () => ({ mutate: mockUpdate, isPending: false }),
}));
// The graph lookups MetricForm makes on its graph-metric routes; idle on this SQL route.
vi.mock("../api-hooks/use-graph-definitions", () => ({
  useStoredGraphMetric: () => ({ stored: undefined, loaded: false }),
}));
vi.mock("../api-hooks/use-evaluate-metrics", () => ({
  useEvaluateCatalog: () => ({ data: undefined }),
}));
vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({ data: { pages: [{ items: [] }] } }),
}));
// The SQL builder's column list; these tests do not choose a table.
vi.mock("../api-hooks/use-get-source-table", () => ({
  useGetSourceTable: () => ({ data: undefined, isFetching: false }),
}));
vi.mock("../api-hooks/use-list-source-tables", () => ({
  useListSourceTables: () => ({ data: { items: [] }, isFetching: false }),
}));
vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => ({ get: vi.fn() }),
}));
vi.mock("../services/ontology-engine", () => ({ searchEntities: vi.fn() }));

function renderEdit() {
  render(
    <MemoryRouter
      initialEntries={["/namespaces/ns-1/metrics/appAffinity/edit"]}
    >
      <Routes>
        <Route
          path="/namespaces/:namespaceId/metrics/:metricName/edit"
          element={<MetricForm />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

describe("editing a fragment metric whose GET carries its compiled SQL", () => {
  it("shows the compiled SQL read-only, never in the expressions editor", () => {
    renderEdit();
    expect(screen.getByText("Compiled SQL")).toBeInTheDocument();
    expect(screen.getByText(COMPILED)).toBeInTheDocument();
    expect(screen.queryByDisplayValue(COMPILED)).toBeNull();
    expect(screen.queryByRole("button", { name: "Add dialect" })).toBeNull();
  });

  it("saves as the fragment metric: the fragment unchanged, no expression, no refusal", async () => {
    renderEdit();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(screen.queryByText(/cannot also have a SQL expression/)).toBeNull();
    expect(mockUpdate).toHaveBeenCalledTimes(1);
    const input = mockUpdate.mock.calls[0][0] as Record<string, unknown>;
    expect(input.fragment).toEqual(FRAGMENT);
    expect(input).not.toHaveProperty("expression");
  });
});

describe("editing a fragment metric on a server that returns no compiled SQL", () => {
  it("shows no empty Compiled SQL box and still saves the fragment alone", async () => {
    mockGot = GOT_BEFORE_C3;
    mockUpdate.mockReset();
    renderEdit();
    expect(screen.queryByText("Compiled SQL")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    const input = mockUpdate.mock.calls[0][0] as Record<string, unknown>;
    expect(input.fragment).toEqual(FRAGMENT);
    expect(input).not.toHaveProperty("expression");
    mockGot = GOT;
  });
});

it("describes a parameterized SQL metric and the form's metadata-only save", () => {
  mockGot = GOT;
  renderEdit();
  expect(screen.getByText("Parameterized SQL metric")).toBeInTheDocument();
  expect(
    screen.getByText(
      "This metric's member definition, parameters and dimensions are read-only here. Saving updates its metadata. Use the metrics API to change the definition.",
    ),
  ).toBeInTheDocument();
  expect(screen.queryByText("Fragment metric")).not.toBeInTheDocument();
});
