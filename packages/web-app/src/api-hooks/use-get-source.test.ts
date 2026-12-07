// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { renderHook } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";
import { useGetSource } from "./use-get-source";

// Capture the options useGetSource hands to useQuery, so the polling decision
// can be checked per status without driving timers.
const useQueryMock = vi.hoisted(() => vi.fn(() => ({})));

vi.mock("@tanstack/react-query", () => ({ useQuery: useQueryMock }));

vi.mock("@components/ControlPlaneClientProvider", () => ({
  useControlPlaneClient: () => ({ send: vi.fn() }),
}));

type RefetchInterval = (query: {
  state: { data?: { body?: { status?: string } } };
}) => number | false;

function refetchIntervalFor(status: string) {
  renderHook(() => useGetSource("ns-1", "src-1"));
  const options = (useQueryMock.mock.calls.at(-1) as unknown[])[0] as {
    refetchInterval: RefetchInterval;
  };
  return options.refetchInterval({ state: { data: { body: { status } } } });
}

describe("useGetSource polling", () => {
  it.each(["SCANNING", "STOPPING"])("polls while the source is %s", (s) => {
    // STOPPING lasts while the stopped run's data is removed; the page has to
    // keep polling to reach SCAN_STOPPED or STOP_FAILED on its own.
    expect(refetchIntervalFor(s)).toBe(10_000);
  });

  it.each(["COMPLETED", "SCAN_STOPPED", "STOP_FAILED"])(
    "stops polling once the source is %s",
    (s) => {
      expect(refetchIntervalFor(s)).toBe(false);
    },
  );
});
