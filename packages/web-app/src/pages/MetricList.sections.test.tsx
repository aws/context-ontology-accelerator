// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import userEvent from "@testing-library/user-event";
import { act, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithAppProviders } from "../../tests/helpers/render";
import { GraphMetricsSection } from "./GraphMetricsSection";
import { GovernedMetricsSection } from "./GovernedMetricsSection";
import { MetricList } from "./MetricList";
import { GovernedDeleteModal } from "./GovernedDeleteModal";
import { SCHEMA_MEASURES } from "../../tests/helpers/mixed-catalog";

/** The metrics page of a graph namespace: three sections, one per store, each saying where its metrics come from;
 *  an empty one is a single line, after the sections that have metrics (the metric store's stays first, with the
 *  page's actions). */
const idle = {
  mutate: vi.fn(),
  reset: vi.fn(),
  isPending: false,
  isError: false,
};
let mockCatalog: Record<string, unknown> | undefined = {};
let mockMetrics: unknown[] = [];
let mayAuthor = true;
vi.mock("@api-hooks/use-authoring-access", () => ({
  useMayAuthor: () => mayAuthor,
}));
let mockCatalogError: Error | null = null;
const sqlRefetch = vi.fn();
const catalogRefetch = vi.fn();
vi.mock("../api-hooks/use-metrics", () => ({
  useListMetrics: () => ({
    data: { pages: [{ metrics: mockMetrics, nextToken: undefined }] },
    isLoading: false,
    error: null,
    refetch: sqlRefetch,
    isFetching: false,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: vi.fn(),
  }),
  useImportOsiFile: () => idle,
  useExportOsi: () => idle,
  useGetImportJob: () => ({ data: undefined }),
  useBulkDeleteMetrics: () => idle,
}));
vi.mock("../api-hooks/use-interchange", () => ({
  useExportOssie: () => idle,
  useImportInterchangeFile: () => idle,
}));
vi.mock("../api-hooks/use-evaluate-metrics", () => ({
  useEvaluateCatalog: () => ({
    data: mockCatalog,
    isLoading: false,
    error: mockCatalogError,
    refetch: catalogRefetch,
  }),
}));
const GRAPH_SOURCE = {
  sourceId: "affinity_graph",
  name: "affinity_graph",
  sourceSubType: "RDF_SPARQL",
};
let mockSources: Record<string, unknown>[] = [GRAPH_SOURCE];
vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({
    data: { pages: [{ items: mockSources }] },
  }),
}));
vi.mock("../api-hooks/use-source-name-by-id", () => ({
  useSourceNameById: () => new Map(),
}));
vi.mock("../api-hooks/use-graph-metric", () => ({
  useDeleteGovernedObject: () => idle,
}));

const GRAPH = {
  segmentId: "seg-1",
  name: "appAffinity",
  scope: { entityId: "household" },
  parameters: [],
  body: { sparql: { text: "?member ?p ?o" } },
};
const GOVERNED = {
  metricId: "m-1",
  name: "score_avg",
  measure: { agg: "AVG" },
};

const renderList = () => renderWithAppProviders(<MetricList />);
const headings = () =>
  screen
    .getAllByRole("heading")
    .map((h) => h.textContent ?? "")
    .filter((h) =>
      /^(SQL metrics|Metrics|Graph metrics|Aggregate metrics)/.test(h),
    )
    .map((h) => h.replace(/\s*\(\d+\+?\)$/, ""));

beforeEach(() => {
  mayAuthor = true;
  mockSources = [GRAPH_SOURCE];
  mockMetrics = [];
  mockCatalogError = null;
  sqlRefetch.mockClear();
  catalogRefetch.mockClear();
});

