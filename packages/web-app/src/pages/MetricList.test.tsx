// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { MetricList } from "./MetricList";
import type { MetricRecord } from "../api-hooks/use-metrics";
import { ApiError } from "@components/ApiClientProvider";
import {
  selectedExportMetrics,
  exportSelections,
  pageButton,
  pageButtons,
  dialogTitled,
  selectRows,
} from "../../tests/helpers/metric-list";

let mockMetrics: MetricRecord[] = [];

const mockBulkDeleteMutate = vi.fn();
let mockBulkDeleteError: Error | null = null;

const mockExportMutate = vi.fn();
// Mutable export-mutation outcome so a test can render the modal's error slot.
let mockExportError: Error | null = null;

// Pagination state for the useListMetrics mock — mutable so tests can
// simulate an infinite query with unloaded server pages.
let mockHasNextPage = false;
const mockFetchNextPage = vi.fn(() => Promise.resolve());

vi.mock("../api-hooks/use-metrics", () => ({
  useListMetrics: () => ({
    data: { pages: [{ metrics: mockMetrics, nextToken: undefined }] },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
    isFetching: false,
    hasNextPage: mockHasNextPage,
    isFetchingNextPage: false,
    fetchNextPage: mockFetchNextPage,
  }),
  useImportOsiFile: () => ({
    mutate: vi.fn(),
    reset: vi.fn(),
    isPending: false,
    isError: false,
  }),
  useExportOsi: () => ({
    mutate: mockExportMutate,
    isPending: false,
    isError: mockExportError !== null,
    error: mockExportError,
  }),
  useGetImportJob: () => ({ data: undefined }),
  useBulkDeleteMetrics: () => ({
    mutate: mockBulkDeleteMutate,
    isPending: false,
    isError: mockBulkDeleteError !== null,
    error: mockBulkDeleteError,
  }),
}));

const mockOssieExportMutate = vi.fn();

vi.mock("../api-hooks/use-interchange", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api-hooks/use-interchange")>()),
  useExportOssie: () => ({ mutate: mockOssieExportMutate, isPending: false }),
  useImportInterchangeFile: () => ({
    mutate: vi.fn(),
    reset: vi.fn(),
    isPending: false,
    isError: false,
  }),
}));

vi.mock("../api-hooks/use-evaluate-metrics", () => ({
  useEvaluateCatalog: () => ({ data: undefined, isLoading: false }),
}));

const mockUseListSources = vi.hoisted(() =>
  vi.fn((_namespaceId: string, _sourceType?: string) => ({
    data: { pages: [{ items: [] }] },
  })),
);

// The Graph metrics: aggregates section reads the workspace's sources (graph workspaces only); these tests are SQL.
vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: mockUseListSources,
}));

vi.mock("../api-hooks/use-source-name-by-id", () => ({
  useSourceNameById: () => new Map<string, string>(),
}));

let mockMayAuthor = true;
vi.mock("@api-hooks/use-authoring-access", () => ({
  useMayAuthor: () => mockMayAuthor,
}));

let mockNamespaceError: Error | null = null;
vi.mock("@api-hooks/use-namespace", () => ({
  useNamespace: (namespaceId?: string) => ({
    name: namespaceId ?? "",
    canAccess: !mockNamespaceError,
    isLoading: false,
    error: mockNamespaceError,
  }),
}));

// LocaleProvider sits at the app root in production and supplies the
// property filter's built-in strings the page no longer hand-writes.
const wrapper = ({ children }: { children: React.ReactNode }) => (
  <LocaleProvider>
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>{children}</MemoryRouter>
    </QueryClientProvider>
  </LocaleProvider>
);

async function renderSelecting(...names: string[]) {
  const user = userEvent.setup();
  const view = render(<MetricList />, { wrapper });
  await selectRows(user, names);
  return { user, ...view };
}

async function applyFreeText(
  user: ReturnType<typeof userEvent.setup>,
  text: string,
) {
  await user.type(screen.getByPlaceholderText(/find metrics/i), text);
  await user.click(screen.getByText(new RegExp(`use: "${text}"`, "i")));
}

