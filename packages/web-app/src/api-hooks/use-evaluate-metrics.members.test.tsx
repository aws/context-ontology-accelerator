// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  useEvaluateMetrics,
  type EvaluateMetricsInput,
  type EvaluateMetricsOutput,
} from "./use-evaluate-metrics";

const api = vi.hoisted(() => ({ post: vi.fn() }));
vi.mock("@components/ApiClientProvider", () => ({ useApiClient: () => api }));
const input: EvaluateMetricsInput = {
  entity: "household",
  read: "members",
  maxMembers: 40,
  segmentLogic: "AND",
  segments: [{ segment: "appAffinity", params: { app: "streamflix" } }],
};
const refused: EvaluateMetricsOutput = {
  status: "refused",
  code: "row_limit",
  answerExecutions: 1,
};

function wrapper({ children }: { children: React.ReactNode }) {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
const evaluate = (body: EvaluateMetricsInput) =>
  renderHook(() => useEvaluateMetrics("namespace"), {
    wrapper,
  }).result.current.mutateAsync(body);
beforeEach(() => api.post.mockReset());

describe("a members read above its listing bound", () => {
  it.each([
    { code: "row_limit", initialExecutions: 1 },
    { code: "out_of_bounds", initialExecutions: 0 },
  ])(
    "returns the exact count after $code for the same entity and segment bindings",
    async ({ code, initialExecutions }) => {
      api.post
        .mockResolvedValueOnce({
          ...refused,
          code,
          answerExecutions: initialExecutions,
        })
        .mockResolvedValueOnce({
          status: "ok",
          value: "65",
          answerExecutions: 1,
        });
      const answer = await evaluate(input);
      expect(api.post.mock.calls).toEqual([
        ["/namespaces/namespace/evaluate-metrics", input],
        [
          "/namespaces/namespace/evaluate-metrics",
          {
            entity: "household",
            metrics: ["member_count"],
            segmentLogic: "AND",
            segments: input.segments,
          },
        ],
      ]);
      expect(answer).toMatchObject({
        status: "ok",
        value: "65",
        memberListOmission: code,
        answerExecutions: initialExecutions + 1,
      });
      expect(input.maxMembers).toBe(40);
      expect(input.read).toBe("members");
    },
  );
  it("keeps a successful member list without a count request", async () => {
    const answer: EvaluateMetricsOutput = {
      status: "ok",
      members: [{ kind: "RDF_IRI", value: "urn:member:1" }],
      answerExecutions: 1,
    };
    api.post.mockResolvedValue(answer);
    expect(await evaluate(input)).toEqual(answer);
    expect(api.post).toHaveBeenCalledTimes(1);
  });
  it.each(["guard_denied", "execution_timeout"])(
    "keeps the %s refusal",
    async (code) => {
      const answer = { ...refused, code };
      api.post.mockResolvedValue(answer);
      expect(await evaluate(input)).toEqual(answer);
      expect(api.post).toHaveBeenCalledTimes(1);
    },
  );
  it("keeps invalid parameter bounds refused on the count request", async () => {
    const bounded: EvaluateMetricsInput = {
      ...input,
      segments: [{ segment: "score", params: { minScore: 1.5 } }],
    };
    const invalid: EvaluateMetricsOutput = {
      status: "refused",
      code: "out_of_bounds",
      answerExecutions: 0,
    };
    api.post.mockResolvedValue(invalid);
    expect(await evaluate(bounded)).toEqual(invalid);
    expect(api.post.mock.calls.map((call) => call[1].segments)).toEqual([
      bounded.segments,
      bounded.segments,
    ]);
  });
  it("does not replace a measure's row-limit refusal with a member count", async () => {
    api.post.mockResolvedValue(refused);
    expect(
      await evaluate({ entity: "household", metrics: ["revenue"] }),
    ).toEqual(refused);
    expect(api.post).toHaveBeenCalledTimes(1);
  });
  it("shows a failed count as a refusal without claiming a count or member list", async () => {
    const failed = { ...refused, code: "execution_timeout" };
    api.post.mockResolvedValueOnce(refused).mockResolvedValueOnce(failed);
    expect(await evaluate(input)).toEqual({
      ...failed,
      answerExecutions: 2,
    });
  });
});
