// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * A metric whose SQL and source table were withheld for the caller's role must
 * say so in the Source and Expressions areas instead of rendering blanks that
 * look like a broken metric.
 */
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, it, expect, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MetricDetail } from "./MetricDetail";
import { ApiError } from "@components/ApiClientProvider";

const NOTICE =
  "Your role doesn't include access to this metric's source schema.";

// Stable reference, like React Query's cached data.
let mockData: { metric: Record<string, unknown> } | undefined;

let mockDeleteError: Error | null = null;
vi.mock("../api-hooks/use-metrics", () => ({
  useGetMetric: () => ({ data: mockData, isLoading: false, error: null }),
  useDeleteMetric: () => ({
    mutate: vi.fn(),
    reset: vi.fn(),
    isPending: false,
    isError: mockDeleteError !== null,
    error: mockDeleteError,
  }),
}));
vi.mock("../api-hooks/use-source-name-by-id", () => ({
  useSourceNameById: () => new Map([["ds-1", "Orders DB"]]),
}));

const mockGet = vi.hoisted(() => vi.fn(() => new Promise(() => {})));
vi.mock("@components/ApiClientProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@components/ApiClientProvider")>()),
  useApiClient: () => ({ get: mockGet }),
}));

let mockMayAuthor = true;
vi.mock("@api-hooks/use-authoring-access", () => ({
  useMayAuthor: () => mockMayAuthor,
}));

function renderDetail() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/namespaces/ns/metrics/revenue"]}>
        <Routes>
          <Route
            path="/namespaces/:namespaceId/metrics/:metricName"
            element={<MetricDetail />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const WITHHELD = {
  name: "revenue",
  description: "Total revenue",
  expression: { dialects: [] },
  dataSourceId: "ds-1",
  sourceTable: "",
};
const FULL = {
  name: "revenue",
  description: "Total revenue",
  expression: {
    dialects: [{ dialect: "TRINO", expression: "SELECT SUM(x) FROM t" }],
  },
  dataSourceId: "ds-1",
  sourceTable: "orders",
};

describe("MetricDetail withheld definition", () => {
  beforeEach(() => {
    mockMayAuthor = true;
    mockDeleteError = null;
    mockGet.mockClear();
  });

  it("shows the notice in Source and Expressions when the definition is withheld", () => {
    mockData = {
      metric: {
        name: "revenue",
        description: "Total revenue",
        expression: { dialects: [] },
        dataSourceId: "ds-1",
        sourceTable: "",
      },
    };
    renderDetail();
    // One notice, in Source; Expressions and the definition document only say it is withheld, so a screen reader
    // hears the notice once.
    const notices = screen.getAllByTestId("metric-source-withheld");
    expect(notices).toHaveLength(1);
    expect(notices[0]).toHaveTextContent(NOTICE);
    expect(screen.getAllByTestId("metric-withheld-line")).toHaveLength(2);
    expect(screen.getAllByText(NOTICE)).toHaveLength(1);
    // The non-withheld source fields still render.
    expect(screen.getByText("Orders DB")).toBeInTheDocument();
    expect(screen.queryByText("SQL Expression")).toBeNull();
  });

  it("renders the definition and no notice for a full-visibility caller", () => {
    mockData = {
      metric: {
        name: "revenue",
        description: "Total revenue",
        expression: {
          dialects: [{ dialect: "TRINO", expression: "SELECT SUM(x) FROM t" }],
        },
        dataSourceId: "ds-1",
        sourceTable: "orders",
      },
    };
    renderDetail();
    expect(screen.queryByTestId("metric-source-withheld")).toBeNull();
    expect(document.body.textContent).not.toContain(NOTICE);
    expect(screen.getByText("orders")).toBeInTheDocument();
    expect(screen.getByText("SELECT SUM(x) FROM t")).toBeInTheDocument();
  });

  it("offers no Edit or Delete to a caller who may not author metrics", () => {
    mockMayAuthor = false;
    mockData = { metric: FULL };
    renderDetail();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete" })).toBeNull();
  });

  it("offers no Edit for a withheld definition, which cannot be edited, but keeps Delete for an author", () => {
    mockData = { metric: WITHHELD };
    renderDetail();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    expect(
      screen
        .getAllByRole("button", { name: "Delete" })
        .filter((b) => !b.closest('[role="dialog"]')),
    ).toHaveLength(1);
  });

  it("says the definition document is withheld instead of loading it", () => {
    mockData = { metric: WITHHELD };
    const { container } = renderDetail();
    expect(screen.getByText("Definition (JSON/YAML)")).toBeInTheDocument();
    expect(screen.getAllByTestId("metric-source-withheld")).toHaveLength(1);
    expect(screen.getAllByTestId("metric-withheld-line")).toHaveLength(2);
    expect(screen.queryByTestId("metric-definition-document")).toBeNull();
    expect(container.querySelector('[class*="awsui_spinner"]')).toBeNull();
    expect(mockGet).not.toHaveBeenCalled();
  });

  it("loads the definition document for a full-visibility caller", () => {
    mockData = { metric: FULL };
    renderDetail();
    expect(mockGet).toHaveBeenCalled();
  });

  it("says in plain words that a metric other definitions use cannot be deleted", () => {
    mockData = { metric: FULL };
    mockDeleteError = new ApiError(
      409,
      "in_use",
      "Other objects depend on this one; remove those references first.",
    );
    renderDetail();
    expect(
      screen.getByText(
        "“revenue” can't be deleted because other metric definitions use it. Remove it from them first.",
      ),
    ).toBeInTheDocument();
  });

  it.each([
    ["may not author metrics", false, FULL],
    ["sees a withheld definition", true, WITHHELD],
  ])(
    "does not tell a caller who %s to edit the metric to link classes",
    (_who, mayAuthor, metric) => {
      mockMayAuthor = mayAuthor;
      mockData = { metric };
      renderDetail();
      expect(
        screen.getByText("No ontology classes linked."),
      ).toBeInTheDocument();
      expect(screen.queryByText(/Edit this metric/)).toBeNull();
    },
  );
});
