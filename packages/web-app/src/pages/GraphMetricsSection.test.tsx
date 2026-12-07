// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import { describe, it, expect, vi } from "vitest";
import { GraphMetricsSection } from "./GraphMetricsSection";
let mockCatalog: unknown = undefined;

vi.mock("../api-hooks/use-evaluate-metrics", () => ({
  useEvaluateCatalog: () => ({ data: mockCatalog, isLoading: false }),
}));

let mockMayAuthor = true;
vi.mock("@api-hooks/use-authoring-access", () => ({
  useMayAuthor: () => mockMayAuthor,
}));

function Location() {
  return <div data-testid="location">{useLocation().pathname}</div>;
}

const renderSection = () =>
  render(
    <MemoryRouter>
      <GraphMetricsSection namespaceId="ns-1" />
      <Location />
    </MemoryRouter>,
  );

describe("GraphMetricsSection", () => {
  it("lists the namespace's graph (SPARQL) segments with their entity and parameters", () => {
    mockCatalog = {
      entities: [{ entityId: "household", name: "household" }],
      segments: [
        {
          segmentId: "s1",
          name: "streamflixFan",
          scope: { entityId: "household" },
          parameters: [{ name: "minScore", type: "number" }],
          body: { sparql: { text: "?member ?p ?o ." } },
        },
        {
          segmentId: "s2",
          name: "bigSpenders",
          scope: { entityId: "household" },
          body: { sql: { predicate: "amount > 10" } },
        },
      ],
      metrics: [],
    };
    renderSection();
    expect(screen.getByText("Graph metrics")).toBeInTheDocument();
    expect(screen.getByText("(1)")).toBeInTheDocument();
    expect(screen.getByText("streamflixFan")).toBeInTheDocument();
    expect(screen.getByText("household")).toBeInTheDocument();
    expect(screen.getByText("minScore")).toBeInTheDocument();
    expect(screen.queryByText("bigSpenders")).not.toBeInTheDocument();
  });

  it("opens a graph metric's own page from its name", async () => {
    mockCatalog = {
      entities: [],
      segments: [
        {
          segmentId: "app Affinity",
          name: "appAffinity",
          scope: { entityId: "household" },
          body: { sparql: { text: "?member ?p ?o ." } },
        },
      ],
      metrics: [],
    };
    renderSection();
    const link = screen.getByRole("link", { name: "appAffinity" });
    expect(link).toHaveAttribute(
      "href",
      "/namespaces/ns-1/graph-metrics/app%20Affinity",
    );
    expect(
      screen.getByRole("rowheader", { name: "appAffinity" }),
    ).toBeInTheDocument();
    await userEvent.click(link);
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/namespaces/ns-1/graph-metrics/app%20Affinity",
    );
  });

  it("shows nothing when the namespace has no graph segments", () => {
    mockCatalog = { entities: [], segments: [], metrics: [] };
    render(
      <MemoryRouter>
        <GraphMetricsSection namespaceId="ns-1" />
      </MemoryRouter>,
    );
    expect(screen.queryByText("Graph metrics")).toBeNull();
  });
});

describe("GraphMetricsSection, withheld bodies and authoring", () => {
  it("lists a graph segment whose body was withheld for the role, and says its definition is hidden", () => {
    mockCatalog = {
      entities: [{ entityId: "household", name: "household" }],
      segments: [
        {
          segmentId: "s1",
          name: "streamflixFan",
          scope: { entityId: "household" },
          parameters: [{ name: "minScore", type: "number" }],
          bodyKind: "sparql",
        },
      ],
      metrics: [],
    };
    renderSection();
    expect(screen.getByText("streamflixFan")).toBeTruthy();
    expect(
      screen.getByTestId("graph-metric-definitions-withheld"),
    ).toBeTruthy();
  });

  it("offers no delete or selection to a caller who may not author metrics", () => {
    mockMayAuthor = false;
    mockCatalog = {
      entities: [{ entityId: "household", name: "household" }],
      segments: [
        {
          segmentId: "s1",
          name: "streamflixFan",
          scope: { entityId: "household" },
          bodyKind: "sparql",
        },
      ],
      metrics: [],
    };
    renderSection();
    mockMayAuthor = true;
    expect(screen.getByText("streamflixFan")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Delete graph metric" }),
    ).toBeNull();
    expect(screen.queryByRole("radio")).toBeNull();
  });
});
