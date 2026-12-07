// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { useDeleteGovernedObject } from "./use-graph-metric";

const mockDel = vi.fn();
const apiClient = { post: vi.fn(), get: vi.fn(), put: vi.fn(), del: mockDel };

vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => apiClient,
}));

const NS_ID = "550e8400-e29b-41d4-a716-446655440000";

function deleting(kind: "segment" | "metric") {
  const queryClient = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: React.ReactNode }) =>
    React.createElement(QueryClientProvider, { client: queryClient }, children);
  return renderHook(() => useDeleteGovernedObject(NS_ID, kind), { wrapper });
}

describe("useDeleteGovernedObject", () => {
  it("deletes a metric through view=models, which deletes a metric of any kind", async () => {
    mockDel.mockResolvedValue(undefined);
    const { result } = deleting("metric");
    await result.current.mutateAsync("net revenue");
    expect(mockDel).toHaveBeenCalledWith(
      `/namespaces/${NS_ID}/metrics/net%20revenue?view=models`,
    );
  });

  it("deletes a segment by id", async () => {
    mockDel.mockResolvedValue(undefined);
    const { result } = deleting("segment");
    await result.current.mutateAsync("01J00000000000000000000S01");
    expect(mockDel).toHaveBeenCalledWith(
      `/namespaces/${NS_ID}/segments/01J00000000000000000000S01`,
    );
  });
});
