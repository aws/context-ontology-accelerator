// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { describe, expect, it, vi } from "vitest";
import { StaticApiClientProvider } from "@components/ApiClientProvider";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import { createEvaluateMockClient } from "../api-hooks/evaluate-mock";
import type {
  EvaluateCatalog,
  EvaluateMetricInfo,
  EvaluateSegmentInfo,
} from "../api-hooks/use-evaluate-metrics";
import { buildRequest, EvaluatePanel } from "./EvaluatePanel";

interface BoundSegment extends EvaluateSegmentInfo {
  entity?: string;
}
interface BoundMetric extends EvaluateMetricInfo {
  entities?: string[];
}
interface BoundCatalog extends EvaluateCatalog {
  segments: BoundSegment[];
  metrics: BoundMetric[];
}

const catalog: BoundCatalog = {
  entities: [
    { entityId: "E_OTHER", name: "unrelated", dimensions: ["other.region"] },
    {
      entityId: "E_HOUSEHOLD",
      name: "household",
      dimensions: ["households.dma"],
    },
  ],
  segments: [
    {
      segmentId: "appAffinity",
      name: "appAffinity",
      scope: { dataset: "app_scores" },
      entity: "household",
    },
  ],
  metrics: [
    {
      metricId: "score",
      name: "score",
      dataset: "app_scores",
      entities: ["household"],
    },
  ],
};

type Choices = Parameters<typeof buildRequest>[1];
const choices: Choices = {
  conditions: [{ preset: "", params: {}, segment: catalog.segments[0] }],
  logic: "AND",
  metric: "member_count",
  groupBy: "",
  grain: "",
  start: "",
  end: "",
};

describe("Evaluate member entity", () => {
  it.each([
    { entities: catalog.entities },
    { entities: [...catalog.entities].reverse() },
  ])(
    "uses the dataset segment's resolved entity regardless of catalog order",
    ({ entities }) => {
      expect(buildRequest({ ...catalog, entities }, choices).entity).toBe(
        "household",
      );
    },
  );

  it("looks up an explicitly scoped entity's canonical name", () => {
    const segment = {
      ...catalog.segments[0],
      entity: undefined,
      scope: { entityId: "E_HOUSEHOLD" },
    };
    expect(
      buildRequest(catalog, {
        ...choices,
        conditions: [{ preset: "", params: {}, segment }],
      }).entity,
    ).toBe("household");
  });

  it("uses the metric's unique member binding for a metric-only read", () => {
    expect(
      buildRequest(catalog, { ...choices, conditions: [], metric: "score" })
        .entity,
    ).toBe("household");
  });

  it("keeps the first selected segment's entity so a cross-member call is refused by the server", () => {
    const other: BoundSegment = {
      segmentId: "other",
      name: "other",
      scope: { entityId: "E_OTHER" },
    };
    expect(
      buildRequest(catalog, {
        ...choices,
        conditions: [
          ...choices.conditions,
          { preset: "", params: {}, segment: other },
        ],
      }).entity,
    ).toBe("household");
  });

  it("uses the sole entity's name for an unscoped built-in read", () => {
    expect(
      buildRequest(
        { ...catalog, entities: [catalog.entities[1]] },
        { ...choices, conditions: [], metric: undefined },
      ).entity,
    ).toBe("household");
  });

  it.each([
    [
      "missing segment binding",
      {
        ...choices,
        conditions: [
          {
            preset: "",
            params: {},
            segment: {
              ...catalog.segments[0],
              entity: undefined,
            },
          },
        ],
      },
      catalog,
    ],
    [
      "missing scoped entity",
      {
        ...choices,
        conditions: [
          {
            preset: "",
            params: {},
            segment: {
              ...catalog.segments[0],
              entity: undefined,
              scope: { entityId: "E_MISSING" },
            },
          },
        ],
      },
      catalog,
    ],
    [
      "hidden bound entity",
      choices,
      { ...catalog, entities: [catalog.entities[0]] },
    ],
    [
      "ambiguous metric binding",
      { ...choices, conditions: [], metric: "score" },
      {
        ...catalog,
        metrics: [
          { ...catalog.metrics[0], entities: ["household", "unrelated"] },
        ],
      },
    ],
    [
      "missing metric binding",
      { ...choices, conditions: [], metric: "score" },
      {
        ...catalog,
        metrics: [{ ...catalog.metrics[0], entities: undefined }],
      },
    ],
    ["unscoped multi-entity count", { ...choices, conditions: [] }, catalog],
    [
      "hidden metric",
      { ...choices, conditions: [], metric: "score" },
      { ...catalog, metrics: [] },
    ],
    [
      "missing selected segment",
      {
        ...choices,
        metric: "score",
        conditions: [{ segmentId: "gone", preset: "", params: {} }],
      },
      catalog,
    ],
  ] satisfies Array<[string, Choices, BoundCatalog]>)(
    "does not guess an entity for %s",
    (_, selected, data) => {
      expect(buildRequest(data, selected).entity).toBe("");
    },
  );
});

