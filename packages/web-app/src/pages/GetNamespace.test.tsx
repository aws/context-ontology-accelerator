// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { listOntologies } from "../services/ontology-engine";
import { GetNamespace } from "./GetNamespace";

const baseNamespace = {
  namespaceId: "ns-1",
  name: "test-ns",
  displayName: "Test Namespace",
  status: "ACTIVE",
  owner: "admin@example.com",
  sourceCount: 4,
  createdAt: "2026-01-01T00:00:00Z",
  updatedAt: "2026-05-01T00:00:00Z",
  description: "A test namespace",
};

// Mutable so individual tests can set vkgHealth; reset in beforeEach.
let mockNamespace: Record<string, unknown> = { ...baseNamespace };

vi.mock("../api-hooks/use-get-namespace", () => ({
  useGetNamespace: () => ({
    data: {
      namespace: mockNamespace,
    },
    isLoading: false,
    error: null,
  }),
}));

vi.mock("../api-hooks/use-update-namespace", () => ({
  useUpdateNamespace: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({
    data: {
      pages: [
        {
          items: [
            {
              sourceId: "src-1",
              name: "My Database",
              status: "APPROVED",
              tablesDiscovered: 5,
            },
          ],
        },
      ],
    },
    isLoading: false,
    error: null,
  }),
}));

let mockMetrics: Array<Record<string, unknown>> = [];

let mockMayAuthor = true;
const authorChecks: string[] = [];
vi.mock("@api-hooks/use-authoring-access", () => ({
  useMayAuthor: (_namespaceId: string, action: string) => {
    authorChecks.push(action);
    return mockMayAuthor;
  },
}));

vi.mock("../api-hooks/use-metrics", () => ({
  useListMetrics: () => ({
    data: { pages: [{ metrics: mockMetrics }] },
    isLoading: false,
    error: null,
  }),
}));

const { apiClient } = vi.hoisted(() => ({
  apiClient: { get: vi.fn().mockResolvedValue([]) },
}));

vi.mock("../components/ApiClientProvider", () => ({
  useApiClient: () => apiClient,
}));

vi.mock("../services/ontology-engine", () => ({
  listOntologies: vi.fn().mockResolvedValue([]),
}));

vi.mock("@coa/control-plane-client", () => ({
  NamespaceStatus: {
    ACTIVE: "ACTIVE",
    ARCHIVED: "ARCHIVED",
    DELETING: "DELETING",
    DELETED: "DELETED",
    DELETE_FAILED: "DELETE_FAILED",
  },
  SourceStatus: { APPROVED: "APPROVED" },
  SourceType: { DATABASE: "DATABASE", DOCUMENTS: "DOCUMENTS" },
  VkgHealthStatus: {
    HEALTHY: "HEALTHY",
    DEGRADED: "DEGRADED",
    UNAVAILABLE: "UNAVAILABLE",
    PROVISIONING: "PROVISIONING",
    UNKNOWN: "UNKNOWN",
  },
}));

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>
    <MemoryRouter initialEntries={["/namespaces/ns-1"]}>
      <Routes>
        <Route path="/namespaces/:namespaceId" element={children} />
      </Routes>
    </MemoryRouter>
  </QueryClientProvider>
);

