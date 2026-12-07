// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, within } from "@testing-library/react";
import { beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { SqlDefinition, EMPTY_AGGREGATION } from "./SqlDefinition";
import { GraphMetricForm } from "./GraphMetricForm";
import { DefinitionDocument } from "./DefinitionDocument";

vi.mock("../api-hooks/use-graph-definitions", () => ({
  useDefinitionText: () => ({
    data: '{"name":"metric"}',
    isLoading: false,
    error: null,
  }),
  useCoaNativeExport: () => ({ data: { documents: [] } }),
  useReadCoaNativeExport: () => vi.fn(),
  useOntologyVocabulary: () => ({
    classes: [],
    properties: [],
    isLoading: false,
  }),
}));
vi.mock("../api-hooks/use-graph-metric", () => ({
  useCreateGraphMetric: () => ({ mutate: vi.fn(), isPending: false }),
  useSaveMeasuredMetric: () => ({ mutate: vi.fn(), isPending: false }),
}));

beforeEach(() => window.localStorage.removeItem("scl.locale"));
afterEach(() => window.localStorage.removeItem("scl.locale"));

describe.each([
  {
    locale: "en",
    modeLabel: "Definition mode",
    formatLabel: "Definition format",
    raw: "Raw SPARQL",
  },
  {
    locale: "ja",
    modeLabel: "定義モード",
    formatLabel: "定義形式",
    raw: "Raw SPARQL",
  },
])(
  "definition controls in $locale",
  ({ locale, modeLabel, formatLabel, raw }) => {
    it("names the SQL definition mode control and keeps its choices usable", async () => {
      window.localStorage.setItem("scl.locale", locale);
      const onMode = vi.fn();
      render(
        <LocaleProvider>
          <SqlDefinition
            mode="aggregation"
            onMode={onMode}
            table="orders"
            aggregation={EMPTY_AGGREGATION}
            onAggregation={vi.fn()}
            dialect="TRINO"
            onDialect={vi.fn()}
            dialects={[]}
            onDialects={vi.fn()}
            dialectOptions={[{ value: "TRINO", label: "Trino" }]}
            columns={[]}
            columnsLoading={false}
          />
        </LocaleProvider>,
      );
      const control = await screen.findByRole("toolbar", { name: modeLabel });
      await userEvent.click(within(control).getByText("Raw SQL"));
      expect(onMode).toHaveBeenCalledWith("raw");
    });

    it("names the graph definition mode control and keeps its choices usable", async () => {
      window.localStorage.setItem("scl.locale", locale);
      render(
        <LocaleProvider>
          <GraphMetricForm
            namespaceId="ns"
            dataSourceId="source"
            name="metric"
            description=""
            onCreated={vi.fn()}
          />
        </LocaleProvider>,
      );
      const control = await screen.findByRole("toolbar", { name: modeLabel });
      await userEvent.click(within(control).getByText(raw));
      expect(
        screen.getByRole("textbox", {
          name: locale === "ja" ? "SPARQL 本体" : "SPARQL body",
        }),
      ).toBeInTheDocument();
    });

    it("names the exported definition format control and keeps its choices usable", async () => {
      window.localStorage.setItem("scl.locale", locale);
      render(
        <LocaleProvider>
          <DefinitionDocument
            pathFor={(format) => `/definition?as=${format}`}
            testId="definition"
          />
        </LocaleProvider>,
      );
      const control = await screen.findByRole("toolbar", { name: formatLabel });
      await userEvent.click(within(control).getByText("YAML"));
      expect(screen.getByTestId("definition")).toHaveTextContent(
        '"name":"metric"',
      );
    });
  },
);
