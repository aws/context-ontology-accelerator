// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Infer-job polling safety rails. The job-status hook must not poll
 * forever (hard attempt cap) and must ease off a long-running job (exponential
 * backoff with a ceiling) rather than hammering the API every 5s indefinitely.
 * These are the pure invariants behind `useInferRulesJob`'s `refetchInterval`.
 */
import { describe, it, expect, beforeEach } from "vitest";
import { renderHook, act } from "@testing-library/react";
import {
  pollBackoffMs,
  POLL_MAX_ATTEMPTS,
  usePersistentJobId,
} from "./use-rules";

describe("infer-job poll backoff and cap", () => {
  it("starts at the 5s base interval", () => {
    expect(pollBackoffMs(0)).toBe(5000);
    // first 4 polls stay at the base (step every 4 attempts)
    expect(pollBackoffMs(3)).toBe(5000);
  });

  it("backs off exponentially after the first window", () => {
    expect(pollBackoffMs(4)).toBe(10_000);
    expect(pollBackoffMs(8)).toBe(20_000);
  });

  it("never exceeds the 30s ceiling, even for large attempt counts", () => {
    expect(pollBackoffMs(12)).toBe(30_000);
    expect(pollBackoffMs(100)).toBe(30_000);
    expect(pollBackoffMs(POLL_MAX_ATTEMPTS)).toBe(30_000);
  });

  it("is monotonically non-decreasing (never speeds polling back up)", () => {
    let prev = 0;
    for (let a = 0; a <= 64; a++) {
      const cur = pollBackoffMs(a);
      expect(cur).toBeGreaterThanOrEqual(prev);
      prev = cur;
    }
  });

  it("enforces a finite hard attempt cap", () => {
    expect(POLL_MAX_ATTEMPTS).toBeGreaterThan(0);
    expect(Number.isFinite(POLL_MAX_ATTEMPTS)).toBe(true);
  });
});

describe("usePersistentJobId (navigation-durable job id)", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
  });

  it("rehydrates a previously stored job id on mount", () => {
    window.sessionStorage.setItem("coa.rules.inferJob.ns-1", "job-abc");
    const { result } = renderHook(() => usePersistentJobId("infer", "ns-1"));
    expect(result.current[0]).toBe("job-abc");
  });

  it("persists a set id and clears it on null (per namespace + kind)", () => {
    const { result } = renderHook(() => usePersistentJobId("import", "ns-1"));
    expect(result.current[0]).toBeNull();

    act(() => result.current[1]("job-xyz"));
    expect(result.current[0]).toBe("job-xyz");
    expect(window.sessionStorage.getItem("coa.rules.importJob.ns-1")).toBe(
      "job-xyz",
    );

    act(() => result.current[1](null));
    expect(result.current[0]).toBeNull();
    expect(
      window.sessionStorage.getItem("coa.rules.importJob.ns-1"),
    ).toBeNull();
  });

  it("scopes storage by kind so infer and import do not collide", () => {
    const infer = renderHook(() => usePersistentJobId("infer", "ns-1"));
    const imp = renderHook(() => usePersistentJobId("import", "ns-1"));
    act(() => infer.result.current[1]("infer-job"));
    act(() => imp.result.current[1]("import-job"));
    expect(window.sessionStorage.getItem("coa.rules.inferJob.ns-1")).toBe(
      "infer-job",
    );
    expect(window.sessionStorage.getItem("coa.rules.importJob.ns-1")).toBe(
      "import-job",
    );
  });

  // A dismissed terminal alert must STAY dismissed across navigate-away→back.
  // Dismissal is persisted under the `inferDismissed`/`dryRunDismissed` kinds;
  // on remount the dismissed id rehydrates to the same value as the
  // (also-persisted) job id, so the alert render guard (dismissedId !== jobId)
  // keeps it hidden.
  it("dismissed-job kind survives remount (does not resurrect a dismissed alert)", () => {
    const first = renderHook(() =>
      usePersistentJobId("inferDismissed", "ns-1"),
    );
    act(() => first.result.current[1]("job-xyz"));
    expect(
      window.sessionStorage.getItem("coa.rules.inferDismissedJob.ns-1"),
    ).toBe("job-xyz");
    // Simulate a remount (navigate away and back): a fresh hook instance must
    // rehydrate the dismissed id rather than start at null.
    const remounted = renderHook(() =>
      usePersistentJobId("inferDismissed", "ns-1"),
    );
    expect(remounted.result.current[0]).toBe("job-xyz");
  });

  it("dismissed-job kind is namespace-scoped (no cross-namespace leak)", () => {
    const a = renderHook(() => usePersistentJobId("dryRunDismissed", "ns-a"));
    act(() => a.result.current[1]("job-a"));
    const b = renderHook(() => usePersistentJobId("dryRunDismissed", "ns-b"));
    // ns-b must NOT inherit ns-a's dismissal.
    expect(b.result.current[0]).toBeNull();
    expect(
      window.sessionStorage.getItem("coa.rules.dryRunDismissedJob.ns-a"),
    ).toBe("job-a");
  });
});
