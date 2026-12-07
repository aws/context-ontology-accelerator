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
import {
  createEvaluateMockClient,
  DEMO_NAMESPACE,
} from "../api-hooks/evaluate-mock";
import { exactJsonStringify } from "../utils/exact-json";
import { EvaluatePanel } from "./EvaluatePanel";

function renderPanel(client: ApiClient = createEvaluateMockClient()) {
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
  return { ...view, wrapper: createWrapper(view.container) };
}

const select = (
  wrapper: ReturnType<typeof createWrapper>,
  testId: string,
  value: string,
) => {
  const field = wrapper.findSelect(`[data-testid="${testId}"]`);
  if (!field) throw new Error(`no select ${testId}`);
  field.openDropdown();
  field.selectOptionByValue(value);
};

const input = (wrapper: ReturnType<typeof createWrapper>, testId: string) => {
  const field = wrapper.findInput(`[data-testid="${testId}"]`);
  if (!field) throw new Error(`no input ${testId}`);
  return field;
};

async function ready() {
  await screen.findByText("Evaluate metrics");
  await waitFor(() =>
    expect(screen.getByTestId("evaluate-segment")).toBeInTheDocument(),
  );
}

async function run() {
  await userEvent.click(screen.getByRole("button", { name: "Run" }));
}

describe("EvaluatePanel", () => {
  it("offers the catalog's segments and metrics, with inputs typed by parameter", async () => {
    const { wrapper } = renderPanel();
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    // ENUM parameters are dropdowns, NUMBER parameters are bounded number inputs.
    expect(wrapper.findSelect('[data-testid="param-topic"]')).not.toBeNull();
    expect(wrapper.findSelect('[data-testid="param-evidence"]')).not.toBeNull();
    expect(
      input(wrapper, "param-threshold").findNativeInput().getElement(),
    ).toHaveAttribute("type", "number");
    expect(screen.getByText("Between 0 and 1")).toBeInTheDocument();
    select(wrapper, "evaluate-segment", "watched_since");
    expect(
      input(wrapper, "param-since").findNativeInput().getElement(),
    ).toHaveAttribute("placeholder", "YYYY-MM-DD");
  });

  it("runs EvaluateMetrics with the typed request and shows the answer and compiled query", async () => {
    const client = createEvaluateMockClient();
    const post = vi.spyOn(client, "post");
    const { wrapper } = renderPanel(client);
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "watch_minutes");
    await run();
    expect(await screen.findByTestId("evaluate-value")).toHaveTextContent(
      /^195\.00$/,
    );
    expect(post.mock.calls[0][0]).toBe(
      `/namespaces/${DEMO_NAMESPACE}/evaluate-metrics`,
    );
    // On the wire a number parameter is a JSON number (the graph API refuses "0.5" as
    // invalid_type), written with the digits typed.
    expect(exactJsonStringify(post.mock.calls[0][1])).toBe(
      '{"entity":"household","segments":[{"segment":"interested_in","params":' +
        '{"topic":"sports","threshold":0.5,"evidence":"observed"}}],"metrics":["watch_minutes"]}',
    );
    expect(screen.getByText("Compiled query")).toBeInTheDocument();
    expect(screen.getByTestId("evaluate-compiled-query")).toHaveTextContent(
      "FILTER(?s >= 0.5)",
    );
    expect(screen.getByText(/1 execution/)).toBeInTheDocument();
  });

  it("gives a different answer after a parameter changes, and a preset fills its values", async () => {
    const { wrapper } = renderPanel();
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "watch_minutes");
    input(wrapper, "param-threshold").setInputValue("0.8");
    await run();
    expect(await screen.findByTestId("evaluate-value")).toHaveTextContent(
      "150.00",
    );
    select(wrapper, "evaluate-preset", "casual");
    expect(
      input(wrapper, "param-threshold").findNativeInput().getElement(),
    ).toHaveValue(0.3);
    await run();
    await waitFor(() =>
      expect(screen.getByTestId("evaluate-value")).toHaveTextContent("345.00"),
    );
  });

  it("shows a typed refusal with its code", async () => {
    const { wrapper } = renderPanel();
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "watch_minutes");
    input(wrapper, "param-threshold").setInputValue("1.5");
    await run();
    const refusal = await screen.findByTestId("evaluate-refusal");
    expect(refusal).toHaveTextContent("out_of_bounds");
    expect(refusal).toHaveTextContent("outside its declared bounds");
    expect(screen.queryByTestId("evaluate-value")).toBeNull();
  });

  it("groups by a dimension and grain, and reports the resolved range", async () => {
    const { wrapper } = renderPanel();
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "watch_minutes");
    select(wrapper, "evaluate-group-by", "viewing.watched_on");
    select(wrapper, "evaluate-grain", "MONTH");
    input(wrapper, "range-start").setInputValue("2026-02-01");
    input(wrapper, "range-end").setInputValue("2026-04-01");
    await run();
    const table = await screen.findByTestId("evaluate-groups");
    // Per row, so a swapped key-to-value mapping fails.
    const rows = Array.from(table.querySelectorAll("tbody tr")).map((r) =>
      Array.from(r.querySelectorAll("td")).map((c) => c.textContent),
    );
    expect(rows).toEqual([
      ["2026-02", "165.00"],
      ["2026-03", "30.00"],
    ]);
    expect(screen.getByTestId("evaluate-resolved-range")).toHaveTextContent(
      "2026-02-01T00:00:00+00:00 to 2026-04-01T00:00:00+00:00",
    );
    expect(screen.getByText(/Grain: MONTH/)).toBeInTheDocument();
  });

  it("shows an average with its sum and count, and a member count without a metric", async () => {
    const { wrapper } = renderPanel();
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "avg_watch_minutes");
    await run();
    expect(await screen.findByTestId("evaluate-value")).toHaveTextContent(
      "65.00000000 (sum 195.00 over 3)",
    );
    select(wrapper, "evaluate-metric", "member_count");
    await run();
    await waitFor(() =>
      expect(screen.getByTestId("evaluate-value")).toHaveTextContent(/^2$/),
    );
  });

  it("says when the API returns no compiled query, and shows a transport error", async () => {
    const answered = createEvaluateMockClient();
    const client: ApiClient = {
      ...answered,
      post: <T,>() =>
        Promise.resolve({
          status: "ok",
          value: "1.00",
          answerExecutions: 1,
        } as T), // no `query`
    };
    const { wrapper } = renderPanel(client);
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "watch_minutes");
    await run();
    expect(
      await screen.findByText("This API did not return the compiled query."),
    ).toBeInTheDocument();

    const failing: ApiClient = {
      ...answered,
      post: () => Promise.reject(new Error("API POST failed (503)")),
    };
    const second = renderPanel(failing);
    await waitFor(() =>
      expect(
        second.container.querySelector('[data-testid="evaluate-segment"]'),
      ).not.toBeNull(),
    );
    const w = second.wrapper;
    const seg = w.findSelect('[data-testid="evaluate-segment"]')!;
    seg.openDropdown();
    seg.selectOptionByValue("interested_in");
    const met = w.findSelect('[data-testid="evaluate-metric"]')!;
    met.openDropdown();
    met.selectOptionByValue("watch_minutes");
    await userEvent.click(
      w.findButton('[data-testid="evaluate-run"]')!.getElement(),
    );
    expect(
      await screen.findByText(/API POST failed \(503\)/),
    ).toBeInTheDocument();
  });
});

