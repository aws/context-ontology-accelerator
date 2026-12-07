// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { describe, expect, it } from "vitest";
import {
  StaticApiClientProvider,
  type ApiClient,
} from "@components/ApiClientProvider";
import {
  createEvaluateMockClient,
  DEMO_NAMESPACE,
} from "../api-hooks/evaluate-mock";
import { EvaluatePanel } from "./EvaluatePanel";

/** A namespace whose graph source cannot answer says why, in words, not "not served". */
const UNUSABLE = {
  status: "refused",
  code: "graph_source_unusable",
  message:
    "graph source 'affinity-graph' declares no allowed predicates; add them on the source to evaluate its metrics",
  answerExecutions: 0,
};

describe("EvaluatePanel, graph_source_unusable", () => {
  it("names the source's problem and shows the API's reason and fix", async () => {
    const client: ApiClient = {
      ...createEvaluateMockClient(),
      post: <T,>() => Promise.resolve(UNUSABLE as T),
    };
    const view = render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <StaticApiClientProvider client={client}>
          <EvaluatePanel namespaceId={DEMO_NAMESPACE} />
        </StaticApiClientProvider>
      </QueryClientProvider>,
    );
    const wrapper = createWrapper(view.container);
    await screen.findByText("Evaluate metrics");
    await waitFor(() =>
      expect(screen.getByTestId("evaluate-segment")).toBeInTheDocument(),
    );
    const segment = wrapper.findSelect('[data-testid="evaluate-segment"]')!;
    segment.openDropdown();
    segment.selectOptionByValue("interested_in");
    const metric = wrapper.findSelect('[data-testid="evaluate-metric"]')!;
    metric.openDropdown();
    metric.selectOptionByValue("watch_minutes");
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    const refusal = await screen.findByTestId("evaluate-refusal");
    expect(refusal).toHaveTextContent(
      "This entity's graph source cannot answer here yet; the reason and the fix are below.",
    );
    expect(refusal).not.toHaveTextContent(
      "The call was refused before it could be answered.",
    );
    expect(screen.getByTestId("evaluate-refusal-message")).toHaveTextContent(
      UNUSABLE.message,
    );
  });
});
