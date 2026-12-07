// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithAppProviders } from "../../tests/helpers/render";
import type { ExportOsiOutput, MetricRecord } from "../api-hooks/use-metrics";
import { MetricList } from "./MetricList";
import {
  exportMetric,
  selectedExportMetrics,
  exportSelections,
  dialogTitled,
  pageButton,
  selectRows,
} from "../../tests/helpers/metric-list";

const NS = "11111111-1111-4111-8111-111111111111";
const get = vi.fn<(path: string) => Promise<ExportOsiOutput>>();
const client = { get, post: vi.fn(), put: vi.fn(), del: vi.fn() };
let metrics: MetricRecord[] = [];

vi.mock("@components/ApiClientProvider", async (original) => ({
  ...(await original<typeof import("@components/ApiClientProvider")>()),
  useApiClient: () => client,
}));
vi.mock("../api-hooks/use-namespace", () => ({
  useNamespace: () => ({ name: "Export workspace", canAccess: true }),
}));
vi.mock("../api-hooks/use-breadcrumb-trail", () => ({
  useBreadcrumbTrail: () => undefined,
}));
vi.mock("../api-hooks/use-source-name-by-id", () => ({
  useSourceNameById: () => new Map<string, string>(),
}));
vi.mock("../api-hooks/use-evaluate-metrics", () => ({
  useEvaluateCatalog: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: () => ({ data: { pages: [{ items: [] }] } }),
}));
vi.mock("../api-hooks/use-metrics", async (original) => ({
  ...(await original<typeof import("../api-hooks/use-metrics")>()),
  // Keep the export mutation real: it serializes the selected names and reads the HTTP response.
  useListMetrics: () => ({
    data: { pages: [{ metrics }] },
    isLoading: false,
    isFetching: false,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: vi.fn(),
    refetch: vi.fn(),
  }),
}));

function page() {
  renderWithAppProviders(
    <Routes>
      <Route path="/namespaces/:namespaceId/metrics" element={<MetricList />} />
    </Routes>,
    { initialEntries: [`/namespaces/${NS}/metrics`] },
  );
}

describe("selected metric export through the real hook and download", () => {
  const blobs: Blob[] = [];
  const downloads: string[] = [];
  beforeEach(() => {
    get.mockReset();
    blobs.length = 0;
    downloads.length = 0;
    URL.createObjectURL = vi.fn((blob: Blob | MediaSource) => {
      if (!(blob instanceof Blob)) throw new Error("Expected an export Blob");
      blobs.push(blob);
      return "blob:selected";
    });
    URL.revokeObjectURL = vi.fn();
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      downloads.push(this.download);
    });
  });
  afterEach(() => vi.restoreAllMocks());

  it.each(exportSelections)(
    "downloads $raw raw and $fragments fragment metrics",
    async ({ raw, fragments }) => {
      const selected = selectedExportMetrics(raw, fragments);
      metrics = [...selected, exportMetric("leave_unselected")];
      const content = `osi_spec_version: "1.0"\nmetrics:\n${selected.map((m) => `- name: ${m.name}\n`).join("")}`;
      get.mockResolvedValue({ content });
      const user = userEvent.setup();
      page();
      await selectRows(
        user,
        selected.map(({ name }) => name),
      );
      await user.click(pageButton("Export"));
      const dialog = dialogTitled("Export metrics");
      await user.click(within(dialog).getByRole("button", { name: "Export" }));
      await waitFor(() =>
        expect(downloads).toEqual([`${NS}-metrics.osi.yaml`]),
      );

      expect(get).toHaveBeenCalledTimes(1);
      const [path] = get.mock.calls[0];
      const url = new URL(path, "https://test.example");
      expect(url.pathname).toBe(`/namespaces/${NS}/export-osi`);
      expect(url.searchParams.getAll("names")).toEqual(
        selected.map((m) => m.name),
      );
      expect(blobs).toHaveLength(1);
      const downloaded = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result));
        reader.onerror = () => reject(reader.error);
        reader.readAsText(blobs[0]);
      });
      expect(downloaded).toBe(content);
      expect(downloaded).not.toContain("leave_unselected");
      expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:selected");
      expect(screen.queryByText(/Download failed:/)).not.toBeInTheDocument();
    },
  );
});
