// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { screen, within } from "@testing-library/react";
import type userEvent from "@testing-library/user-event";
import { expect } from "vitest";
import type { MetricRecord } from "../../src/api-hooks/use-metrics";

export const exportSelections = [
  { raw: 2, fragments: 0 },
  { raw: 0, fragments: 2 },
  { raw: 1, fragments: 1 },
  { raw: 2, fragments: 2 },
];

export function exportMetric(
  name: string,
  fragment = false,
): MetricRecord & { name: string } {
  return {
    name,
    description: name,
    sourceTable: "customers",
    dataSourceId: "S1",
    expression: {
      dialects: fragment
        ? []
        : [{ dialect: "TRINO", expression: "SELECT COUNT(*) FROM customers" }],
    },
    ...(fragment
      ? {
          fragment: {
            memberKey: "c.customer_id",
            joins: [],
            filters: [],
            parameters: [],
            measures: [],
            dimensions: {},
          },
        }
      : {}),
  };
}

export function selectedExportMetrics(raw: number, fragments: number) {
  return [
    ...Array.from({ length: raw }, (_, i) => exportMetric(`raw_${i}`)),
    ...Array.from({ length: fragments }, (_, i) =>
      exportMetric(`fragment_${i}`, true),
    ),
  ];
}

// Cloudscape retains closed dialogs in the DOM together with their footer buttons.
export function pageButtons(name: string) {
  return screen
    .queryAllByRole("button", { name })
    .filter((button) => !button.closest('[role="dialog"]'));
}
export function pageButton(name: string) {
  const buttons = pageButtons(name);
  expect(buttons).toHaveLength(1);
  return buttons[0];
}
export function dialogTitled(name: string | RegExp) {
  const dialog = screen
    .getByRole("heading", { name })
    .closest('[role="dialog"]');
  if (!(dialog instanceof HTMLElement))
    throw new Error(`Missing dialog: ${name}`);
  return dialog;
}
export async function selectRows(
  user: ReturnType<typeof userEvent.setup>,
  names: string[],
) {
  for (const name of names) {
    const row = screen.getByRole("row", { name: new RegExp(name, "i") });
    await user.click(within(row).getByRole("checkbox"));
  }
}