async function openExport(user: ReturnType<typeof userEvent.setup>) {
  await user.click(pageButton("Export"));
  return dialogTitled("Export metrics");
}

function makeMetric(name: string, label?: string): MetricRecord {
  return {
    name,
    ...(label === undefined ? {} : { label }),
    description: `desc for ${name}`,
    dataSourceId: "ds-1",
    sourceTable: "orders",
    expression: {
      dialects: [
        { dialect: "POSTGRESQL", expression: "SELECT COUNT(*) FROM orders" },
      ],
    },
  };
}

describe("MetricList metric actions", () => {
  const OLD_BUTTONS = [
    "Import OSI",
    "Export OSI",
    "Import from Ossie / COA-native",
    "Export to Ossie 0.2",
  ];

  beforeEach(() => {
    mockExportMutate.mockReset();
    mockOssieExportMutate.mockReset();
  });

  it("has one Import and one Export in place of the four import and export buttons", () => {
    mockMetrics = [makeMetric("metric_a")];
    render(<MetricList />, { wrapper });
    expect(pageButton("Import")).toBeInTheDocument();
    expect(pageButton("Export")).toBeInTheDocument();
    for (const name of OLD_BUTTONS)
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
  });

  it("Import opens the one import dialog", async () => {
    mockMetrics = [makeMetric("metric_a")];
    const { user } = await renderSelecting();
    await user.click(pageButton("Import"));
    expect(
      screen.getByRole("heading", { name: "Import metrics" }),
    ).toBeInTheDocument();
  });

  it("mounts the import dialog, which reads the SQL sources, only once Import is opened", async () => {
    mockMetrics = [makeMetric("metric_a")];
    mockUseListSources.mockClear();
    const { user } = await renderSelecting();
    const typedReads = () =>
      mockUseListSources.mock.calls.filter(([, type]) => type !== undefined);
    expect(typedReads()).toHaveLength(0);
    await user.click(pageButton("Import"));
    expect(typedReads().length).toBeGreaterThan(0);
  });

  it("an empty workspace offers Import in its empty state", () => {
    mockMetrics = [];
    render(<MetricList />, { wrapper });
    expect(pageButtons("Import")).toHaveLength(2);
  });

  it("All metric definitions exports the whole namespace, with no scope to choose", async () => {
    mockMetrics = [makeMetric("metric_a")];
    const { user } = await renderSelecting();
    const dialog = await openExport(user);
    await user.click(
      within(dialog).getByRole("radio", {
        name: /^All metric definitions \(JSON\)/,
      }),
    );
    expect(
      within(dialog).queryByText(/export all 1 metrics in this namespace/i),
    ).not.toBeInTheDocument();
    expect(
      within(dialog).getByText(
        "SQL metrics are exported in Ossie 0.2 format and graph metrics in COA-native format. You get one file for each kind this namespace holds.",
      ),
    ).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Export" }));
    expect(mockOssieExportMutate).toHaveBeenCalledTimes(1);
    expect(mockExportMutate).not.toHaveBeenCalled();
  });

  it("a namespace with no SQL metrics defaults to All metric definitions, and OSI 1.0 is unavailable", async () => {
    mockMetrics = [];
    const { user } = await renderSelecting();
    const dialog = await openExport(user);
    expect(
      within(dialog).getByRole("radio", { name: /^OSI 1\.0 \(YAML\)/ }),
    ).toBeDisabled();
    expect(
      within(dialog).getByRole("radio", {
        name: /^All metric definitions \(JSON\)/,
      }),
    ).toBeChecked();
  });
});

