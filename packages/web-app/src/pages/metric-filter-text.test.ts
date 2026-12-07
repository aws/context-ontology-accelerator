// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { formatAppMessage, type AppMessage } from "../i18n/appMessages";
import type { AppMessageValues } from "../i18n/appMessages";
import { describeFilter } from "./metric-filter-text";

const en = (m: AppMessage, v?: AppMessageValues) =>
  formatAppMessage("en", m, v);
const ja = (m: AppMessage, v?: AppMessageValues) =>
  formatAppMessage("ja", m, v);

const PROPERTIES = [
  { key: "name", propertyLabel: "Name" },
  { key: "dataSourceName", propertyLabel: "Data source" },
];

describe("describeFilter", () => {
  it("reads free text as matching any field, never as an undefined property", () => {
    const text = describeFilter(
      [{ operator: ":", value: "app" }],
      PROPERTIES,
      en,
    );
    expect(text).toBe("any field contains “app”");
    expect(text).not.toContain("undefined");
  });

  it("names a property by its label and its operator in words", () => {
    expect(
      describeFilter(
        [
          { propertyKey: "name", operator: ":", value: "app" },
          { propertyKey: "dataSourceName", operator: "=", value: "orders" },
          { propertyKey: "name", operator: "!=", value: "x" },
          { propertyKey: "name", operator: "!:", value: "tmp" },
          { operator: "!:", value: "old" },
        ],
        PROPERTIES,
        en,
      ),
    ).toBe(
      "Name contains “app”, Data source is “orders”, Name is not “x”, Name does not contain “tmp”, no field contains “old”",
    );
  });

  it("is translated", () => {
    expect(
      describeFilter([{ operator: ":", value: "app" }], PROPERTIES, ja),
    ).toBe("いずれかの項目に「app」を含む");
  });

  it("joins the tokens with the filter's own operation, so an 'or' filter does not read as 'and'", () => {
    const tokens = [
      { propertyKey: "name", operator: ":", value: "a" },
      { propertyKey: "name", operator: ":", value: "b" },
    ];
    expect(describeFilter(tokens, PROPERTIES, en, "or")).toBe(
      "Name contains “a” or Name contains “b”",
    );
    expect(describeFilter(tokens, PROPERTIES, en, "and")).toBe(
      "Name contains “a” and Name contains “b”",
    );
  });
});
