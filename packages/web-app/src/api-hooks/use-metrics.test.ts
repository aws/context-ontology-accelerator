// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import {
  BULK_DELETE_NAMES_MAX_ITEMS,
  bulkDeleteInBatches,
  useBulkDeleteMetrics,
  useCreateMetric,
  useDeleteMetric,
  useImportOsi,
  useImportOsiFile,
  useExportOsi,
  useGetMetric,
  useListMetrics,
  useUpdateMetric,
  metricRecord,
} from "./use-metrics";
import type { Metric } from "./use-metrics";

const { mockPost, mockGet, apiClient } = vi.hoisted(() => {
  const mockPost = vi.fn();
  const mockGet = vi.fn();
  return {
    mockPost,
    mockGet,
    apiClient: { post: mockPost, get: mockGet, put: vi.fn(), del: vi.fn() },
  };
});

vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => apiClient,
}));

const NS_ID = "550e8400-e29b-41d4-a716-446655440000";

function makeHarness() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: React.ReactNode }) =>
    React.createElement(QueryClientProvider, { client: queryClient }, children);
  return { wrapper, queryClient };
}

function makeFile(content: string): File {
  return new File([content], "metrics.yaml", { type: "application/x-yaml" });
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

const SQL_MODEL: Metric = {
  metricId: "01HSQL",
  name: "orders_total",
  kind: "raw",
  revision: 1,
  description: "every order",
  sql: {
    expression: { dialects: [{ dialect: "TRINO", expression: "SELECT 1" }] },
    dataSourceId: "S1",
    sourceTable: "orders",
  },
};
const FRAGMENT_MODEL: Metric = {
  metricId: "01HFRAG",
  name: "paid_with",
  kind: "fragment",
  revision: 2,
  fragment: {
    spec: { memberKey: "c.id" },
    dataSourceId: "S1",
    sourceTable: "customers",
  },
};
const AGGREGATE_MODEL: Metric = {
  metricId: "01HAGG",
  name: "revenue",
  kind: "aggregate",
  revision: 1,
  aggregate: {
    dataset: "orders",
    measure: { agg: "SUM", field: "orders.amount" },
  },
};

describe("metric pages read through view=models", () => {
  beforeEach(() => mockGet.mockReset());

  it("reads a raw SQL metric in main's shape and a fragment metric with its spec", () => {
    expect(metricRecord(SQL_MODEL)).toMatchObject({
      name: "orders_total",
      expression: SQL_MODEL.sql?.expression,
      dataSourceId: "S1",
      sourceTable: "orders",
    });
    expect(metricRecord(SQL_MODEL)?.fragment).toBeUndefined();
    expect(metricRecord(FRAGMENT_MODEL)).toMatchObject({
      name: "paid_with",
      expression: { dialects: [] },
      sourceTable: "customers",
      fragment: { memberKey: "c.id" },
    });
    expect(metricRecord(AGGREGATE_MODEL)).toBeNull();
  });

  it("reads a withheld body as main's withheld shape", () => {
    const withheld = metricRecord({
      ...SQL_MODEL,
      sql: { dataSourceId: "S1" },
    });
    expect(withheld).toMatchObject({
      expression: { dialects: [] },
      sourceTable: "",
    });
  });

  it("lists with view=models and leaves the governed kinds to the governed section", async () => {
    mockGet.mockResolvedValue({
      models: [SQL_MODEL, FRAGMENT_MODEL, AGGREGATE_MODEL],
      nextToken: "paid_with",
    });
    const { wrapper } = makeHarness();
    const { result } = renderHook(() => useListMetrics(NS_ID), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockGet.mock.calls[0][0]).toContain("view=models");
    const page = result.current.data?.pages[0];
    expect(page?.metrics.map((m) => m.name)).toEqual([
      "orders_total",
      "paid_with",
    ]);
    expect(page?.nextToken).toBe("paid_with");
  });

  it("gets one metric with view=models", async () => {
    mockGet.mockResolvedValue({ model: FRAGMENT_MODEL });
    const { wrapper } = makeHarness();
    const { result } = renderHook(() => useGetMetric(NS_ID, "paid_with"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockGet).toHaveBeenCalledWith(
      `/namespaces/${NS_ID}/metrics/paid_with?view=models`,
    );
    expect(result.current.data?.metric.fragment).toEqual({ memberKey: "c.id" });
  });
});

describe("metric pages against a deployment that answers only `metrics`", () => {
  // A v0.3.11 metric API (mid-upgrade, or after a rollback) ignores `view` and answers main's shape alone.
  const LEGACY = {
    name: "orders_total",
    description: "every order",
    expression: { dialects: [{ dialect: "TRINO", expression: "SELECT 1" }] },
    dataSourceId: "S1",
    sourceTable: "orders",
  };
  beforeEach(() => mockGet.mockReset());

  it("lists the `metrics` member when the page has no `models`", async () => {
    mockGet.mockResolvedValue({ metrics: [LEGACY], nextToken: "1" });
    const { wrapper } = makeHarness();
    const { result } = renderHook(() => useListMetrics(NS_ID), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const page = result.current.data?.pages[0];
    expect(page?.metrics).toEqual([LEGACY]);
    expect(page?.nextToken).toBe("1");
  });

  it("starts the listing again from the first page when a nextToken is refused across an upgrade", async () => {
    mockGet
      .mockReset()
      .mockResolvedValueOnce({ metrics: [LEGACY], nextToken: "50" })
      .mockRejectedValueOnce(
        Object.assign(new Error("nextToken was issued under another view"), {
          status: 400,
        }),
      )
      .mockResolvedValue({ models: [], metrics: [LEGACY] });
    const { wrapper } = makeHarness();
    const { result } = renderHook(() => useListMetrics(NS_ID), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    await result.current.fetchNextPage();
    await waitFor(() =>
      expect(mockGet.mock.calls.at(-1)?.[0]).not.toContain("nextToken"),
    );
    await waitFor(() => expect(result.current.data?.pages).toHaveLength(1));
    expect(result.current.isError).toBe(false);
    expect(result.current.data?.pages[0].nextToken).toBeUndefined();
  });

  it("reads a get's `metric` member when the answer has no `model`", async () => {
    mockGet.mockResolvedValue({ metric: LEGACY });
    const { wrapper } = makeHarness();
    const { result } = renderHook(() => useGetMetric(NS_ID, "orders_total"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.metric).toEqual(LEGACY);
  });
});

describe("create and update answer a fragment metric as view=models reads it", () => {
  const WARNINGS = [{ field: "f", message: "m", severity: "WARNING" }];

  it.each([
    { operation: "create", useWrite: () => useCreateMetric(NS_ID) },
    {
      operation: "update",
      useWrite: () => useUpdateMetric(NS_ID, "orders_total"),
    },
  ])(
    "rejects a $operation answer without either metric representation",
    async ({ useWrite }) => {
      mockPost.mockReset().mockResolvedValue({ warnings: WARNINGS });
      apiClient.put.mockReset().mockResolvedValue({ warnings: WARNINGS });
      const { wrapper } = makeHarness();
      const { result } = renderHook(useWrite, { wrapper });
      await expect(
        result.current.mutateAsync({
          name: "orders_total",
          description: "Every order",
          dataSourceId: "S1",
          sourceTable: "orders",
        }),
      ).rejects.toThrow("write answer carried no metric");
    },
  );

  it("reads a fragment create's model as the metric pages' record", async () => {
    mockPost
      .mockReset()
      .mockResolvedValue({ model: FRAGMENT_MODEL, warnings: WARNINGS });
    const { wrapper } = makeHarness();
    const { result } = renderHook(() => useCreateMetric(NS_ID), { wrapper });
    const out = await result.current.mutateAsync({
      name: "paid_with",
    } as never);
    expect(out.metric).toMatchObject({
      name: "paid_with",
      fragment: { memberKey: "c.id" },
    });
    expect(out.warnings).toEqual(WARNINGS);
  });

  it("reads a fragment update's model, and a raw SQL answer as main's shape unchanged", async () => {
    apiClient.put.mockReset().mockResolvedValueOnce({ model: FRAGMENT_MODEL });
    const { wrapper } = makeHarness();
    const { result } = renderHook(() => useUpdateMetric(NS_ID, "paid_with"), {
      wrapper,
    });
    expect((await result.current.mutateAsync({} as never)).metric.name).toBe(
      "paid_with",
    );
    const raw = { metric: metricRecord(SQL_MODEL), warnings: WARNINGS };
    apiClient.put.mockResolvedValueOnce(raw);
    expect(await result.current.mutateAsync({} as never)).toEqual(raw);
  });
});

describe("useDeleteMetric", () => {
  beforeEach(() => apiClient.del.mockReset());

  it("deletes through view=models, so a fragment metric is deleted too", async () => {
    apiClient.del.mockResolvedValue(undefined);
    const { wrapper } = makeHarness();
    const { result } = renderHook(() => useDeleteMetric(NS_ID), { wrapper });
    await result.current.mutateAsync("paid_with");
    expect(apiClient.del).toHaveBeenCalledWith(
      `/namespaces/${NS_ID}/metrics/paid_with?view=models`,
    );
  });
});

describe("useImportOsiFile", () => {
  const upload = {
    uploadUrl: "https://s3.example/put",
    s3Key: "imports/metrics.yaml",
  };
  const put = vi.fn();

  beforeEach(() => {
    mockPost.mockReset();
    vi.stubGlobal("fetch", put.mockReset().mockResolvedValue({ ok: true }));
  });
  afterEach(() => vi.unstubAllGlobals());

  it.each([
    ["YAML", () => makeFile('osi_spec_version: "1.0"\nmetrics: []')],
    [
      "JSON",
      () =>
        new File(['{"osi_spec_version":"1.0"}'], "metrics.json", {
          type: "application/json",
        }),
    ],
    ["3 MiB", () => makeFile("x".repeat(3 * 1024 * 1024))],
  ] as const)("imports a %s file by S3 key", async (_, makeUpload) => {
    mockPost
      .mockResolvedValueOnce(upload)
      .mockResolvedValueOnce({ status: "COMPLETED" });
    const { wrapper } = makeHarness();
    const { result } = renderHook(() => useImportOsiFile(NS_ID), { wrapper });
    const file = makeUpload();
    await result.current.mutateAsync(file);
    expect(mockPost.mock.calls).toEqual([
      [
        `/namespaces/${NS_ID}/import-osi/upload-url`,
        { filename: "metrics.yaml" },
      ],
      [`/namespaces/${NS_ID}/import-osi`, { s3Key: upload.s3Key }],
    ]);
    expect(put).toHaveBeenCalledWith(upload.uploadUrl, {
      method: "PUT",
      body: file,
      headers: { "Content-Type": "application/x-yaml" },
    });
  });

  it("rejects an oversized file before requesting an upload URL", async () => {
    const { wrapper } = makeHarness();
    const { result } = renderHook(() => useImportOsiFile(NS_ID), { wrapper });
    await expect(
      result.current.mutateAsync(makeFile("x".repeat(3 * 1024 * 1024 + 1))),
    ).rejects.toThrow("3 MiB");
    expect(mockPost).not.toHaveBeenCalled();
    expect(put).not.toHaveBeenCalled();
  });

  it.each([
    ["COMPLETED", [{ queryKey: ["metrics", NS_ID] }]],
    ["IN_PROGRESS", []],
  ] as const)(
    "invalidates the expected caches for %s",
    async (status, expected) => {
      mockPost.mockResolvedValueOnce(upload).mockResolvedValueOnce({ status });
      const { wrapper, queryClient } = makeHarness();
      const invalidate = vi.spyOn(queryClient, "invalidateQueries");
      const { result } = renderHook(() => useImportOsiFile(NS_ID), { wrapper });
      await result.current.mutateAsync(makeFile("metrics: []"));
      expect(invalidate.mock.calls.map(([filter]) => filter)).toEqual(expected);
    },
  );

  it.each([
    [
      "upload-url failed",
      () => mockPost.mockRejectedValueOnce(new Error("upload-url failed")),
      0,
      1,
    ],
    [
      "The upload response is missing the URL or S3 key.",
      () => mockPost.mockResolvedValueOnce({ s3Key: upload.s3Key }),
      0,
      1,
    ],
    [
      "The upload response is missing the URL or S3 key.",
      () => mockPost.mockResolvedValueOnce({ uploadUrl: upload.uploadUrl }),
      0,
      1,
    ],
    [
      "S3 upload failed: 403",
      () => {
        mockPost.mockResolvedValueOnce(upload);
        put.mockResolvedValueOnce({ ok: false, status: 403 });
      },
      1,
      1,
    ],
    [
      "import-osi failed",
      () =>
        mockPost
          .mockResolvedValueOnce(upload)
          .mockRejectedValueOnce(new Error("import-osi failed")),
      1,
      2,
    ],
  ] as const)("stops on %s (case %#)", async (message, fail, puts, posts) => {
    fail();
    const { wrapper } = makeHarness();
    const { result } = renderHook(() => useImportOsiFile(NS_ID), { wrapper });
    await expect(result.current.mutateAsync(makeFile("x"))).rejects.toThrow(
      message,
    );
    expect(put).toHaveBeenCalledTimes(puts);
    expect(mockPost).toHaveBeenCalledTimes(posts);
  });
});

it("accepts up to 5 MiB of UTF-8 text for inline OSI", async () => {
  mockPost.mockReset().mockResolvedValue({ status: "COMPLETED" });
  const { wrapper } = makeHarness();
  const { result } = renderHook(() => useImportOsi(NS_ID), { wrapper });
  const content = "é".repeat((5 * 1024 * 1024) / 2);
  await result.current.mutateAsync(content);
  await expect(result.current.mutateAsync(content + "x")).rejects.toThrow(
    "5 MiB",
  );
  expect(mockPost).toHaveBeenCalledTimes(1);
  expect(mockPost).toHaveBeenCalledWith(`/namespaces/${NS_ID}/import-osi`, {
    content,
  });
});

describe("useExportOsi", () => {
  beforeEach(() => {
    mockGet.mockReset();
  });

  it("calls export-osi with no query string when exporting the full namespace", async () => {
    mockGet.mockResolvedValueOnce({ content: 'osi_spec_version: "1.0"\n' });
    const { wrapper } = makeHarness();

    const { result } = renderHook(() => useExportOsi(NS_ID), { wrapper });
    await result.current.mutateAsync();

    expect(mockGet).toHaveBeenCalledWith(`/namespaces/${NS_ID}/export-osi`);
  });

  it("appends a repeated `names` query param for a scoped export", async () => {
    mockGet.mockResolvedValueOnce({ content: 'osi_spec_version: "1.0"\n' });
    const { wrapper } = makeHarness();

    const { result } = renderHook(() => useExportOsi(NS_ID), { wrapper });
    await result.current.mutateAsync({ names: ["metric_a", "metric_b"] });

    expect(mockGet).toHaveBeenCalledWith(
      `/namespaces/${NS_ID}/export-osi?names=metric_a&names=metric_b`,
    );
  });

  it("treats an empty names array the same as exporting everything", async () => {
    mockGet.mockResolvedValueOnce({ content: 'osi_spec_version: "1.0"\n' });
    const { wrapper } = makeHarness();

    const { result } = renderHook(() => useExportOsi(NS_ID), { wrapper });
    await result.current.mutateAsync({ names: [] });

    expect(mockGet).toHaveBeenCalledWith(`/namespaces/${NS_ID}/export-osi`);
  });

  it("rejects when the export request fails", async () => {
    mockGet.mockRejectedValueOnce(new Error("export-osi failed (500)"));
    const { wrapper } = makeHarness();

    const { result } = renderHook(() => useExportOsi(NS_ID), { wrapper });
    await expect(result.current.mutateAsync()).rejects.toThrow(/500/);
  });
});

describe("bulkDeleteInBatches", () => {
  const names = (n: number) => Array.from({ length: n }, (_, i) => `m_${i}`);

  it("sends a list within the server limit as one request", async () => {
    const post = vi.fn().mockResolvedValue({ deleted: 3 });
    const result = await bulkDeleteInBatches({ names: names(3) }, post);
    expect(post).toHaveBeenCalledTimes(1);
    expect(result).toEqual({ deleted: 3 });
  });

  it("splits a list over the server limit into ordered batches and sums the results", async () => {
    const all = names(BULK_DELETE_NAMES_MAX_ITEMS * 2 + 5);
    const post = vi
      .fn()
      .mockResolvedValueOnce({ deleted: BULK_DELETE_NAMES_MAX_ITEMS })
      .mockResolvedValueOnce({
        deleted: BULK_DELETE_NAMES_MAX_ITEMS - 1,
        notFound: ["m_2000"],
      })
      .mockResolvedValueOnce({ deleted: 5 });

    const result = await bulkDeleteInBatches({ names: all }, post);

    expect(post).toHaveBeenCalledTimes(3);
    const sent = post.mock.calls.map(
      (c) => (c[0] as { names: string[] }).names,
    );
    expect(sent.map((b) => b.length)).toEqual([
      BULK_DELETE_NAMES_MAX_ITEMS,
      BULK_DELETE_NAMES_MAX_ITEMS,
      5,
    ]);
    expect(sent.flat()).toEqual(all);
    expect(result).toEqual({
      deleted: BULK_DELETE_NAMES_MAX_ITEMS * 2 + 4,
      notFound: ["m_2000"],
    });
  });

  it("stops at a failing batch and reports what earlier batches deleted", async () => {
    const post = vi
      .fn()
      .mockResolvedValueOnce({ deleted: BULK_DELETE_NAMES_MAX_ITEMS })
      .mockRejectedValueOnce(new Error("Throttled"));

    await expect(
      bulkDeleteInBatches(
        { names: names(BULK_DELETE_NAMES_MAX_ITEMS * 3) },
        post,
      ),
    ).rejects.toThrow(
      `Throttled (${BULK_DELETE_NAMES_MAX_ITEMS} metrics were already deleted; the remaining ${BULK_DELETE_NAMES_MAX_ITEMS * 2} were not confirmed deleted)`,
    );
    expect(post).toHaveBeenCalledTimes(2);
  });

  it("rethrows a first-batch failure unchanged", async () => {
    const error = new Error("Forbidden");
    const post = vi.fn().mockRejectedValueOnce(error);
    await expect(
      bulkDeleteInBatches(
        { names: names(BULK_DELETE_NAMES_MAX_ITEMS + 1) },
        post,
      ),
    ).rejects.toBe(error);
  });
});

describe("useBulkDeleteMetrics", () => {
  beforeEach(() => mockPost.mockReset());

  it("posts each batch to the model view used by the metric list and refreshes the list", async () => {
    mockPost
      .mockResolvedValueOnce({ deleted: BULK_DELETE_NAMES_MAX_ITEMS })
      .mockResolvedValueOnce({ deleted: 1 });
    const { wrapper, queryClient } = makeHarness();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useBulkDeleteMetrics(NS_ID), {
      wrapper,
    });

    const out = await result.current.mutateAsync({
      names: Array.from(
        { length: BULK_DELETE_NAMES_MAX_ITEMS + 1 },
        (_, i) => `m_${i}`,
      ),
    });

    expect(out).toEqual({ deleted: BULK_DELETE_NAMES_MAX_ITEMS + 1 });
    expect(mockPost).toHaveBeenCalledTimes(2);
    expect(mockPost.mock.calls.map(([path]) => path)).toEqual([
      `/namespaces/${NS_ID}/bulk-delete-metrics?view=models`,
      `/namespaces/${NS_ID}/bulk-delete-metrics?view=models`,
    ]);
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["metrics", NS_ID],
    });
  });
});