describe("MetricList export scope", () => {
  beforeEach(() => {
    mockExportMutate.mockReset();
    mockExportError = null;
  });

  it("defaults to 'all' and exports with no names when nothing is selected/filtered", async () => {
    mockMetrics = [makeMetric("metric_a"), makeMetric("metric_b")];
    const { user } = await renderSelecting();

    const dialog = await openExport(user);
    expect(
      within(dialog).getByRole("radio", { name: /^OSI 1\.0 \(YAML\)/ }),
    ).toBeChecked();
    expect(
      within(dialog).getByRole("radio", { name: /export 0 selected metrics/i }),
    ).toBeDisabled();
    expect(
      within(dialog).getByText(/export all 2 metrics in this namespace/i),
    ).toBeInTheDocument();

    await user.click(within(dialog).getByRole("button", { name: /^export$/i }));

    expect(mockExportMutate).toHaveBeenCalledTimes(1);
    expect(mockExportMutate).toHaveBeenCalledWith(
      undefined,
      expect.objectContaining({
        onSuccess: expect.any(Function),
      }),
    );
  });

  it("defaults to 'selected' and exports only the selected names when a selection exists", async () => {
    mockMetrics = [makeMetric("metric_a"), makeMetric("metric_b")];
    const { user } = await renderSelecting("metric_a");

    const dialog = await openExport(user);
    expect(
      within(dialog).getByText(/export 1 selected metric\b/i),
    ).toBeInTheDocument();

    await user.click(within(dialog).getByRole("button", { name: /^export$/i }));

    expect(mockExportMutate).toHaveBeenCalledWith(
      { names: ["metric_a"] },
      expect.objectContaining({
        onSuccess: expect.any(Function),
      }),
    );
  });

  it.each(exportSelections)(
    "exports exactly the selected $raw raw SQL and $fragments fragment metrics",
    async ({ raw, fragments }) => {
      const selected = selectedExportMetrics(raw, fragments);
      mockMetrics = [...selected, makeMetric("leave_unselected")];
      const { user } = await renderSelecting(...selected.map((m) => m.name));
      const dialog = await openExport(user);
      expect(
        within(dialog).getByRole("radio", {
          name: new RegExp(`export ${selected.length} selected metrics`, "i"),
        }),
      ).toBeChecked();
      await user.click(
        within(dialog).getByRole("button", { name: /^export$/i }),
      );

      expect(mockExportMutate).toHaveBeenCalledTimes(1);
      expect(mockExportMutate).toHaveBeenCalledWith(
        { names: selected.map((metric) => metric.name) },
        expect.objectContaining({ onSuccess: expect.any(Function) }),
      );
    },
  );

  it("exports only the filtered subset, not all metrics, when 'filtered' is chosen", async () => {
    mockMetrics = [makeMetric("total_orders"), makeMetric("unique_customers")];
    const { user } = await renderSelecting();

    await applyFreeText(user, "total");

    const dialog = await openExport(user);

    const filteredRadio = within(dialog).getByRole("radio", {
      name: /export the 1 metric matching/i,
    });
    await user.click(filteredRadio);
    await user.click(within(dialog).getByRole("button", { name: /^export$/i }));

    expect(mockExportMutate).toHaveBeenCalledWith(
      { names: ["total_orders"] },
      expect.objectContaining({
        onSuccess: expect.any(Function),
      }),
    );
  });
});

describe("MetricList bulk-delete selection sync", () => {
  beforeEach(() => {
    mockBulkDeleteMutate.mockReset();
  });

  it("resets the 'Delete N selected' button to disabled once deleted rows disappear from the data", async () => {
    mockMetrics = [makeMetric("metric_a"), makeMetric("metric_b")];
    const { rerender } = await renderSelecting("metric_a");
    expect(
      screen.getByRole("button", { name: /delete 1 selected/i }),
    ).toBeInTheDocument();

    // The bulk-delete refetch returns data without metric_a.
    mockMetrics = [makeMetric("metric_b")];
    rerender(<MetricList />);

    expect(
      screen.queryByRole("button", { name: /delete 1 selected/i }),
    ).not.toBeInTheDocument();
    expect(pageButton("Delete")).toBeDisabled();
  });

  it("preserves a selection that is still present after an unrelated refetch", async () => {
    mockMetrics = [makeMetric("metric_a"), makeMetric("metric_b")];
    const { rerender } = await renderSelecting("metric_a");
    expect(
      screen.getByRole("button", { name: /delete 1 selected/i }),
    ).toBeInTheDocument();

    mockMetrics = [makeMetric("metric_a"), makeMetric("metric_b")];
    rerender(<MetricList />);

    expect(
      screen.getByRole("button", { name: /delete 1 selected/i }),
    ).toBeInTheDocument();
  });

  it("deletes only the filtered subset, not all metrics, when 'filtered' is chosen", async () => {
    mockMetrics = [makeMetric("total_orders"), makeMetric("unique_customers")];
    const { user } = await renderSelecting("total_orders");

    await applyFreeText(user, "total");

    await user.click(
      screen.getByRole("button", { name: /delete 1 selected/i }),
    );

    const dialog = dialogTitled(/delete metrics/i);

    const filteredRadio = within(dialog).getByRole("radio", {
      name: /delete the 1 metric matching/i,
    });
    await user.click(filteredRadio);
    await user.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect(mockBulkDeleteMutate).toHaveBeenCalledTimes(1);
    expect(mockBulkDeleteMutate).toHaveBeenCalledWith(
      { names: ["total_orders"] },
      expect.objectContaining({
        onSuccess: expect.any(Function),
        onError: expect.any(Function),
      }),
    );
  });
});

