// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { evaluatePanelWith } from "../../tests/helpers/evaluate-panel";
import { formatAppMessage } from "../i18n/appMessages";
import type { EvaluateCatalog } from "../api-hooks/use-evaluate-metrics";
import { summarize } from "./EvaluatePanel";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("@components/ApiClientProvider", () => ({ useApiClient: () => api }));
const catalog: EvaluateCatalog = {
  entities: [{ entityId: "household", name: "household", dimensions: [] }],
  segments: [
    {
      segmentId: "appAffinity",
      name: "appAffinity",
      scope: { entityId: "household" },
      parameters: [
        {
          name: "app",
          type: "enum",
          allowedValues: ["streamflix"],
          default: "streamflix",
        },
      ],
    },
  ],
  metrics: [],
};
const summaries: Array<{
  reason: "row_limit" | "out_of_bounds";
  text: string;
}> = [
  { reason: "row_limit", text: "65 members (too many to list)" },
  { reason: "out_of_bounds", text: "65 members (member list unavailable)" },
];

beforeEach(() => {
  api.get.mockReset().mockResolvedValue(catalog);
  api.post.mockReset();
});

const page = () => evaluatePanelWith("appAffinity", "members");

describe("Evaluate members through the real hook", () => {
  it.each([
    { code: "row_limit", initialExecutions: 1 },
    { code: "out_of_bounds", initialExecutions: 0 },
  ])(
    "shows an exact count instead of $code when the members listing cannot fit",
    async ({ code, initialExecutions }) => {
      api.post
        .mockResolvedValueOnce({
          status: "refused",
          code,
          answerExecutions: initialExecutions,
        })
        .mockResolvedValueOnce({
          status: "ok",
          value: "65",
          answerExecutions: 1,
        });
      await page();
      await userEvent.click(screen.getByRole("button", { name: "Run" }));
      expect(
        await screen.findByTestId("evaluate-value-line"),
      ).toHaveTextContent(
        code === "row_limit"
          ? "65 members (too many to list)"
          : "65 members (member list unavailable)",
      );
      expect(screen.queryByTestId("evaluate-members")).not.toBeInTheDocument();
      expect(screen.queryByTestId("evaluate-refusal")).not.toBeInTheDocument();
      expect(
        screen.getByText(
          `${initialExecutions + 1} ${initialExecutions ? "executions" : "execution"}`,
        ),
      ).toBeInTheDocument();
      expect(api.post.mock.calls).toEqual([
        [
          "/namespaces/namespace/evaluate-metrics",
          {
            entity: "household",
            segments: [
              { segment: "appAffinity", params: { app: "streamflix" } },
            ],
            read: "members",
            maxMembers: 40,
          },
        ],
        [
          "/namespaces/namespace/evaluate-metrics",
          {
            entity: "household",
            segments: [
              { segment: "appAffinity", params: { app: "streamflix" } },
            ],
            metrics: ["member_count"],
          },
        ],
      ]);
    },
  );

  it("keeps a parameter bounds refusal when the same count bindings are refused", async () => {
    api.post.mockResolvedValue({
      status: "refused",
      code: "out_of_bounds",
      answerExecutions: 0,
    });
    await page();
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(await screen.findByTestId("evaluate-refusal")).toHaveTextContent(
      "out_of_bounds",
    );
    expect(screen.queryByTestId("evaluate-value")).not.toBeInTheDocument();
    expect(screen.queryByTestId("evaluate-members")).not.toBeInTheDocument();
    expect(api.post).toHaveBeenCalledTimes(2);
  });

  it.each(summaries)(
    "retains the $reason explanation in a previous-answer summary",
    ({ reason, text }) => {
      expect(
        summarize({
          status: "ok",
          value: "65",
          answerExecutions: 2,
          memberListOmission: reason,
        }),
      ).toBe(text);
    },
  );

  it("offers listing with a count fallback in Japanese", () => {
    expect(formatAppMessage("ja", "members (list or count)")).toBe(
      "members（一覧または件数）",
    );
    expect(formatAppMessage("ja", " (too many to list)")).toBe(
      "（一覧に表示するには多すぎます）",
    );
    expect(formatAppMessage("ja", " (member list unavailable)")).toBe(
      "（メンバー一覧は利用できません）",
    );
  });
});
