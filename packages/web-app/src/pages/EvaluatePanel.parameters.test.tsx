// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { describe, expect, it, vi } from "vitest";
import {
  StaticApiClientProvider,
  type ApiClient,
} from "@components/ApiClientProvider";
import type { EvaluateCatalog } from "../api-hooks/use-evaluate-metrics";
import { EvaluatePanel } from "./EvaluatePanel";

/**
 * A graph catalog with a segment whose
 * entity parameter has no default. The panel let Run fire with it empty (the user got the engine's
 * "Refused: unbound_parameter") and labelled the field with the raw class IRI.
 */
const APP_CLASS = "https://example.test/affinity/schema/App";
const CATALOG: EvaluateCatalog = {
  entities: [{ entityId: "household", name: "household", dimensions: [] }],
  segments: [
    {
      segmentId: "appAffinity",
      name: "appAffinity",
      scope: { entityId: "household" },
      parameters: [
        { name: "app", type: "entity", entityClass: APP_CLASS },
        {
          name: "minScore",
          type: "number",
          minimum: "0",
          maximum: "1",
          default: "0.5",
        },
      ],
    },
  ],
  metrics: [
    { metricId: "member_count", name: "member_count", allowedDimensions: [] },
  ],
} as unknown as EvaluateCatalog;

function client(): ApiClient {
  return {
    get: <T,>() => Promise.resolve(CATALOG as T),
    post: vi.fn(<T,>() =>
      Promise.resolve({ status: "ok", value: "3", answerExecutions: 1 } as T),
    ) as ApiClient["post"],
    put: <T,>() => Promise.reject(new Error("unused")) as Promise<T>,
    del: <T,>() => Promise.reject(new Error("unused")) as Promise<T>,
  };
}

async function renderPanel(api: ApiClient) {
  const view = render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <StaticApiClientProvider client={api}>
        <EvaluatePanel namespaceId="ns" />
      </StaticApiClientProvider>
    </QueryClientProvider>,
  );
  await waitFor(() =>
    expect(screen.getByTestId("evaluate-segment")).toBeInTheDocument(),
  );
  const wrapper = createWrapper(view.container);
  for (const [id, value] of [
    ["evaluate-segment", "appAffinity"],
    ["evaluate-metric", "member_count"],
  ]) {
    const field = wrapper.findSelect(`[data-testid="${id}"]`)!;
    field.openDropdown();
    field.selectOptionByValue(value);
  }
  return wrapper;
}

describe("EvaluatePanel, a parameter without a default", () => {
  it("keeps Run disabled and says the field is required until it has a value", async () => {
    const wrapper = await renderPanel(client());
    const run = wrapper.findButton('[data-testid="evaluate-run"]')!;
    expect(run.isDisabled()).toBe(true);
    expect(screen.getByText(/required/i)).toBeInTheDocument();
    wrapper
      .findInput('[data-testid="param-app"]')!
      .setInputValue(`${APP_CLASS.replace("schema/App", "app")}/youtube`);
    await waitFor(() => expect(run.isDisabled()).toBe(false));
  });
});

describe("EvaluatePanel, an entity parameter", () => {
  it("names the entity class by its short name, not the raw IRI", async () => {
    const wrapper = await renderPanel(client());
    const field = wrapper
      .findInput('[data-testid="param-app"]')!
      .findNativeInput()
      .getElement();
    expect(field.getAttribute("placeholder") ?? "").not.toBe(APP_CLASS);
    expect(field.getAttribute("placeholder") ?? "").toMatch(/\bApp\b/);
  });
});