describe("MetricList display label filtering", () => {
  beforeEach(() => {
    mockBulkDeleteMutate.mockReset();
  });

  it("does not let free text match an unlabelled metric's missing label", async () => {
    mockMetrics = [makeMetric("finance_total"), makeMetric("monthly_revenue")];
    const { user } = await renderSelecting("finance_total");
    await applyFreeText(user, "fin");

    await user.click(
      screen.getByRole("button", { name: /delete 1 selected/i }),
    );
    const dialog = dialogTitled(/delete metrics/i);
    await user.click(
      within(dialog).getByRole("radio", {
        name: /delete the 1 metric matching/i,
      }),
    );
    await user.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    expect(mockBulkDeleteMutate).toHaveBeenCalledWith(
      { names: ["finance_total"] },
      expect.anything(),
    );
  });

  it("narrows the list with the Display label property, comparing in NFC", async () => {
    mockMetrics = [
      makeMetric("gas_cost", "ガス代"),
      makeMetric("water_cost", "水道代"),
    ];
    const { user } = await renderSelecting();

    await user.type(
      screen.getByPlaceholderText(/find metrics/i),
      `Display label = ${"ガス代".normalize("NFD")}`,
    );
    await user.click(screen.getByText(/^Use: "Display label = /));

    expect(screen.getByRole("row", { name: /gas_cost/i })).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: /water_cost/i })).toBeNull();
  });

  it("matches a label typed in NFD against the NFC label the service stores", async () => {
    mockMetrics = [
      makeMetric("gas_cost", "ガス代"),
      makeMetric("water_cost", "水道代"),
    ];
    const { user } = await renderSelecting();

    await applyFreeText(user, "ガス代".normalize("NFD"));

    expect(screen.getByRole("row", { name: /gas_cost/i })).toBeInTheDocument();
    expect(screen.queryByRole("row", { name: /water_cost/i })).toBeNull();
  });
});

describe("MetricList Name column", () => {
  it("links the label with the name beneath it, and an unlabelled metric by its name", () => {
    mockMetrics = [makeMetric("gas_cost", "ガス代"), makeMetric("water_cost")];
    render(<MetricList />, { wrapper });

    const labelled = screen.getByRole("row", { name: /ガス代/ });
    const link = within(labelled).getByRole("link", { name: "ガス代" });
    // The page is addressed by the name, not the label.
    expect(link.getAttribute("href")).toMatch(/\/metrics\/gas_cost$/);
    expect(within(labelled).getByText("gas_cost")).toBeInTheDocument();

    const unlabelled = screen.getByRole("row", { name: /water_cost/ });
    expect(
      within(unlabelled).getByRole("link", { name: "water_cost" }),
    ).toBeInTheDocument();
    expect(within(unlabelled).getAllByText("water_cost")).toHaveLength(1);
  });

  it("sorts by the label it shows, not by the name beneath it", async () => {
    // By name the order would be a_metric, b_metric; by what is shown it is
    // b_metric ("b...") before Zeta.
    mockMetrics = [makeMetric("a_metric", "Zeta"), makeMetric("b_metric")];
    const { user } = await renderSelecting();

    const shownNames = () =>
      screen
        .getAllByRole("row")
        .slice(1)
        .map((row) => within(row).getAllByRole("link")[0].textContent);
    expect(shownNames()).toEqual(["b_metric", "Zeta"]);

    // A second sort on the column reverses the same order. (The header also
    // holds a resize button, so click the sorting control's text.)
    await user.click(
      within(screen.getByRole("columnheader", { name: /^name/i })).getByText(
        /^name$/i,
      ),
    );
    expect(shownNames()).toEqual(["Zeta", "b_metric"]);
  });
});

