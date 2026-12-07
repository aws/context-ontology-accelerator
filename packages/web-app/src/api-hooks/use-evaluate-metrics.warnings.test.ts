// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  useEvaluateCatalog,
  useEvaluateMetrics,
  type EvaluateCatalog,
  type EvaluateMetricsOutput,
  type EvaluateWarning,
} from "./use-evaluate-metrics";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("@components/ApiClientProvider", () => ({ useApiClient: () => api }));

function wrapper({ children }: { children: React.ReactNode }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return React.createElement(QueryClientProvider, { client }, children);
}

const warning: EvaluateWarning = {
  code: "shadowed_metric",
  metric: "revenue",
  message:
    "the metric store also holds a metric named 'revenue'; GetMetric shows that copy",
};
const catalog: EvaluateCatalog = { entities: [], segments: [], metrics: [] };

beforeEach(() => {
  api.get.mockReset();
  api.post.mockReset();
});

describe("the catalog", () => {
  it("is read once", async () => {
    api.get.mockResolvedValue(catalog);
    const { result } = renderHook(() => useEvaluateCatalog("namespace"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(api.get).toHaveBeenCalledTimes(1);
  });
});

describe("Evaluate clients retain optional advisory notes", () => {
  it.each(["shadowed_metric", "future_advisory"])(
    "retains a catalog note with code %s",
    async (code) => {
      const body: EvaluateCatalog = {
        ...catalog,
        warnings: [{ ...warning, code }],
      };
      api.get.mockResolvedValue(body);
      const { result } = renderHook(() => useEvaluateCatalog("namespace"), {
        wrapper,
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(api.get).toHaveBeenCalledWith(
        "/namespaces/namespace/evaluate-metrics/catalog",
      );
      expect(result.current.data).toEqual(body);
    },
  );

  it("reads a catalog with no advisory member", async () => {
    api.get.mockResolvedValue(catalog);
    const { result } = renderHook(() => useEvaluateCatalog("namespace"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(catalog);
    expect(result.current.data?.warnings).toBeUndefined();
  });

  it("retains the same note on an evaluated answer", async () => {
    const answer: EvaluateMetricsOutput = {
      status: "ok",
      value: "17",
      answerExecutions: 1,
      warnings: [warning],
    };
    api.post.mockResolvedValue(answer);
    const { result } = renderHook(() => useEvaluateMetrics("namespace"), {
      wrapper,
    });
    const input = { entity: "orders", metrics: ["revenue"] };
    expect(await result.current.mutateAsync(input)).toEqual(answer);
    expect(api.post).toHaveBeenCalledWith(
      "/namespaces/namespace/evaluate-metrics",
      input,
    );
  });
});
