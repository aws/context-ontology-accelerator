// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import contract from "@test-fixtures/graph-segment-create-body.json";
import {
  useCreateGraphMetric,
  useSaveMeasuredMetric,
} from "./use-graph-metric";
import { coaNativeExportKey } from "./use-graph-definitions";
import {
  GraphMetricRefusal,
  MeasuredSaveIncomplete,
} from "../pages/graph-metric-errors";
import type { GovernedModelBody } from "../pages/graph-metric-documents";

const mockPost = vi.fn();

vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => ({
    post: mockPost,
    get: vi.fn(),
    put: vi.fn(),
    del: vi.fn(),
  }),
}));

const NS = "550e8400-e29b-41d4-a716-446655440000";
const BODY = contract.body as GovernedModelBody;
const UNIFIED = `/namespaces/${NS}/import-metrics`;
const payload = (body: GovernedModelBody, dryRun = false) => ({
  ...body,
  documentFormat: "governed-documents",
  ...(dryRun ? { dryRun: true } : {}),
});
const validation = (report: Record<string, unknown>) => ({
  documentFormat: "governed-documents",
  result: { validation: report },
});
const imported = (count: number) => ({
  documentFormat: "governed-documents",
  result: { governedDocuments: { imported: count, refused: [] } },
});

function harness() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: React.ReactNode }) =>
    React.createElement(QueryClientProvider, { client: queryClient }, children);
  return { wrapper, queryClient };
}

describe("useCreateGraphMetric", () => {
  beforeEach(() => {
    mockPost.mockReset();
  });

  it("validates the body, then imports the same body", async () => {
    mockPost.mockImplementation((_path: string, body: { dryRun?: boolean }) =>
      Promise.resolve(
        body.dryRun === true ? validation({ valid: true }) : imported(3),
      ),
    );
    const { result } = renderHook(() => useCreateGraphMetric(NS), harness());
    expect(await result.current.mutateAsync(BODY)).toEqual({ imported: 3 });
    expect(mockPost.mock.calls).toEqual([
      [UNIFIED, payload(BODY, true)],
      [UNIFIED, payload(BODY)],
    ]);
  });

  it("a refused body is a GraphMetricRefusal with the service's code and message, and nothing is imported", async () => {
    mockPost.mockResolvedValue(
      validation({
        valid: false,
        code: "unsupported_syntax",
        message: "a subquery is not supported",
      }),
    );
    const { result } = renderHook(() => useCreateGraphMetric(NS), harness());
    const refused = await result.current.mutateAsync(BODY).catch((e) => e);
    expect(refused).toBeInstanceOf(GraphMetricRefusal);
    expect(refused).toMatchObject({
      code: "unsupported_syntax",
      message: "a subquery is not supported",
    });
    expect(mockPost).toHaveBeenCalledTimes(1);
  });

  it("a commit returning a validation report cannot be reported as a successful save", async () => {
    mockPost.mockResolvedValue(validation({ valid: true }));
    const { result } = renderHook(() => useCreateGraphMetric(NS), harness());
    await expect(result.current.mutateAsync(BODY)).rejects.toThrow(
      "the metric service refused this metric",
    );
    expect(mockPost).toHaveBeenCalledTimes(2);
  });
});

describe("useSaveMeasuredMetric: the member dataset first, then the segment and metric", () => {
  const WIDEN = {
    ...BODY,
    documents: BODY.documents.slice(0, 1),
    replace: true,
  };
  const CREATE = { ...BODY, documents: BODY.documents.slice(1) };
  /** The service's answers: each validation of CREATE takes the next of `creates`; everything else is admitted. */
  const answering = (...creates: Array<Record<string, unknown>>) => {
    const queue = [...creates];
    return (_path: string, body: GovernedModelBody & { dryRun?: boolean }) =>
      Promise.resolve(
        body.dryRun === true
          ? validation(
              body.documents === CREATE.documents
                ? (queue.shift() ?? { valid: true })
                : { valid: true },
            )
          : imported(1),
      );
  };
  const refused = (code: string) => ({ valid: false, code, message: "x" });
  const MISSING_FIELD = refused("unknown_reference");

  beforeEach(() => {
    mockPost.mockReset();
  });

  it("checks the segment and metric before anything is written, then validates and imports each request in turn", async () => {
    mockPost.mockImplementation(answering(MISSING_FIELD));
    const { result } = renderHook(() => useSaveMeasuredMetric(NS), harness());
    await result.current.mutateAsync([WIDEN, CREATE]);
    expect(mockPost.mock.calls).toEqual([
      [UNIFIED, payload(CREATE, true)],
      [UNIFIED, payload(WIDEN, true)],
      [UNIFIED, payload(WIDEN)],
      [UNIFIED, payload(CREATE, true)],
      [UNIFIED, payload(CREATE)],
    ]);
  });

  it("a visible taken name is refused before the dataset gains its field", async () => {
    mockPost.mockImplementation(answering(refused("duplicate_name")));
    const { result } = renderHook(() => useSaveMeasuredMetric(NS), harness());
    const failed = await result.current
      .mutateAsync([WIDEN, CREATE])
      .catch((e) => e);
    expect(failed).toBeInstanceOf(GraphMetricRefusal);
    expect(failed).not.toBeInstanceOf(MeasuredSaveIncomplete);
    expect(failed).toMatchObject({ code: "duplicate_name" });
    expect(mockPost.mock.calls).toEqual([[UNIFIED, payload(CREATE, true)]]);
  });

  it("any other refusal of the segment and metric also stops the save before anything is written", async () => {
    mockPost.mockImplementation(answering(refused("unsupported_syntax")));
    const { result } = renderHook(() => useSaveMeasuredMetric(NS), harness());
    const failed = await result.current
      .mutateAsync([WIDEN, CREATE])
      .catch((e) => e);
    expect(failed).toMatchObject({ code: "unsupported_syntax" });
    expect(mockPost.mock.calls).toEqual([[UNIFIED, payload(CREATE, true)]]);
  });

  it("a refusal after the dataset was saved says so: MeasuredSaveIncomplete, with the refusal as its cause", async () => {
    mockPost.mockImplementation(
      answering(MISSING_FIELD, refused("duplicate_name")),
    );
    const { result } = renderHook(() => useSaveMeasuredMetric(NS), harness());
    const failed = await result.current
      .mutateAsync([WIDEN, CREATE])
      .catch((e) => e);
    expect(failed).toBeInstanceOf(MeasuredSaveIncomplete);
    expect(failed.saved).toBe(1);
    expect(failed.cause).toBeInstanceOf(GraphMetricRefusal);
    expect(failed.cause).toMatchObject({ code: "duplicate_name" });
  });

  it("a single request is validated once and imported: nothing comes before it", async () => {
    mockPost.mockImplementation(answering(refused("duplicate_name")));
    const { result } = renderHook(() => useSaveMeasuredMetric(NS), harness());
    const failed = await result.current.mutateAsync([CREATE]).catch((e) => e);
    expect(failed).toBeInstanceOf(GraphMetricRefusal);
    expect(failed).not.toBeInstanceOf(MeasuredSaveIncomplete);
    expect(mockPost.mock.calls).toEqual([[UNIFIED, payload(CREATE, true)]]);
  });

  it("reads the namespace again after a failure too, so a retry starts from what is stored", async () => {
    mockPost.mockImplementation(answering(refused("duplicate_name")));
    const { wrapper, queryClient } = harness();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useSaveMeasuredMetric(NS), { wrapper });
    await result.current.mutateAsync([WIDEN, CREATE]).catch(() => undefined);
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: coaNativeExportKey(NS),
    });
  });
});
