// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The rule mutation hooks: UpdateRule sends the `expectedUpdatedAt` it is given
 * and refetches on a 409 `rule_changed` (and only that 409); PublishRules sends
 * `confirmEmpty` only when it is confirmed. useGetRule does not refetch on focus.
 */
import * as React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import {
  focusManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { ApiError } from "@components/ApiClientProvider";
import { useGetRule, usePublishRules, useUpdateRule } from "./use-rules";

const get = vi.fn();
const put = vi.fn();
const post = vi.fn();

vi.mock("@components/ApiClientProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@components/ApiClientProvider")>()),
  useApiClient: () => ({ get, put, post }),
}));

let client: QueryClient;
function wrapper({ children }: { children: React.ReactNode }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  get.mockReset();
  put.mockReset();
  post.mockReset();
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
});

describe("useUpdateRule", () => {
  it("sends expectedUpdatedAt in the body", async () => {
    put.mockResolvedValue({ rule: {} });
    const { result } = renderHook(() => useUpdateRule("ns", "r1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({
        name: "n",
        expectedUpdatedAt: "2026-11-20T15:00:00+00:00",
      }),
    );
    expect(put).toHaveBeenCalledWith("/namespaces/ns/rules/r1", {
      name: "n",
      expectedUpdatedAt: "2026-11-20T15:00:00+00:00",
    });
  });

  it("refetches the rule after a 409 rule_changed", async () => {
    put.mockRejectedValue(new ApiError(409, "rule_changed", "changed"));
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useUpdateRule("ns", "r1"), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ name: "n" }).catch(() => {});
    });
    expect(spy).toHaveBeenCalledWith({ queryKey: ["rules", "ns", "r1"] });
  });

  it("does not refetch after a 409 name clash", async () => {
    put.mockRejectedValue(new ApiError(409, "", "name already exists"));
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useUpdateRule("ns", "r1"), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ name: "n" }).catch(() => {});
    });
    expect(spy).not.toHaveBeenCalled();
  });
});

describe("usePublishRules", () => {
  it("sends confirmEmpty only when confirmed", async () => {
    post.mockResolvedValue({ constraintsPublished: 0, rulesPublished: 0 });
    const { result } = renderHook(() => usePublishRules("ns"), { wrapper });
    await act(() => result.current.mutateAsync({}));
    expect(post).toHaveBeenLastCalledWith("/namespaces/ns/rules/publish", {});
    await act(() => result.current.mutateAsync({ confirmEmpty: true }));
    expect(post).toHaveBeenLastCalledWith("/namespaces/ns/rules/publish", {
      confirmEmpty: true,
    });
  });
});

describe("useGetRule", () => {
  it("does not refetch when the window regains focus", async () => {
    get.mockResolvedValue({ rule: { ruleId: "r1" } });
    const { result } = renderHook(() => useGetRule("ns", "r1"), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    // The cached copy is stale by now, so a focus-triggered refetch would run.
    client.setQueryDefaults(["rules", "ns", "r1"], { staleTime: 0 });
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await new Promise((r) => setTimeout(r, 50));
    expect(get).toHaveBeenCalledTimes(1);
  });
});
