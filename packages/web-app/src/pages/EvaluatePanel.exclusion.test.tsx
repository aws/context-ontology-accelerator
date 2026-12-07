// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// per-condition exclusion (NOT: only in an AND group with an included
// condition), typed refusals as the API words them, members as
// the API sends them, a copy of the last condition, the previous answer beside the new one, and
// the compiled query labelled with its language.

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
  DEMO_CATALOG,
  DEMO_NAMESPACE,
} from "../api-hooks/evaluate-mock";
import type {
  EvaluateCatalog,
  EvaluateMetricsInput,
} from "../api-hooks/use-evaluate-metrics";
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

async function ready() {
  await screen.findByText("Evaluate metrics");
  await waitFor(() =>
    expect(screen.getByTestId("evaluate-segment")).toBeInTheDocument(),
  );
}

const run = () => userEvent.click(screen.getByRole("button", { name: "Run" }));
const sent = (post: ReturnType<typeof vi.spyOn>, call = 0) =>
  JSON.parse(
    exactJsonStringify(post.mock.calls[call][1]) ?? "{}",
  ) as EvaluateMetricsInput & {
    segments: Array<Record<string, unknown>>;
  };
const exclude = (wrapper: ReturnType<typeof createWrapper>, testId: string) => {
  const box = wrapper.findCheckbox(`[data-testid="${testId}"]`);
  if (!box) throw new Error(`no checkbox ${testId}`);
  box.findNativeInput().click();
};

/** Sports interest (H1, H2), then households watching since 2026-03-01 (H1, H3, H4). */
async function interestAndSince(wrapper: ReturnType<typeof createWrapper>) {
  select(wrapper, "evaluate-segment", "interested_in");
  await userEvent.click(screen.getByRole("button", { name: "Add condition" }));
  select(wrapper, "evaluate-segment-2", "watched_since");
  const since = wrapper.findInput('[data-testid="param-since-2"]');
  if (!since) throw new Error("no param-since-2");
  since.setInputValue("2026-03-01");
  select(wrapper, "evaluate-metric", "member_count");
}

/** A mock client whose catalog or answers are replaced. */
function clientWith(over: {
  catalog?: EvaluateCatalog;
  answer?: unknown;
}): ApiClient {
  const base = createEvaluateMockClient();
  return {
    ...base,
    get: <T,>(path: string) =>
      over.catalog ? Promise.resolve(over.catalog as T) : base.get<T>(path),
    post: <T,>(path: string, body: unknown) =>
      over.answer
        ? Promise.resolve(over.answer as T)
        : base.post<T>(path, body),
  };
}

const withBody = (body: Record<string, unknown>): EvaluateCatalog => ({
  ...DEMO_CATALOG,
  segments: DEMO_CATALOG.segments.map((s) => ({ ...s, body })),
});

