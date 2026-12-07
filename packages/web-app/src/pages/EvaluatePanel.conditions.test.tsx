// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// up to 8 segment conditions in one AND/OR group, each with its own typed
// parameters or preset, and a members read. The single-segment flow keeps its request.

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
  evaluateMock,
} from "../api-hooks/evaluate-mock";
import type { EvaluateMetricsInput } from "../api-hooks/use-evaluate-metrics";

/** A request as sent, with the fields the conditions add (segmentLogic, read: members, maxMembers). */
type Sent = EvaluateMetricsInput & Record<string, unknown>;
const answer = (body: Sent) =>
  evaluateMock(body as EvaluateMetricsInput) as ReturnType<
    typeof evaluateMock
  > & {
    members?: string[];
  };
import { exactJsonStringify } from "../utils/exact-json";
import { EvaluatePanel } from "./EvaluatePanel";

// Building nine conditions through Cloudscape selects runs near vitest's 5 s default under CI load.
vi.setConfig({ testTimeout: 15000 });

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

async function ready() {
  await screen.findByText("Evaluate metrics");
  await waitFor(() =>
    expect(screen.getByTestId("evaluate-segment")).toBeInTheDocument(),
  );
}

const addCondition = () =>
  userEvent.click(screen.getByRole("button", { name: "Add condition" }));
const run = () => userEvent.click(screen.getByRole("button", { name: "Run" }));
const sent = (post: ReturnType<typeof vi.spyOn>, call = 0) =>
  JSON.parse(exactJsonStringify(post.mock.calls[call][1]) ?? "{}");

/** Two conditions: sports fans (preset fans) and households watching since 2026-03-01. */
async function twoConditions(wrapper: ReturnType<typeof createWrapper>) {
  select(wrapper, "evaluate-segment", "interested_in");
  select(wrapper, "evaluate-preset", "fans");
  await addCondition();
  select(wrapper, "evaluate-segment-2", "watched_since");
  const since = wrapper.findInput('[data-testid="param-since-2"]');
  if (!since) throw new Error("no param-since-2");
  since.setInputValue("2026-03-01");
  select(wrapper, "evaluate-metric", "member_count");
}

describe("EvaluatePanel conditions", () => {
  it("adds and removes conditions, each with its own typed parameters", async () => {
    const { wrapper } = renderPanel();
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    await addCondition();
    select(wrapper, "evaluate-segment-2", "watched_since");
    expect(
      wrapper
        .findInput('[data-testid="param-since-2"]')
        ?.findNativeInput()
        .getElement(),
    ).toHaveAttribute("placeholder", "YYYY-MM-DD");
    expect(wrapper.findSelect('[data-testid="param-topic"]')).not.toBeNull();
    await userEvent.click(screen.getByTestId("evaluate-remove-condition-2"));
    expect(screen.queryByTestId("evaluate-segment-2")).toBeNull();
    expect(wrapper.findSelect('[data-testid="param-topic"]')).not.toBeNull();
  });

  it("sends the conditions in order, with the AND/OR selector as Smithy's segmentLogic", async () => {
    const client = createEvaluateMockClient();
    const post = vi.spyOn(client, "post");
    const { wrapper } = renderPanel(client);
    await ready();
    await twoConditions(wrapper);
    expect(screen.getByTestId("evaluate-segment-logic")).toBeInTheDocument();
    select(wrapper, "evaluate-segment-logic", "OR");
    await run();
    await screen.findByTestId("evaluate-value");
    expect(sent(post)).toEqual({
      entity: "household",
      segments: [
        {
          segment: "interested_in",
          preset: "fans",
          params: { topic: "sports", threshold: 0.8, evidence: "observed" },
        },
        { segment: "watched_since", params: { since: "2026-03-01" } },
      ],
      segmentLogic: "OR",
      metrics: ["member_count"],
    });
  });

  it("keeps the single-segment request unchanged, with no segmentLogic", async () => {
    const client = createEvaluateMockClient();
    const post = vi.spyOn(client, "post");
    const { wrapper } = renderPanel(client);
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "watch_minutes");
    expect(screen.queryByTestId("evaluate-segment-logic")).toBeNull();
    await run();
    await screen.findByTestId("evaluate-value");
    expect(exactJsonStringify(post.mock.calls[0][1])).toBe(
      '{"entity":"household","segments":[{"segment":"interested_in","params":' +
        '{"topic":"sports","threshold":0.5,"evidence":"observed"}}],"metrics":["watch_minutes"]}',
    );
  });

  it("warns past 8 conditions and shows the API's typed refusal for the ninth", async () => {
    const client = createEvaluateMockClient();
    const post = vi.spyOn(client, "post");
    const { wrapper } = renderPanel(client);
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    for (let n = 2; n <= 9; n += 1) {
      await addCondition();
      select(wrapper, `evaluate-segment-${n}`, "interested_in");
    }
    expect(screen.getByTestId("evaluate-condition-limit")).toHaveTextContent(
      "9 conditions; the API takes at most 8",
    );
    select(wrapper, "evaluate-metric", "member_count");
    await run();
    const refusal = await screen.findByTestId("evaluate-refusal");
    expect(refusal).toHaveTextContent("unsupported_composition");
    expect(refusal).toHaveTextContent(/0 executions\./);
    expect(sent(post).segments).toHaveLength(9);
  });

  it("groups a member count by the entity's declared dimensions", async () => {
    const client = createEvaluateMockClient();
    const post = vi.spyOn(client, "post");
    const { wrapper } = renderPanel(client);
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "member_count");
    select(wrapper, "evaluate-group-by", "households.region");
    await run();
    const table = await screen.findByTestId("evaluate-groups");
    const body = sent(post) as Sent;
    expect(body.groupBy).toEqual([{ field: "households.region" }]);
    for (const g of answer(body).groups ?? [])
      expect(table).toHaveTextContent(String(g.key));
  });

  it("lists the members for a members read", async () => {
    const client = createEvaluateMockClient();
    const post = vi.spyOn(client, "post");
    const { wrapper } = renderPanel(client);
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "members");
    await run();
    const list = await screen.findByTestId("evaluate-members");
    const body = sent(post) as Sent;
    expect(body.read).toBe("members");
    expect(body.metrics).toBeUndefined();
    expect(body.maxMembers).toBe(40);
    const expected = answer(body).members ?? [];
    expect(expected.length).toBeGreaterThan(0);
    expect(list.querySelectorAll("li")).toHaveLength(expected.length);
    expect(list).toHaveTextContent(String(expected[0]));
  });
});
