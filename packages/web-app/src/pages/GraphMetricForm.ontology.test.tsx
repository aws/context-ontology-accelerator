// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { GraphMetricForm } from "./GraphMetricForm";
import type { Vocabulary } from "../api-hooks/use-graph-definitions";

let readError: Error | null = null;
let classes: Vocabulary["classes"] = [];
let properties: Vocabulary["properties"] = [];
const retry = vi.fn();
vi.mock("../api-hooks/use-graph-definitions", () => ({
  useCoaNativeExport: () => ({ data: { documents: [] } }),
  useReadCoaNativeExport: () => vi.fn(),
  useOntologyVocabulary: () => ({
    classes,
    properties,
    isLoading: false,
    error: readError,
    retry,
  }),
}));
vi.mock("../api-hooks/use-graph-metric", () => ({
  useCreateGraphMetric: () => ({ mutate: vi.fn(), isPending: false }),
  useSaveMeasuredMetric: () => ({ mutate: vi.fn(), isPending: false }),
}));
const form = () => (
  <LocaleProvider>
    <GraphMetricForm
      namespaceId="ns"
      dataSourceId="source"
      name="metric"
      description=""
      onCreated={vi.fn()}
    />
  </LocaleProvider>
);
beforeEach(() => {
  readError = null;
  classes = [];
  properties = [];
  retry.mockReset();
  window.localStorage.removeItem("scl.locale");
});
afterEach(() => window.localStorage.removeItem("scl.locale"));

function select(container: HTMLElement, testId: string) {
  const found = createWrapper(container).findSelect(
    `[data-testid="${testId}"]`,
  );
  if (!found) throw new Error(`missing ${testId} control`);
  return found;
}

async function manualClass(container: HTMLElement) {
  const classes = select(container, "graph-member-class");
  classes.openDropdown();
  classes.selectOptionByValue("__other__");
  await userEvent.type(
    screen.getByRole("textbox", { name: "Member class IRI" }),
    "https://example.test/Household",
  );
}

describe("graph builder vocabulary failures", () => {
  it("shows a failed read, permits a manual class IRI and avoids false empty-property advice", async () => {
    readError = new Error("overview unavailable");
    const view = render(form());
    expect(
      screen.getByText(
        "The ontology could not be loaded: overview unavailable. Retry to load the class and property choices.",
      ),
    ).toBeInTheDocument();
    await manualClass(view.container);
    const condition = select(view.container, "graph-add-condition");
    expect(condition.isDisabled()).toBe(true);
    expect(
      screen.queryByText("The ontology gives this class no properties"),
    ).not.toBeInTheDocument();
    const agg = select(view.container, "graph-measure");
    agg.openDropdown();
    agg.selectOptionByValue("SUM");
    const measured = select(view.container, "graph-measure-property");
    expect(measured.isDisabled()).toBe(true);
    expect(
      screen.queryByText("The ontology gives this class no numeric property"),
    ).not.toBeInTheDocument();
  });

  it("retries and restores the recovered class choices", async () => {
    readError = new Error("overview unavailable");
    const view = render(form());
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalledTimes(1);
    readError = null;
    classes = [{ uri: "https://example.test/Household", label: "Household" }];
    view.rerender(form());
    select(view.container, "graph-member-class").openDropdown();
    await waitFor(() =>
      expect(screen.getByText("Household")).toBeInTheDocument(),
    );
    expect(
      screen.queryByText(/The ontology could not be loaded/),
    ).not.toBeInTheDocument();
  });

  it("retains the empty-property advice after a successful read with no properties", async () => {
    const view = render(form());
    await manualClass(view.container);
    const condition = select(view.container, "graph-add-condition");
    expect(condition.isDisabled()).toBe(false);
    condition.openDropdown();
    expect(
      screen.getByText("The ontology gives this class no properties"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();
  });

  it("translates the read error and retry action into Japanese", async () => {
    window.localStorage.setItem("scl.locale", "ja");
    readError = new Error("overview unavailable");
    render(form());
    expect(
      await screen.findByText(
        "オントロジーを読み込めませんでした: overview unavailable。クラスとプロパティの候補を読み込むには再試行してください。",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "再試行" })).toBeInTheDocument();
  });
});
