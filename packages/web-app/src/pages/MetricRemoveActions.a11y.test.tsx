// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useState } from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  LocaleProvider,
  type AppTranslate,
  type SupportedLocale,
} from "../i18n/LocaleProvider";
import { formatAppMessage } from "../i18n/appMessages";
import { SqlDefinition, EMPTY_AGGREGATION } from "./SqlDefinition";
import {
  GraphMetricConditionRow,
  GraphRawFields,
} from "./graph-metric-form-fields";
import type { Condition } from "./sparql-segment-builder";
import type { SqlFilter } from "./sql-aggregation";
import type { GraphParameterInput } from "./graph-metric-documents";

afterEach(() => {
  window.localStorage.removeItem("scl.locale");
});

const condition: Condition = {
  hops: [],
  property: "https://example.test/income",
  valueKind: "number",
  comparator: ">",
  value: { kind: "value", text: "2" },
  inline: false,
  variable: "income",
};

function Parameters({ t }: { t: AppTranslate }) {
  const [rows, setRows] = useState<GraphParameterInput[]>([
    { name: "minScore", type: "number" },
    { name: "", type: "number" },
  ]);
  return (
    <GraphRawFields
      rawMember="member"
      setRawMember={vi.fn()}
      rawText=""
      setRawText={vi.fn()}
      rawParameters={rows}
      setRawParameters={setRows}
      fieldErrors={{}}
      t={t}
    />
  );
}

const locales: SupportedLocale[] = ["en", "ja"];

describe.each(locales)("metric remove controls in %s", (locale) => {
  const t: AppTranslate = (message, values) =>
    formatAppMessage(locale, message, values);

  it("identifies the condition number and removes the selected condition", async () => {
    const removeFirst = vi.fn();
    const removeSecond = vi.fn();
    render(
      <>
        {[removeFirst, removeSecond].map((remove, i) => (
          <GraphMetricConditionRow
            key={i}
            c={condition}
            i={i}
            pathOptions={[]}
            choosePath={vi.fn()}
            chooseComparator={vi.fn()}
            compareWith={vi.fn()}
            setCondition={vi.fn()}
            setParameter={vi.fn()}
            remove={remove}
            t={t}
          />
        ))}
      </>,
    );
    await userEvent.click(
      screen.getByRole("button", {
        name: locale === "ja" ? "条件 2 を削除" : "Remove condition 2",
      }),
    );
    expect(removeSecond).toHaveBeenCalledOnce();
    expect(removeFirst).not.toHaveBeenCalled();
  });

  it("identifies SQL filters by number and retains the other filter", async () => {
    window.localStorage.setItem("scl.locale", locale);
    const onAggregation = vi.fn();
    const first: SqlFilter = {
      column: "amount",
      operator: "=",
      value: "1",
      type: "number",
    };
    render(
      <LocaleProvider>
        <SqlDefinition
          mode="aggregation"
          onMode={vi.fn()}
          table="orders"
          aggregation={{
            ...EMPTY_AGGREGATION,
            filters: [first, { ...first, value: "2" }],
          }}
          onAggregation={onAggregation}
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
    await userEvent.click(
      await screen.findByRole("button", {
        name: locale === "ja" ? "フィルター 2 を削除" : "Remove filter 2",
      }),
    );
    expect(onAggregation).toHaveBeenCalledWith(
      expect.objectContaining({ filters: [first] }),
    );
  });

  it("identifies named parameters and uses a number for an unnamed parameter", async () => {
    render(<Parameters t={t} />);
    expect(
      screen.getByRole("button", {
        name: locale === "ja" ? "パラメーター 2 を削除" : "Remove parameter 2",
      }),
    ).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", {
        name:
          locale === "ja"
            ? "パラメーター minScore を削除"
            : "Remove parameter minScore",
      }),
    );
    expect(screen.queryByDisplayValue("minScore")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", {
        name: locale === "ja" ? "パラメーター 1 を削除" : "Remove parameter 1",
      }),
    ).toBeInTheDocument();
  });
});