describe("GetNamespace", () => {
  beforeEach(() => {
    mockNamespace = { ...baseNamespace };
    mockMetrics = [];
    mockMayAuthor = true;
    authorChecks.length = 0;
    vi.mocked(listOntologies).mockClear();
  });

  it("renders the namespace display name as header", () => {
    render(<GetNamespace />, { wrapper });
    expect(
      screen.getByRole("heading", { name: "Test Namespace" }),
    ).toBeInTheDocument();
  });

  it("renders the summary section", () => {
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("Summary")).toBeInTheDocument();
    expect(screen.getByText("ns-1")).toBeInTheDocument();
    expect(screen.getByText("admin@example.com")).toBeInTheDocument();
  });

  it("renders VKG health, defaulting to UNKNOWN with an explanatory tooltip trigger", () => {
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("VKG health")).toBeInTheDocument();
    // Namespace mock has no vkgHealth -> defaults to UNKNOWN, shown as a word.
    const status = screen.getByText("Unknown");
    expect(status).toBeInTheDocument();
    // Popover wraps the indicator as a text trigger (button role).
    expect(
      screen.getByRole("button", { name: /UNKNOWN/i }),
    ).toBeInTheDocument();
  });

  it("renders DEGRADED VKG health as an error indicator (running but cannot translate)", () => {
    mockNamespace = { ...baseNamespace, vkgHealth: "DEGRADED" };
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("VKG health")).toBeInTheDocument();
    const status = screen.getByText("Degraded");
    expect(status).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /DEGRADED/i }),
    ).toBeInTheDocument();
  });

  it("surfaces the server-provided vkgHealthReason in the health popover", async () => {
    mockNamespace = {
      ...baseNamespace,
      vkgHealth: "DEGRADED",
      vkgHealthReason: "container health check failing — cannot answer queries",
    };
    render(<GetNamespace />, { wrapper });
    await userEvent.click(screen.getByRole("button", { name: /DEGRADED/i }));
    expect(
      screen.getByText(/container health check failing/i),
    ).toBeInTheDocument();
  });

  it("renders the namespace language read-only with a human label", () => {
    mockNamespace = { ...baseNamespace, language: "ja" };
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("Language")).toBeInTheDocument();
    expect(screen.getByText("Japanese (ja)")).toBeInTheDocument();
  });

  it("renders English for an en namespace", () => {
    mockNamespace = { ...baseNamespace, language: "en" };
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("English (en)")).toBeInTheDocument();
  });

  it("renders an unknown language tag as the raw tag", () => {
    mockNamespace = { ...baseNamespace, language: "pt-BR" };
    render(<GetNamespace />, { wrapper });
    expect(screen.getByText("pt-BR")).toBeInTheDocument();
  });

  it("renders Edit and Permissions action buttons", () => {
    render(<GetNamespace />, { wrapper });
    expect(screen.getByRole("button", { name: /edit/i })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /permissions/i }),
    ).toBeInTheDocument();
  });

  it("renders Sources, Ontologies, and Metrics tabs but not Members", () => {
    render(<GetNamespace />, { wrapper });
    expect(screen.getByRole("tab", { name: /sources/i })).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: /ontologies/i }),
    ).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /metrics/i })).toBeInTheDocument();
    expect(
      screen.queryByRole("tab", { name: /members/i }),
    ).not.toBeInTheDocument();
  });

  it("loads the ontology list once when the Ontologies tab opens", async () => {
    render(<GetNamespace />, { wrapper });
    await userEvent.click(screen.getByRole("tab", { name: /ontologies/i }));
    expect(
      await screen.findByText("No ontologies in this namespace yet."),
    ).toBeInTheDocument();
    expect(listOntologies).toHaveBeenCalledTimes(1);
  });

  it("links each data source name to its detail page", () => {
    render(<GetNamespace />, { wrapper });
    const link = screen.getByRole("link", { name: "My Database" });
    expect(link).toHaveAttribute("href", "/namespaces/ns-1/sources/src-1");
  });

  it("names each metric by its display label, with the name beneath, as the Metrics page does", async () => {
    mockMetrics = [
      {
        name: "gas_cost",
        label: "ガス代",
        description: "",
        dataSourceId: "ds-1",
        sourceTable: "t",
      },
      {
        name: "water_cost",
        description: "",
        dataSourceId: "ds-1",
        sourceTable: "t",
      },
    ];
    const user = userEvent.setup();
    render(<GetNamespace />, { wrapper });
    await user.click(screen.getByRole("tab", { name: /metrics/i }));

    const labelled = screen.getByRole("link", { name: "ガス代" });
    // The page is addressed by the name, not the label.
    expect(labelled).toHaveAttribute(
      "href",
      "/namespaces/ns-1/metrics/gas_cost",
    );
    expect(screen.getByText("gas_cost")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "water_cost" })).toHaveAttribute(
      "href",
      "/namespaces/ns-1/metrics/water_cost",
    );
  });

  it("offers no Edit to a caller who may not edit the namespace, and keeps the readable Permissions page", () => {
    mockMayAuthor = false;
    render(<GetNamespace />, { wrapper });
    expect(authorChecks).toContain("manageNamespace");
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    expect(
      screen.getByRole("button", { name: /permissions/i }),
    ).toBeInTheDocument();
  });

  it("names each metric's data source on the Metrics tab, or shows its id when the source is not listed", async () => {
    mockMetrics = [
      { name: "a", dataSourceId: "src-1", sourceTable: "t" },
      { name: "b", dataSourceId: "src-unlisted", sourceTable: "t" },
    ];
    const user = userEvent.setup();
    render(<GetNamespace />, { wrapper });
    await user.click(screen.getByRole("tab", { name: /metrics/i }));
    const rowA = screen.getByRole("row", { name: /^a\b/ });
    expect(within(rowA).getByText("My Database")).toBeInTheDocument();
    expect(within(rowA).queryByText("src-1")).toBeNull();
    const rowB = screen.getByRole("row", { name: /^b\b/ });
    expect(within(rowB).getByText("src-unlisted")).toBeInTheDocument();
  });
});
