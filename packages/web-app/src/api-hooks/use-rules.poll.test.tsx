// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The job poller counts real polls. React Query re-evaluates `refetchInterval`
 * on every render, so a counter kept inside it would count renders and end
 * polling (showing "Still working") long before the job had been polled the
 * capped number of times. Polling stops at the cap, starts again for a new
 * job, and survives a first fetch that failed.
 */
import * as React from "react";
import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { POLL_MAX_ATTEMPTS, useInferRulesJob, useListRules } from "./use-rules";

const get = vi.fn();

vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => ({ get }),
}));

function wrapper({ children }: { children: React.ReactNode }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

/** Longest gap between polls (the backoff ceiling) plus slack. */
const MAX_GAP_MS = 31_000;

beforeEach(() => {
  get.mockReset();
  get.mockResolvedValue({ status: "IN_PROGRESS" });
});

afterEach(() => {
  vi.useRealTimers();
});

describe("job poller attempt counting", () => {
  it("does not count re-renders as polls", async () => {
    const { result, rerender } = renderHook(
      () => useInferRulesJob("ns-1", "job-1"),
      { wrapper },
    );
    await waitFor(() =>
      expect(result.current.data?.status).toBe("IN_PROGRESS"),
    );

    for (let i = 0; i < 200; i++) rerender();

    expect(get).toHaveBeenCalledTimes(1);
    expect(result.current.pollExhausted).toBe(false);
  });

  it("stops after POLL_MAX_ATTEMPTS polls and says so", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { result } = renderHook(() => useInferRulesJob("ns-1", "job-1"), {
      wrapper,
    });
    for (let i = 0; i <= POLL_MAX_ATTEMPTS + 2; i++) {
      await vi.advanceTimersByTimeAsync(MAX_GAP_MS);
    }
    await waitFor(() => expect(result.current.pollExhausted).toBe(true));
    const calls = get.mock.calls.length;
    expect(calls).toBe(POLL_MAX_ATTEMPTS + 1);
    await vi.advanceTimersByTimeAsync(MAX_GAP_MS * 3);
    expect(get).toHaveBeenCalledTimes(calls);
  });

  it("counts again from zero for a new job", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { result, rerender } = renderHook(
      ({ jobId }) => useInferRulesJob("ns-1", jobId),
      { wrapper, initialProps: { jobId: "job-1" } },
    );
    for (let i = 0; i <= POLL_MAX_ATTEMPTS + 2; i++) {
      await vi.advanceTimersByTimeAsync(MAX_GAP_MS);
    }
    await waitFor(() => expect(result.current.pollExhausted).toBe(true));

    rerender({ jobId: "job-2" });
    await waitFor(() => expect(result.current.pollExhausted).toBe(false));
    const before = get.mock.calls.length;
    await vi.advanceTimersByTimeAsync(MAX_GAP_MS);
    expect(get.mock.calls.length).toBeGreaterThan(before);
    expect(get).toHaveBeenLastCalledWith(
      "/namespaces/ns-1/rules/infer/jobs/job-2",
    );
  });

  it("keeps polling when the first fetch failed", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    get.mockRejectedValueOnce(new Error("503"));
    get.mockResolvedValue({ status: "COMPLETED", inferredCount: 2 });
    const { result } = renderHook(() => useInferRulesJob("ns-1", "job-1"), {
      wrapper,
    });
    await vi.advanceTimersByTimeAsync(MAX_GAP_MS);
    await waitFor(() => expect(result.current.data?.status).toBe("COMPLETED"));
    expect(get).toHaveBeenCalledTimes(2);
  });
});

describe("useListRules", () => {
  it("follows nextToken so every rule is listed", async () => {
    const rule = (i: number) => ({
      ruleId: `r${i}`,
      name: `rule ${i}`,
      kind: "value",
      source: "user_added",
      status: i % 2 ? "active" : "pending_review",
    });
    get.mockImplementation(async (path: string) =>
      path.includes("nextToken=200")
        ? { rules: Array.from({ length: 50 }, (_, i) => rule(200 + i)) }
        : {
            rules: Array.from({ length: 200 }, (_, i) => rule(i)),
            nextToken: "200",
          },
    );
    const { result } = renderHook(() => useListRules("ns-1", {}), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.rules).toHaveLength(250);
    expect(get).toHaveBeenCalledTimes(2);
  });
});
