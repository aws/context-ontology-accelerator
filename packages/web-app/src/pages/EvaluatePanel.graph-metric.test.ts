// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// The Evaluate panel's real call for a governed graph metric, and how it shows the
// answer. The server side of the same fixture is test_graph_route_metrics.py.

import { describe, it, expect } from "vitest";
import contract from "@test-fixtures/evaluate-graph-metric-call.json";
import { buildRequest, summarize } from "./EvaluatePanel";
import { exactJsonStringify } from "../utils/exact-json";
import type {
  EvaluateCatalog,
  EvaluateMetricsOutput,
} from "../api-hooks/use-evaluate-metrics";

const catalog = contract.catalog as unknown as EvaluateCatalog;
type Choices = Parameters<typeof buildRequest>[1];

describe("the Evaluate panel's graph metric call", () => {
  it.each(contract.calls)("$name: the body the panel sends", (call) => {
    const choices = {
      ...call.choices,
      conditions: call.choices.conditions.map((c) => ({
        ...c,
        segment: catalog.segments.find((s) => s.segmentId === c.segmentId),
      })),
    } as unknown as Choices;
    const sent = JSON.parse(
      exactJsonStringify(buildRequest(catalog, choices)) ?? "null",
    );
    expect(sent).toEqual(call.body);
  });

  it.each(contract.calls)("$name: the answer as the panel shows it", (call) => {
    const answer = {
      ...call.answer,
      answerExecutions: 1,
    } as unknown as EvaluateMetricsOutput;
    expect(summarize(answer)).toBe(call.summary);
  });
});
