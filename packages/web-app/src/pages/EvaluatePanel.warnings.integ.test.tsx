// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { evaluatePanelWith } from "../../tests/helpers/evaluate-panel";
import { formatAppMessage } from "../i18n/appMessages";
import type {
  EvaluateCatalog,
  EvaluateWarning,
} from "../api-hooks/use-evaluate-metrics";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("@components/ApiClientProvider", () => ({ useApiClient: () => api }));
const catalog: EvaluateCatalog = {
  entities: [{ entityId: "household", name: "household", dimensions: [] }],
  segments: [
    { segmentId: "fans", name: "fans", scope: { entityId: "household" } },
  ],
  metrics: [],
};
const shadow: EvaluateWarning = {
  code: "shadowed_metric",
  metric: "revenue",
  message: "A diagnostic that the known-code copy should replace.",
};
const unknown: EvaluateWarning = {
  code: "future_warning",
  metric: "revenue",
  message: "<b>Review this definition.</b>",
};
const explanation =
  "More than one definition uses the name “revenue”. This answer uses the definition selected by Evaluate.";

beforeEach(() => {
  api.get.mockReset().mockResolvedValue(catalog);
  api.post
    .mockReset()
    .mockResolvedValue({ status: "ok", value: "65", answerExecutions: 1 });
});

const page = () => evaluatePanelWith("fans", "member_count");

describe("Evaluate definition warnings", () => {
  const known = { warning: shadow, text: explanation };
  const future = {
    warning: unknown,
    text: "Diagnostic for revenue (future_warning): <b>Review this definition.</b>",
  };
  it.each([
    [known, future],
    [future, known],
  ])(
    "displays catalog and answer warnings independently (case %#)",
    async (catalogWarning, answerWarning) => {
      api.get.mockResolvedValue({
        ...catalog,
        warnings: [catalogWarning.warning],
      });
      api.post.mockResolvedValue({
        status: "ok",
        value: "65",
        answerExecutions: 1,
        warnings: [answerWarning.warning],
      });
      await page();
      async function assertWarning(id: string, text: string) {
        const alert = await screen.findByTestId(id);
        expect(
          within(alert).getByText("Metric definition warning"),
        ).toBeInTheDocument();
        expect(alert).toHaveTextContent(text);
        expect(alert.querySelector("b")).toBeNull();
      }
      await assertWarning("evaluate-catalog-warnings", catalogWarning.text);
      expect(screen.queryByTestId("evaluate-value")).not.toBeInTheDocument();
      await userEvent.click(screen.getByRole("button", { name: "Run" }));
      await assertWarning("evaluate-answer-warnings", answerWarning.text);
      expect(screen.getByTestId("evaluate-value")).toHaveTextContent("65");
      expect(api.post).toHaveBeenCalledTimes(1);
    },
  );

  it("keeps warnings visible beside a refused answer", async () => {
    api.post.mockResolvedValue({
      status: "refused",
      code: "guard_denied",
      answerExecutions: 0,
      warnings: [shadow],
    });
    await page();
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(await screen.findByTestId("evaluate-refusal")).toHaveTextContent(
      "guard_denied",
    );
    expect(screen.getByTestId("evaluate-answer-warnings")).toHaveTextContent(
      explanation,
    );
  });

  it("does not show an empty warning for a clean catalog and answer", async () => {
    await page();
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    await screen.findByTestId("evaluate-value");
    expect(
      screen.queryByText("Metric definition warning"),
    ).not.toBeInTheDocument();
  });
  it("shows an identical advisory once in each warning context", async () => {
    api.get.mockResolvedValue({ ...catalog, warnings: [shadow, shadow] });
    api.post.mockResolvedValue({
      status: "ok",
      value: "65",
      answerExecutions: 1,
      warnings: [shadow, shadow],
    });
    await page();
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    for (const id of [
      "evaluate-catalog-warnings",
      "evaluate-answer-warnings",
    ]) {
      const alert = await screen.findByTestId(id);
      expect(within(alert).getAllByText(explanation)).toHaveLength(1);
    }
  });

  it("translates the warning header and both warning forms into Japanese", () => {
    expect(formatAppMessage("ja", "Metric definition warning")).toBe(
      "メトリクス定義の警告",
    );
    expect(
      formatAppMessage(
        "ja",
        "More than one definition uses the name “{name}”. This answer uses the definition selected by Evaluate.",
        { name: "revenue" },
      ),
    ).toBe(
      "「revenue」という名前の定義が複数あります。この回答には評価で選択された定義が使われています。",
    );
    expect(
      formatAppMessage("ja", "Diagnostic for {metric} ({code}): {message}", {
        metric: "revenue",
        code: "future_warning",
        message: "確認",
      }),
    ).toBe("revenue の診断（future_warning）：確認");
  });
});