describe("MetricList filtered scope covers the complete namespace", () => {
  beforeEach(() => {
    mockExportMutate.mockReset();
    mockBulkDeleteMutate.mockReset();
    mockFetchNextPage.mockReset();
    mockHasNextPage = false;
  });

  it("filtered export includes matches beyond the current client page (allPageItems, not items)", async () => {
    // 25 matches with pageSize 20: names must come from allPageItems, not the current page.
    mockMetrics = Array.from({ length: 25 }, (_, i) =>
      makeMetric(`total_${String(i).padStart(2, "0")}`),
    );
    const { user } = await renderSelecting();

    await applyFreeText(user, "total");

    const dialog = await openExport(user);
    await user.click(
      within(dialog).getByRole("radio", {
        name: /export all 25 metrics matching/i,
      }),
    );
    await user.click(within(dialog).getByRole("button", { name: /^export$/i }));

    expect(mockExportMutate).toHaveBeenCalledTimes(1);
    const exported = mockExportMutate.mock.calls[0][0] as { names: string[] };
    expect(exported.names).toHaveLength(25);
    expect(exported.names).toContain("total_24"); // beyond client page 1
  });

  it.each([
    [
      "export",
      {
        mutation: mockExportMutate,
        button: "Export",
        heading: "Export metrics",
        confirm: "Export",
        selected: [],
      },
    ],
    [
      "bulk-delete",
      {
        mutation: mockBulkDeleteMutate,
        button: "Delete 1 selected",
        heading: "Delete metrics",
        confirm: "Delete",
        selected: ["total_orders"],
      },
    ],
  ] as const)(
    "filtered %s drains unloaded server pages before executing",
    async (action, { mutation, button, heading, confirm, selected }) => {
      mockMetrics = [makeMetric("total_orders"), makeMetric("other_metric")];
      mockHasNextPage = true;
      const { user, rerender } = await renderSelecting(...selected);
      await applyFreeText(user, "total");
      await user.click(pageButton(button));
      const dialog = within(dialogTitled(heading));
      await user.click(
        dialog.getByRole("radio", { name: /metrics matching/i }),
      );
      await user.click(dialog.getByRole("button", { name: confirm }));
      expect(mutation).not.toHaveBeenCalled();
      expect(mockFetchNextPage).toHaveBeenCalled();

      mockMetrics = [...mockMetrics, makeMetric("total_refunds")];
      mockHasNextPage = false;
      try {
        if (action === "export") mockMayAuthor = false;
        rerender(<MetricList />);
      } finally {
        mockMayAuthor = true;
      }
      expect(mutation).toHaveBeenCalledTimes(1);
      const { names } = mutation.mock.calls[0][0];
      expect(names).toEqual(
        expect.arrayContaining(["total_orders", "total_refunds"]),
      );
      expect(names).not.toContain("other_metric");
    },
  );

  it.each(["on revocation", "after regrant"])(
    "cancels a confirmed filtered delete when pagination finishes %s",
    async (completion) => {
      mockMetrics = [makeMetric("total_orders")];
      mockHasNextPage = true;
      const { user, rerender } = await renderSelecting("total_orders");
      await applyFreeText(user, "total");
      await user.click(pageButton("Delete 1 selected"));
      const dialog = within(dialogTitled("Delete metrics"));
      await user.click(
        dialog.getByRole("radio", { name: /metrics matching/i }),
      );
      await user.click(dialog.getByRole("button", { name: "Delete" }));
      expect(mockFetchNextPage).toHaveBeenCalled();
      try {
        mockMayAuthor = false;
        mockHasNextPage = completion === "after regrant";
        rerender(<MetricList />);
        expect(
          screen.queryByRole("heading", { name: "Delete metrics" }),
        ).toBeNull();
      } finally {
        mockMayAuthor = true;
        mockHasNextPage = false;
        rerender(<MetricList />);
      }
      expect(
        screen.queryByRole("heading", { name: "Delete metrics" }),
      ).toBeNull();
      expect(mockBulkDeleteMutate).not.toHaveBeenCalled();
    },
  );

  it("recovers from a drain failure: cancels the pending export and shows an error", async () => {
    mockMetrics = [makeMetric("total_orders")];
    mockHasNextPage = true;
    mockFetchNextPage.mockImplementation(() =>
      Promise.reject(new Error("network down")),
    );
    const { user } = await renderSelecting();

    await applyFreeText(user, "total");

    const dialog = await openExport(user);
    await user.click(
      within(dialog).getByRole("radio", { name: /metrics matching/i }),
    );
    await user.click(within(dialog).getByRole("button", { name: /^export$/i }));

    expect(
      await screen.findByText(/failed to load all metrics/i),
    ).toBeInTheDocument();
    expect(mockExportMutate).not.toHaveBeenCalled();
    const exportButton = within(dialog).getByRole("button", {
      name: /^export$/i,
    });
    expect(exportButton).not.toHaveAttribute("aria-disabled", "true");
  });

  it("does NOT execute a filtered export after the modal was dismissed mid-drain", async () => {
    mockMetrics = [makeMetric("total_orders")];
    mockHasNextPage = true;
    const { user, rerender } = await renderSelecting();

    await applyFreeText(user, "total");

    const dialog = await openExport(user);
    await user.click(
      within(dialog).getByRole("radio", { name: /metrics matching/i }),
    );
    await user.click(within(dialog).getByRole("button", { name: /^export$/i }));
    expect(mockExportMutate).not.toHaveBeenCalled(); // draining

    await user.click(within(dialog).getByRole("button", { name: /cancel/i }));

    mockMetrics = [makeMetric("total_orders"), makeMetric("total_refunds")];
    mockHasNextPage = false;
    rerender(<MetricList />);

    expect(mockExportMutate).not.toHaveBeenCalled();
  });
});