describe("metric listings in a mixed namespace", () => {
  it.each(SCHEMA_MEASURES)(
    "lists each metric once with $schema schema",
    ({ rawMeasure, fragmentMeasure, sparqlMeasure }) => {
      mockMetrics = [
        {
          name: "raw_total",
          dataSourceId: "sql-source",
          sourceTable: "orders",
        },
        {
          name: "fragment_total",
          dataSourceId: "sql-source",
          sourceTable: "orders",
        },
      ];
      mockCatalog = {
        entities: [],
        segments: [GRAPH],
        metrics: [
          { metricId: "raw", name: "raw_total", measure: rawMeasure },
          {
            metricId: "fragment",
            name: "fragment_total",
            measure: fragmentMeasure,
          },
          GOVERNED,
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
      renderList();
      for (const name of [
        "raw_total",
        "fragment_total",
        "score_avg",
        "relational_avg",
        "stored_query",
      ]) {
        expect(screen.getAllByText(name)).toHaveLength(1);
      }
      const aggregates = within(
        screen.getByRole("table", { name: "Aggregate metrics" }),
      );
      expect(aggregates.queryByText("raw_total")).not.toBeInTheDocument();
      expect(aggregates.queryByText("fragment_total")).not.toBeInTheDocument();
      expect(aggregates.getByText("score_avg")).toBeInTheDocument();
      expect(aggregates.getByText("relational_avg")).toBeInTheDocument();
      expect(aggregates.getByText("stored_query")).toBeInTheDocument();
      expect(aggregates.getByText("SPARQL query")).toBeInTheDocument();
    },
  );

  it.each([
    [
      "puts empty graph and aggregate sections last when the catalog holds only SQL metrics",
      {
        metrics: [{ name: "raw_total" }],
        segments: [],
        catalogMetrics: [
          { metricId: "raw", name: "raw_total", measure: { sqlStatement: {} } },
        ],
        text: "No aggregate metrics in this namespace yet.",
      },
    ],
    [
      "counts schema-withheld graph metrics when ordering the populated sections",
      {
        metrics: [],
        segments: [
          {
            segmentId: "hidden",
            name: "hidden_graph",
            scope: { entityId: "household" },
            bodyKind: "sparql",
          },
        ],
        catalogMetrics: [GOVERNED],
        text: "hidden_graph",
      },
    ],
  ])("%s", (_title, { metrics, segments, catalogMetrics, text }) => {
    mockMetrics = metrics;
    mockCatalog = { entities: [], segments, metrics: catalogMetrics };
    renderList();
    expect(headings()).toEqual([
      "SQL metrics",
      "Graph metrics",
      "Aggregate metrics",
    ]);
    expect(screen.getByText(text)).toBeInTheDocument();
  });
});

describe("the metrics page's three sections", () => {
  beforeEach(() => {
    mockCatalog = { entities: [], segments: [GRAPH], metrics: [GOVERNED] };
  });

  it("says where each section's metrics come from and how they differ", () => {
    renderList();
    expect(
      screen.getByText(/SQL metrics: each one a SELECT/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Graph metrics: each one counts/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Aggregate metrics: COUNT/)).toBeInTheDocument();
  });

  it.each([
    [
      "an empty graph section",
      { segments: [], metrics: [GOVERNED] },
      ["SQL metrics", "Aggregate metrics", "Graph metrics"],
      "No graph metrics in this namespace yet.",
    ],
    [
      "an empty governed section",
      { segments: [GRAPH], metrics: [] },
      ["SQL metrics", "Graph metrics", "Aggregate metrics"],
      "No aggregate metrics in this namespace yet.",
    ],
  ])(
    "puts %s after the ones with metrics, as one line",
    (_name, catalog, order, line) => {
      mockCatalog = { entities: [], ...catalog };
      renderList();
      expect(headings()).toEqual(order);
      expect(screen.getByText(line)).toBeInTheDocument();
    },
  );
});

describe("metric terminology", () => {
  it.each([
    {
      name: "filled graph workspace",
      catalog: { segments: [GRAPH], metrics: [GOVERNED] },
    },
    {
      name: "empty graph workspace",
      catalog: { segments: [], metrics: [] },
    },
  ])("has no governed metric wording in $name", ({ catalog }) => {
    mockCatalog = { entities: [], ...catalog };
    const { container } = renderList();
    expect(container).not.toHaveTextContent(/governed/i);
    for (const element of container.querySelectorAll("[aria-label]")) {
      expect(element.getAttribute("aria-label")).not.toMatch(/governed/i);
    }
  });

  it.each<{ kind: "metric" | "segment" }>([
    { kind: "metric" },
    { kind: "segment" },
  ])("has no governed wording in the $kind delete dialog", ({ kind }) => {
    const { container } = renderWithAppProviders(
      <GovernedDeleteModal
        namespaceId="ns-1"
        kind={kind}
        id="metric-id"
        name="score"
        onClose={vi.fn()}
        onDeleted={vi.fn()}
      />,
    );
    // Cloudscape renders the visible dialog into a portal.
    expect(container.ownerDocument.body).not.toHaveTextContent(/governed/i);
  });
});

describe.each([
  {
    Section: GraphMetricsSection,
    name: GRAPH.name,
    action: "Delete graph metric",
  },
  {
    Section: GovernedMetricsSection,
    name: GOVERNED.name,
    action: "Delete metric",
  },
])("pending deletion of $name", ({ Section, name, action }) => {
  it.each(["revocation", "disappearance", "namespace"])(
    "forgets the confirmation after %s",
    async (change) => {
      const catalog = { entities: [], segments: [GRAPH], metrics: [GOVERNED] };
      mockCatalog = catalog;
      let namespace = "first";
      let refresh: () => void;
      function Subject() {
        const [, rerender] = React.useReducer((n: number) => n + 1, 0);
        refresh = rerender;
        return <Section namespaceId={namespace} />;
      }
      renderWithAppProviders(<Subject />);
      await userEvent.click(
        screen.getByRole("radio", { name: `Select ${name}` }),
      );
      await userEvent.click(screen.getByRole("button", { name: action }));
      const dialog = within(screen.getByRole("dialog"));
      await userEvent.type(dialog.getByRole("textbox"), name);
      expect(dialog.getByRole("button", { name: "Delete" })).toBeEnabled();

      if (change === "revocation") mayAuthor = false;
      if (change === "disappearance")
        mockCatalog = { entities: [], segments: [], metrics: [] };
      if (change === "namespace") namespace = "second";
      act(() => refresh());
      expect(screen.queryByRole("dialog")).toBeNull();
      mayAuthor = true;
      mockCatalog = catalog;
      namespace = "first";
      act(() => refresh());
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(screen.getByRole("button", { name: action })).toBeDisabled();
    },
  );
});

describe("catalog read failures", () => {
  it.each([
    { name: "missing catalog", catalog: undefined },
    {
      name: "previous catalog data",
      catalog: { entities: [], segments: [GRAPH], metrics: [GOVERNED] },
    },
  ])(
    "shows errors without claiming empty sections with $name",
    async ({ catalog }) => {
      mockCatalog = catalog;
      mockCatalogError = new Error("catalog unavailable");
      renderList();
      expect(
        screen.getAllByText(
          "The graph metrics could not be read: catalog unavailable. Only the SQL metrics are listed.",
        ),
      ).toHaveLength(1);
      expect(
        screen.queryByText("No graph metrics in this namespace yet."),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByText("No aggregate metrics in this namespace yet."),
      ).not.toBeInTheDocument();
      for (const name of ["Graph metrics", "Aggregate metrics"]) {
        expect(screen.queryByRole("heading", { name })).not.toBeInTheDocument();
      }
      await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
      expect(sqlRefetch).toHaveBeenCalledTimes(1);
      expect(catalogRefetch).toHaveBeenCalledTimes(1);
    },
  );

  it("says nothing about graph metrics in a namespace with no graph source", () => {
    mockSources = [
      { sourceId: "orders", name: "orders", sourceSubType: "GLUE_TABLE" },
    ];
    mockCatalog = undefined;
    mockCatalogError = new Error("catalog unavailable");
    renderList();
    expect(
      screen.queryByTestId("metric-catalog-error"),
    ).not.toBeInTheDocument();
  });

  it("keeps genuine empty states and retries the served catalog", async () => {
    mockCatalog = { entities: [], segments: [], metrics: [] };
    renderList();
    expect(
      screen.getByText("No graph metrics in this namespace yet."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("No aggregate metrics in this namespace yet."),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(catalogRefetch).toHaveBeenCalledTimes(1);
  });
});

describe("the SQL metrics section", () => {
  afterEach(() => window.localStorage.removeItem("scl.locale"));
  it("scopes empty advice to SQL and the served formats", () => {
    const message =
      "No SQL metrics have been defined yet. Create a metric, or import an OSI or Ossie 0.2 file.";
    mockCatalog = { entities: [], segments: [GRAPH], metrics: [GOVERNED] };
    renderList();
    expect(
      screen.getByRole("heading", { name: /^SQL metrics/ }),
    ).toHaveTextContent("(0)");
    expect(screen.getByText(message)).toBeInTheDocument();
    expect(screen.queryByText("No metrics")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Create metric" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: /^SQL metrics/ })).toBeNull();
    expect(screen.getByText("appAffinity")).toBeInTheDocument();
    expect(
      screen.queryByText(/No metrics have been defined/),
    ).not.toBeInTheDocument();
  });

  it("translates the scoped SQL title and advice", async () => {
    window.localStorage.setItem("scl.locale", "ja");
    mockCatalog = { entities: [], segments: [GRAPH], metrics: [GOVERNED] };
    renderList();
    expect(
      await screen.findByRole("heading", { name: /^SQL メトリクス/ }),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "SQL メトリクスはまだ定義されていません。メトリクスを作成するか、OSI または Ossie 0.2 ファイルをインポートしてください。",
      ),
    ).toBeInTheDocument();
    window.localStorage.removeItem("scl.locale");
  });
});