// --- Invalid input and repeated evaluation ------------------------------------

describe("EvaluatePanel edge cases", () => {
  it("clears the previous answer as soon as an input changes", async () => {
    const { wrapper } = renderPanel();
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "watch_minutes");
    await run();
    expect(await screen.findByTestId("evaluate-value")).toHaveTextContent(
      /^195\.00$/,
    );
    input(wrapper, "param-threshold").setInputValue("0.8");
    expect(screen.queryByTestId("evaluate-value")).toBeNull();
    await run();
    expect(await screen.findByTestId("evaluate-value")).toHaveTextContent(
      /^150\.00$/,
    );
    select(wrapper, "evaluate-metric", "avg_watch_minutes");
    expect(screen.queryByTestId("evaluate-value")).toBeNull();
  });

  it("sends a number parameter as the exact digits typed", async () => {
    const client = createEvaluateMockClient();
    const post = vi.spyOn(client, "post");
    const { wrapper } = renderPanel(client);
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "watch_minutes");
    input(wrapper, "param-threshold").setInputValue("0.12345678901234567891");
    await run();
    await screen.findByTestId("evaluate-value");
    // Number("0.12345678901234567891") would be 0.12345678901234568.
    const body = post.mock.calls[0][1] as {
      segments: Array<{ params: Record<string, unknown> }>;
    };
    expect(String(body.segments[0].params.threshold)).toBe(
      "0.12345678901234567891",
    );
  });

  it("shows the API's message with the typed code, and notes overlapping groups", async () => {
    const answers = [
      {
        status: "refused",
        code: "undeclared_dimension",
        message: "households.segment is not allowed",
        answerExecutions: 0,
      },
      {
        status: "ok",
        groups: [
          { key: "jazz", value: 2 },
          { key: "rock", value: 2 },
        ],
        overlap: true,
        answerExecutions: 1,
      },
    ];
    const client: ApiClient = {
      ...createEvaluateMockClient(),
      post: <T,>() => Promise.resolve(answers.shift() as T),
    };
    const { wrapper } = renderPanel(client);
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "watch_minutes");
    await run();
    const refusal = await screen.findByTestId("evaluate-refusal");
    expect(refusal).toHaveTextContent("undeclared_dimension");
    expect(refusal).toHaveTextContent("households.segment is not allowed");
    await run();
    expect(await screen.findByTestId("evaluate-overlap")).toHaveTextContent(
      "more than one group",
    );
  });

  it.each(["constructor", "toString"])(
    "shows the generic refusal for a code named like an Object member (%s)",
    async (code) => {
      const client: ApiClient = {
        ...createEvaluateMockClient(),
        post: <T,>() =>
          Promise.resolve({
            status: "refused",
            code,
            answerExecutions: 0,
          } as T),
      };
      const { wrapper } = renderPanel(client);
      await ready();
      select(wrapper, "evaluate-segment", "interested_in");
      select(wrapper, "evaluate-metric", "watch_minutes");
      await run();
      const refusal = await screen.findByTestId("evaluate-refusal");
      expect(refusal).toHaveTextContent(`Refused: ${code}`);
      expect(refusal).toHaveTextContent(
        "The call was refused before it could be answered.",
      );
    },
  );
});