describe("MetricList export denied for a schema-blind role", () => {
  beforeEach(() => {
    mockExportMutate.mockReset();
    mockMetrics = [makeMetric("metric_a")];
  });
  afterEach(() => {
    mockExportError = null;
  });

  async function openExportModal() {
    const { user } = await renderSelecting();
    await user.click(pageButton("Export"));
  }

  it("shows the neutral notice, not the raw error, on a 403", async () => {
    mockExportError = Object.assign(new Error("RAW-FORBIDDEN-SENTINEL"), {
      status: 403,
    });
    await openExportModal();
    expect(screen.getByTestId("export-osi-no-schema-access")).toHaveTextContent(
      "Your role doesn't include access to source schemas, so metrics can't be exported.",
    );
    expect(document.body.textContent).not.toContain("RAW-FORBIDDEN-SENTINEL");
  });

  it("still shows the error message for any other failure", async () => {
    mockExportError = Object.assign(new Error("export-osi failed (500)"), {
      status: 500,
    });
    await openExportModal();
    expect(screen.queryByTestId("export-osi-no-schema-access")).toBeNull();
    expect(screen.getByText("export-osi failed (500)")).toBeInTheDocument();
  });
});

describe("MetricList for a caller who may not author metrics", () => {
  beforeEach(() => {
    mockMayAuthor = false;
  });
  afterEach(() => {
    mockMayAuthor = true;
  });

  it("offers no Create, Delete or Import, and keeps Export", () => {
    mockMetrics = [makeMetric("metric_a")];
    render(<MetricList />, { wrapper });
    expect(pageButtons("Create metric")).toHaveLength(0);
    expect(pageButtons("Delete")).toHaveLength(0);
    expect(pageButtons("Import")).toHaveLength(0);
    expect(pageButton("Export")).toBeInTheDocument();
  });

  it("offers no Import in an empty namespace either", () => {
    mockMetrics = [];
    render(<MetricList />, { wrapper });
    expect(pageButtons("Import")).toHaveLength(0);
    expect(pageButtons("Create metric")).toHaveLength(0);
  });
});

