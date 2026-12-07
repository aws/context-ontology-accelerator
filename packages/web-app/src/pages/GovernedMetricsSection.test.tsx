// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, within } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";
import { GovernedMetricsSection } from "./GovernedMetricsSection";
let mockCatalog: unknown = undefined;

vi.mock("../api-hooks/use-evaluate-metrics", () => ({
  useEvaluateCatalog: () => ({ data: mockCatalog, isLoading: false }),
}));

let mockMayAuthor = true;
vi.mock("@api-hooks/use-authoring-access", () => ({
  useMayAuthor: () => mockMayAuthor,
}));

let mockSubType = "RDF_SPARQL";
let mockPages:
  | { items: { sourceId: string; sourceSubType: string }[] }[]
  | null = null;
const listSourcesArgs: unknown[][] = [];

vi.mock("../api-hooks/use-list-sources", () => ({
  useListSources: (...args: unknown[]) => {
    listSourcesArgs.push(args);
    return {
      data: {
        pages: mockPages ?? [
          { items: [{ sourceId: "s1", sourceSubType: mockSubType }] },
        ],
      },
    };
  },
}));

describe("GovernedMetricsSection", () => {
  it("lists the catalog's aggregate metrics, in its order, with kind, dataset and description", () => {
    mockCatalog = {
      entities: [],
      segments: [],
      metrics: [
        {
          metricId: "m2",
          name: "score_max",
          dataset: "records",
          measure: { agg: "MAX", field: "records.score" },
        },
        {
          metricId: "m1",
          name: "score_avg",
          description: "The average score.",
          measure: { agg: "AVG", field: "records.score" },
        },
      ],
    };
    render(<GovernedMetricsSection namespaceId="ns-1" />);
    expect(screen.getByText("Aggregate metrics")).toBeInTheDocument();
    expect(screen.getByText("(2)")).toBeInTheDocument();
    const rows = within(screen.getByRole("table")).getAllByRole("row").slice(1);
    expect(
      rows.map((r) =>
        within(r)
          .getAllByRole("cell")
          .slice(1)
          .map((c) => c.textContent),
      ),
    ).toEqual([
      ["score_max", "MAX", "records", "—"],
      ["score_avg", "AVG", "—", "The average score."],
    ]);
    expect(
      screen.getByRole("button", { name: "Delete metric" }),
    ).toBeDisabled();
  });

  it("renders nothing on a SQL workspace, whose governed metrics are its SQL metrics", () => {
    mockSubType = "GLUE_DATABASE";
    mockCatalog = {
      entities: [],
      segments: [],
      metrics: [{ metricId: "m1", name: "score_avg", measure: { agg: "AVG" } }],
    };
    const { container } = render(<GovernedMetricsSection namespaceId="ns-1" />);
    expect(container).toBeEmptyDOMElement();
    mockSubType = "RDF_SPARQL";
  });

  it("reads the page's existing all-sources query, not a second DATABASE-only read", () => {
    listSourcesArgs.length = 0;
    mockCatalog = {
      entities: [],
      segments: [],
      metrics: [{ metricId: "m1", name: "score_avg", measure: { agg: "AVG" } }],
    };
    render(<GovernedMetricsSection namespaceId="ns-1" />);
    expect(listSourcesArgs.length).toBeGreaterThan(0);
    expect(
      listSourcesArgs.every((args) => args.length === 1 && args[0] === "ns-1"),
    ).toBe(true);
  });

  it("finds the graph source on a later page of sources", () => {
    mockPages = [
      { items: [{ sourceId: "s1", sourceSubType: "GLUE_DATABASE" }] },
      { items: [{ sourceId: "s2", sourceSubType: "RDF_SPARQL" }] },
    ];
    mockCatalog = {
      entities: [],
      segments: [],
      metrics: [{ metricId: "m1", name: "score_avg", measure: { agg: "AVG" } }],
    };
    render(<GovernedMetricsSection namespaceId="ns-1" />);
    expect(screen.getByText("Aggregate metrics")).toBeInTheDocument();
    mockPages = null;
  });

  it("renders nothing when the catalog has no metrics", () => {
    mockCatalog = { entities: [], segments: [], metrics: [] };
    const { container } = render(<GovernedMetricsSection namespaceId="ns-1" />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("GovernedMetricsSection for a caller who may not author metrics", () => {
  it("offers no delete or selection", () => {
    mockMayAuthor = false;
    mockPages = null;
    mockSubType = "RDF_SPARQL";
    mockCatalog = {
      entities: [],
      segments: [],
      metrics: [
        {
          metricId: "m1",
          name: "score_avg",
          measure: { agg: "AVG", field: "records.score" },
        },
      ],
    };
    render(<GovernedMetricsSection namespaceId="ns-1" />);
    mockMayAuthor = true;
    expect(screen.getByText("score_avg")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Delete metric" })).toBeNull();
    expect(screen.queryByRole("radio")).toBeNull();
  });
});
