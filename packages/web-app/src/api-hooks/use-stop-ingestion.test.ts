// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { renderHook, waitFor, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";
import React from "react";
import { useStopIngestion } from "./use-stop-ingestion";

const mockSend = vi.fn();

vi.mock("@components/ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => ({ send: mockSend }),
}));

beforeEach(() => {
  mockSend.mockReset();
});

function createWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return {
    wrapper: ({ children }: { children: React.ReactNode }) =>
      React.createElement(
        QueryClientProvider,
        { client: queryClient },
        children,
      ),
    queryClient,
  };
}

const REQUEST = {
  expectedRunId: "4a7c45c7-a837-4d4d-85c9-e2edc4c52f03",
  expectedGeneration: 3,
  clientRequestToken: "a70350a4-abf1-4d52-9ed4-1452b04be539",
};

const ACCEPTED = {
  sourceId: "src-1",
  status: "STOPPING",
  runId: REQUEST.expectedRunId,
  generation: 3,
};

describe("useStopIngestion", () => {
  it("sends the run identity and token for this source", async () => {
    mockSend.mockResolvedValueOnce(ACCEPTED);
    const { wrapper } = createWrapper();

    const { result } = renderHook(() => useStopIngestion("ns-1", "src-1"), {
      wrapper,
    });

    act(() => {
      result.current.mutate(REQUEST);
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockSend).toHaveBeenCalledOnce();
    expect(mockSend.mock.calls[0][0].input).toEqual({
      namespaceId: "ns-1",
      sourceId: "src-1",
      ...REQUEST,
    });
  });

  it("invalidates the source AND calls the caller's onSuccess", async () => {
    // A caller's onSuccess must not replace the invalidation: without the
    // refetch the page would keep showing the run as still scanning.
    mockSend.mockResolvedValueOnce(ACCEPTED);
    const { wrapper, queryClient } = createWrapper();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const onSuccess = vi.fn();

    const { result } = renderHook(
      () => useStopIngestion("ns-1", "src-1", { onSuccess }),
      { wrapper },
    );

    act(() => {
      result.current.mutate(REQUEST);
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["source", "ns-1", "src-1"],
    });
    expect(onSuccess).toHaveBeenCalledOnce();
    expect(onSuccess.mock.calls[0][0]).toEqual(ACCEPTED);
    expect(onSuccess.mock.calls[0][1]).toEqual(REQUEST);
  });

  it("surfaces a refused stop as the mutation error", async () => {
    mockSend.mockRejectedValueOnce(
      Object.assign(new Error("UnknownError"), { code: "RUN_CHANGED" }),
    );
    const { wrapper, queryClient } = createWrapper();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    const { result } = renderHook(() => useStopIngestion("ns-1", "src-1"), {
      wrapper,
    });

    act(() => {
      result.current.mutate(REQUEST);
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toMatchObject({ code: "RUN_CHANGED" });
    expect(invalidateSpy).not.toHaveBeenCalled();
  });
});
