// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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
 * "Before this change" compares the answer with the previous one. After the metric
 * itself changed (SUM -> AVG), the previous answer is another metric's and must not be shown beside the new one;
 * after a parameter change with the same metric, it still is.
 */
const CATALOG = {
  entities: [{ entityId: "household", name: "household", dimensions: [] }],
  segments: [
    {
      segmentId: "appAffinity",
      name: "appAffinity",
      scope: { entityId: "household" },
      parameters: [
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
    { metricId: "m-total", name: "app_affinity_total", allowedDimensions: [] },
    { metricId: "m-mean", name: "app_affinity_mean", allowedDimensions: [] },
  ],
} as unknown as EvaluateCatalog;

const ANSWERS: Record<string, unknown> = {
  "m-total": { status: "ok", value: "20.85", answerExecutions: 1 },
  "m-mean": {
    status: "ok",
    value: { avg: "0.7722", sum: "20.85", count: 27 },
    answerExecutions: 1,
  },
};

/** Answers by the call's metric, or, when ``sequence`` is given, call by call. */
function client(sequence?: unknown[]): ApiClient {
  let calls = 0;
  return {
    get: <T,>() => Promise.resolve(CATALOG as T),
    post: vi.fn(<T,>(_path: string, body: unknown) => {
      const metric = (body as { metrics: string[] }).metrics[0];
      return Promise.resolve(
        (sequence ? sequence[calls++] : ANSWERS[metric]) as T,
      );
    }) as ApiClient["post"],
    put: <T,>() => Promise.reject(new Error("unused")) as Promise<T>,
    del: <T,>() => Promise.reject(new Error("unused")) as Promise<T>,
  };
}

async function renderPanel(api: ApiClient = client()) {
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
  return createWrapper(view.container);
}

function choose(
  wrapper: ReturnType<typeof createWrapper>,
  testId: string,
  value: string,
) {
  const field = wrapper.findSelect(`[data-testid="${testId}"]`)!;
  field.openDropdown();
  field.selectOptionByValue(value);
}

const run = () => userEvent.click(screen.getByRole("button", { name: "Run" }));

describe("EvaluatePanel, the previous answer", () => {
  it("is not shown beside an answer for another metric", async () => {
    const wrapper = await renderPanel();
    choose(wrapper, "evaluate-segment", "appAffinity");
    choose(wrapper, "evaluate-metric", "m-total");
    await run();
    expect(await screen.findByTestId("evaluate-value")).toHaveTextContent(
      "20.85",
    );
    choose(wrapper, "evaluate-metric", "m-mean");
    await run();
    await waitFor(() =>
      expect(screen.getByTestId("evaluate-value")).toHaveTextContent(
        "0.7722 (sum 20.85 over 27)",
      ),
    );
    expect(screen.queryByTestId("evaluate-previous")).toBeNull();
  });

  it("is still shown after a parameter change with the same metric", async () => {
    const wrapper = await renderPanel(
      client([
        ANSWERS["m-total"],
        { status: "ok", value: "7.10", answerExecutions: 1 },
      ]),
    );
    choose(wrapper, "evaluate-segment", "appAffinity");
    choose(wrapper, "evaluate-metric", "m-total");
    await run();
    expect(await screen.findByTestId("evaluate-value")).toHaveTextContent(
      "20.85",
    );
    wrapper.findInput('[data-testid="param-minScore"]')!.setInputValue("0.9");
    await run();
    await waitFor(() =>
      expect(screen.getByTestId("evaluate-value")).toHaveTextContent("7.10"),
    );
    expect(screen.getByTestId("evaluate-previous")).toHaveTextContent(
      "Before this change: 20.85",
    );
  });
});