describe("EvaluatePanel exclusion and the affinity demo's needs", () => {
  it("sends polarity exclude on the excluded condition only", async () => {
    const client = createEvaluateMockClient();
    const post = vi.spyOn(client, "post");
    const { wrapper } = renderPanel(client);
    await ready();
    await interestAndSince(wrapper);
    exclude(wrapper, "evaluate-exclude-2");
    await run();
    await screen.findByTestId("evaluate-value");
    const body = sent(post);
    expect(body.segments[0]).not.toHaveProperty("polarity");
    expect(body.segments[1].polarity).toBe("exclude");
    expect(body.segmentLogic).toBe("AND");
  });

  it("warns, then shows unsupported_feature, for an exclusion inside OR", async () => {
    const { wrapper } = renderPanel();
    await ready();
    await interestAndSince(wrapper);
    exclude(wrapper, "evaluate-exclude-2");
    select(wrapper, "evaluate-segment-logic", "OR");
    expect(screen.getByTestId("evaluate-exclusion-rule")).toHaveTextContent(
      "Exclusion (NOT) needs All conditions (AND)",
    );
    await run();
    const refusal = await screen.findByTestId("evaluate-refusal");
    expect(refusal).toHaveTextContent("unsupported_feature");
    expect(refusal).toHaveTextContent(
      "The API does not serve a feature this call uses.",
    );
    expect(refusal).toHaveTextContent(/(?<!\d)0 executions\./);
  });

  it("warns, then shows unsupported_feature, when no condition is included", async () => {
    const { wrapper } = renderPanel();
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    exclude(wrapper, "evaluate-exclude");
    select(wrapper, "evaluate-metric", "member_count");
    expect(screen.getByTestId("evaluate-exclusion-rule")).toHaveTextContent(
      "at least one included condition",
    );
    await run();
    expect(await screen.findByTestId("evaluate-refusal")).toHaveTextContent(
      "unsupported_feature",
    );
  });

  it("copies the last condition with its segment, preset and values", async () => {
    const client = createEvaluateMockClient();
    const post = vi.spyOn(client, "post");
    const { wrapper } = renderPanel(client);
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-preset", "fans");
    await userEvent.click(
      screen.getByRole("button", { name: "Copy last condition" }),
    );
    select(wrapper, "evaluate-metric", "member_count");
    await run();
    await screen.findByTestId("evaluate-value");
    const body = sent(post);
    expect(body.segments).toHaveLength(2);
    expect(body.segments[1]).toEqual(body.segments[0]);
    expect(body.segments[1].preset).toBe("fans");
  });

  it("shows the previous answer beside the new one after a change", async () => {
    const { wrapper } = renderPanel();
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "member_count");
    await run();
    expect(await screen.findByTestId("evaluate-value")).toHaveTextContent("2");
    expect(screen.queryByTestId("evaluate-previous")).toBeNull();
    select(wrapper, "evaluate-preset", "fans");
    await run();
    await waitFor(() =>
      expect(screen.getByTestId("evaluate-value")).toHaveTextContent("1"),
    );
    expect(screen.getByTestId("evaluate-previous")).toHaveTextContent(
      "Before this change: 2",
    );
  });

  it("labels the compiled query with the segment's query language", async () => {
    const sparql = renderPanel(
      clientWith({ catalog: withBody({ sparql: {} }) }),
    );
    await ready();
    select(sparql.wrapper, "evaluate-segment", "interested_in");
    select(sparql.wrapper, "evaluate-metric", "member_count");
    await run();
    expect(await screen.findByText("Compiled query (SPARQL)")).toBeVisible();
    sparql.unmount();

    const sql = renderPanel(clientWith({ catalog: withBody({ sql: {} }) }));
    await ready();
    select(sql.wrapper, "evaluate-segment", "interested_in");
    select(sql.wrapper, "evaluate-metric", "member_count");
    await run();
    expect(await screen.findByText("Compiled query (SQL)")).toBeVisible();
  });

  it("lists members that arrive as typed identities", async () => {
    const answer = {
      status: "ok",
      answerExecutions: 1,
      members: [
        { kind: "RDF_IRI", value: "https://example.test/id/hh/H01" },
        { kind: "RDF_IRI", value: "https://example.test/id/hh/H02" },
      ],
    };
    const { wrapper } = renderPanel(clientWith({ answer }));
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "members");
    await run();
    const list = await screen.findByTestId("evaluate-members");
    expect(list.querySelectorAll("li")).toHaveLength(2);
    expect(list).toHaveTextContent("https://example.test/id/hh/H01");
    expect(screen.getByText("2 members")).toBeVisible();
  });

  it("words unsupported_feature neutrally, without guessing that the exclusion rule was broken", async () => {
    // A valid AND exclusion can still be refused by a route that does not serve exclusion at all.
    const answer = {
      status: "refused",
      code: "unsupported_feature",
      answerExecutions: 0,
    };
    const { wrapper } = renderPanel(clientWith({ answer }));
    await ready();
    await interestAndSince(wrapper);
    exclude(wrapper, "evaluate-exclude-2");
    expect(screen.queryByTestId("evaluate-exclusion-rule")).toBeNull();
    await run();
    const refusal = await screen.findByTestId("evaluate-refusal");
    expect(refusal).toHaveTextContent(
      "The API does not serve a feature this call uses.",
    );
    expect(refusal).not.toHaveTextContent("outside an AND group");
  });

  it("shows the earlier answer below a refusal, not inside it", async () => {
    const { wrapper } = renderPanel();
    await ready();
    await interestAndSince(wrapper);
    await run();
    expect(await screen.findByTestId("evaluate-value")).toHaveTextContent("1");
    exclude(wrapper, "evaluate-exclude-2");
    select(wrapper, "evaluate-segment-logic", "OR");
    await run();
    const refusal = await screen.findByTestId("evaluate-refusal");
    expect(refusal).not.toHaveTextContent("Before this change");
    const previous = screen.getByTestId("evaluate-previous");
    expect(previous).toHaveTextContent("Before this change: 1");
    expect(refusal.contains(previous)).toBe(false);
  });

  it("keeps a condition's Exclude box when its segment changes", async () => {
    const client = createEvaluateMockClient();
    const post = vi.spyOn(client, "post");
    const { wrapper } = renderPanel(client);
    await ready();
    await interestAndSince(wrapper);
    exclude(wrapper, "evaluate-exclude-2");
    select(wrapper, "evaluate-segment-2", "interested_in");
    const box = wrapper.findCheckbox('[data-testid="evaluate-exclude-2"]');
    expect(box?.findNativeInput().getElement()).toBeChecked();
    await run();
    await screen.findByTestId("evaluate-value");
    expect(sent(post).segments[1].polarity).toBe("exclude");
  });

  it("labels a member count with its unit, beside the bare number", async () => {
    const { wrapper } = renderPanel();
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "member_count");
    await run();
    expect(await screen.findByTestId("evaluate-value")).toHaveTextContent(
      /^2$/,
    );
    expect(screen.getByTestId("evaluate-value-line")).toHaveTextContent(
      "2 members",
    );
    select(wrapper, "evaluate-metric", "watch_minutes");
    await run();
    await waitFor(() =>
      expect(screen.getByTestId("evaluate-value-line")).not.toHaveTextContent(
        "members",
      ),
    );
  });

  it("gives the earlier count its unit too, and says 1 member and 0 members", async () => {
    const { wrapper } = renderPanel();
    await ready();
    select(wrapper, "evaluate-segment", "interested_in");
    select(wrapper, "evaluate-metric", "member_count");
    await run();
    expect(await screen.findByTestId("evaluate-value-line")).toHaveTextContent(
      "2 members",
    );
    select(wrapper, "evaluate-preset", "fans");
    await run();
    await waitFor(() =>
      expect(screen.getByTestId("evaluate-value-line")).toHaveTextContent(
        /^1 member$/,
      ),
    );
    expect(screen.getByTestId("evaluate-previous")).toHaveTextContent(
      "Before this change: 2 members",
    );
    select(wrapper, "evaluate-segment", "watched_since");
    const since = wrapper.findInput('[data-testid="param-since"]')!;
    since.setInputValue("2027-01-01");
    await run();
    await waitFor(() =>
      expect(screen.getByTestId("evaluate-value-line")).toHaveTextContent(
        "0 members",
      ),
    );
    expect(screen.getByTestId("evaluate-previous")).toHaveTextContent(
      "Before this change: 1 member",
    );
  });

  it("shows no panel when the API serves no catalog route", async () => {
    const base = createEvaluateMockClient();
    const client: ApiClient = {
      ...base,
      get: () =>
        Promise.reject(
          new Error(
            "no local route for GET /namespaces/x/evaluate-metrics/catalog (404)",
          ),
        ),
    };
    renderPanel(client);
    expect(
      await screen.findByText(/Failed to load the namespace catalog/),
    ).toBeVisible();
    for (const control of [
      "evaluate-segment",
      "evaluate-metric",
      "evaluate-run",
      "evaluate-add-condition",
    ])
      expect(screen.queryByTestId(control)).toBeNull();
    expect(screen.queryByText("Evaluate metrics")).toBeNull();
  });
});