describe("MetricList for a namespace that cannot be read", () => {
  afterEach(() => {
    mockNamespaceError = null;
  });

  it("says the namespace was not found instead of an empty metrics list", () => {
    mockMetrics = [];
    mockNamespaceError = Object.assign(new Error("Namespace not found"), {
      $metadata: { httpStatusCode: 404 },
    });
    render(<MetricList />, { wrapper });
    expect(screen.getByText("Namespace not found")).toBeInTheDocument();
    expect(screen.queryByText(/No SQL metrics have been defined/)).toBeNull();
    expect(pageButtons("Create metric")).toHaveLength(0);
  });

  it("reports any other failure to read the namespace", () => {
    mockMetrics = [makeMetric("metric_a")];
    mockNamespaceError = new Error("boom");
    render(<MetricList />, { wrapper });
    expect(
      screen.getByText("Failed to load namespace: boom"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("table")).toBeNull();
  });
});

describe("MetricList export and delete scope labels", () => {
  it("describes a free-text filter in words, with the singular for one metric", async () => {
    mockMetrics = [makeMetric("app_fans"), makeMetric("total_orders")];
    const { user } = await renderSelecting();
    await applyFreeText(user, "app");
    const dialog = await openExport(user);
    expect(
      within(dialog).getByRole("radio", {
        name: "Export the 1 metric matching: any field contains “app”",
      }),
    ).toBeInTheDocument();
    expect(dialog.textContent).not.toContain("undefined");
  });

  it("uses the singular for one selected metric when deleting", async () => {
    mockMetrics = [makeMetric("app_fans"), makeMetric("total_orders")];
    const { user } = await renderSelecting("app_fans");
    await user.click(pageButton("Delete 1 selected"));
    const dialog = dialogTitled("Delete metrics");
    expect(dialog.textContent?.match(/cannot be undone/g)).toHaveLength(1);
    expect(
      within(dialog).getByText(
        "Permanently delete 1 selected metric? This action cannot be undone.",
      ),
    ).toBeInTheDocument();
  });

  it("uses the singular in the delete scopes for one selected and one matching metric", async () => {
    mockMetrics = [makeMetric("app_fans"), makeMetric("total_orders")];
    const { user } = await renderSelecting("app_fans");
    await applyFreeText(user, "app");
    await user.click(pageButton("Delete 1 selected"));
    const dialog = dialogTitled("Delete metrics");
    expect(
      within(dialog).getByRole("radio", { name: "Delete 1 selected metric" }),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("radio", {
        name: "Delete the 1 metric matching: any field contains “app”",
      }),
    ).toBeInTheDocument();
  });
});

describe("MetricList bulk delete refused because the metrics are in use", () => {
  afterEach(() => {
    mockBulkDeleteError = null;
  });

  it("says in the open dialog, in plain words, that nothing was deleted because other definitions use them", async () => {
    mockMetrics = [makeMetric("app_fans"), makeMetric("total_orders")];
    const { user, rerender } = await renderSelecting("app_fans");
    await user.click(pageButton("Delete 1 selected"));
    // The mutation fails; the dialog stays open showing its error.
    mockBulkDeleteError = new ApiError(
      409,
      "in_use",
      "Other objects depend on this one; remove those references first.",
    );
    rerender(<MetricList />);
    const dialog = dialogTitled("Delete metrics");
    expect(
      within(dialog).getByText(
        "Nothing was deleted: other metric definitions use some of these metrics. Remove them from those definitions first.",
      ),
    ).toBeInTheDocument();
    expect(dialog.textContent).not.toContain("Other objects depend");
  });
});
