// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// The console reads the real GetEvaluateCatalog bodies. The graph aggregate body has
// the typed metricFilterFields; the governed graph metric's body has none. Both are written by the metric-service handler
// (test_graph_value_aggregates_catalog.py, test_graph_route_metrics.py).

import { describe, it, expect } from "vitest";
import t1a from "@test-fixtures/t1a-catalog-and-calls.json";
import feat1c from "@test-fixtures/evaluate-graph-metric-call.json";
import type {
  EvaluateCatalog,
  EvaluateCatalogFilterField,
} from "./use-evaluate-metrics";

// The new member types as served, with no cast. The rest of a JSON body widens its literal unions (a parameter's
// type to string), so it is cast as in the panel's other contract tests.
const served: EvaluateCatalogFilterField[] = t1a.catalog.metricFilterFields;
const withFields: EvaluateCatalog = {
  ...(t1a.catalog as unknown as EvaluateCatalog),
  metricFilterFields: served,
};
const without = feat1c.catalog as unknown as EvaluateCatalog;

describe("GetEvaluateCatalog exposes each graph metric's typed filter fields", () => {
  it("types each entry with exactly the Smithy member's four fields", () => {
    const entries: EvaluateCatalogFilterField[] =
      withFields.metricFilterFields ?? [];
    expect(entries).toHaveLength(12);
    for (const entry of entries)
      expect(Object.keys(entry).sort()).toEqual([
        "entityClass",
        "entityId",
        "field",
        "metricId",
      ]);
  });

  it("names a metric and an entity of the same catalog in every entry", () => {
    const metrics = new Set(withFields.metrics.map((m) => m.metricId));
    const entities = new Set(withFields.entities.map((e) => e.entityId));
    for (const entry of withFields.metricFilterFields ?? []) {
      expect(metrics.has(entry.metricId)).toBe(true);
      expect(entities.has(entry.entityId)).toBe(true);
    }
  });

  it("keeps metric documents as stored, with no filterFields key", () => {
    for (const metric of withFields.metrics)
      expect(Object.keys(metric)).not.toContain("filterFields");
  });

  it("reads a catalog without the list as before", () => {
    expect(without.metricFilterFields).toBeUndefined();
    expect(without.metrics.length).toBeGreaterThan(0);
  });
});