function renderCatalog(data: BoundCatalog) {
  const client = createEvaluateMockClient();
  vi.spyOn(client, "get").mockResolvedValue(data);
  const post = vi.spyOn(client, "post").mockResolvedValue({
    status: "ok",
    value: 9,
    answerExecutions: 1,
  });
  const view = render(
    <RuntimeConfigContext.Provider
      value={{
        region: "test-region",
        authority: "https://example.test",
        clientId: "test",
        oidcConfig: { authority: "https://example.test", clientId: "test" },
      }}
    >
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <StaticApiClientProvider client={client}>
          <EvaluatePanel namespaceId="test-namespace" />
        </StaticApiClientProvider>
      </QueryClientProvider>
    </RuntimeConfigContext.Provider>,
  );
  return { wrapper: createWrapper(view.container), post };
}

describe("Evaluate member selection in the page", () => {
  it("sends the resolved SQL entity and groups by that same entity's dimensions", async () => {
    const { wrapper, post } = renderCatalog(catalog);
    await screen.findByText("Evaluate metrics");
    const segments = wrapper.findSelect('[data-testid="evaluate-segment"]');
    if (!segments) throw new Error("no segment selector");
    segments.openDropdown();
    segments.selectOptionByValue("appAffinity");
    const metric = wrapper.findSelect('[data-testid="evaluate-metric"]');
    if (!metric) throw new Error("no metric selector");
    metric.openDropdown();
    metric.selectOptionByValue("member_count");
    const dimensions = wrapper.findSelect('[data-testid="evaluate-group-by"]');
    if (!dimensions) throw new Error("no group selector");
    dimensions.openDropdown();
    await waitFor(() =>
      expect(dimensions.findDropdown().getElement()).toHaveTextContent(
        "households.dma",
      ),
    );
    expect(dimensions.findDropdown().getElement()).not.toHaveTextContent(
      "other.region",
    );
    dimensions.selectOptionByValue("households.dma");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() => expect(post).toHaveBeenCalledOnce());
    expect(post.mock.calls[0][1]).toEqual({
      entity: "household",
      segments: [{ segment: "appAffinity", params: {} }],
      metrics: ["member_count"],
      groupBy: [{ field: "households.dma" }],
    });
  });

  it("explains an unresolved entity and does not submit an arbitrary entity", async () => {
    const { wrapper, post } = renderCatalog({
      ...catalog,
      metrics: [
        { ...catalog.metrics[0], entities: ["household", "unrelated"] },
      ],
    });
    await screen.findByText("Evaluate metrics");
    const metric = wrapper.findSelect('[data-testid="evaluate-metric"]');
    if (!metric) throw new Error("no metric selector");
    metric.openDropdown();
    metric.selectOptionByValue("score");
    expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
    expect(
      screen.getByText(
        "Choose a segment or metric that identifies one member entity.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(post).not.toHaveBeenCalled();
  });
});
