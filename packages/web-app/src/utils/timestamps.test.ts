// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { formatCloudscapeDate, formatCloudscapeTimestamp } from "./timestamps";

// Noon on the viewer's clock (no offset): November 19 in every time zone.
const NOON = "2026-11-19T12:00:00";

describe("formatCloudscapeTimestamp", () => {
  it("writes the full date, a 24-hour time and the UTC offset", () => {
    expect(formatCloudscapeTimestamp(NOON)).toMatch(
      /^November 19, 2026, \d{2}:\d{2} \(UTC[+-]\d{1,2}:\d{2}\)$/,
    );
  });

  it("writes the offset the viewer's clock uses at that time", () => {
    const minutes = -new Date(NOON).getTimezoneOffset();
    const sign = minutes < 0 ? "-" : "+";
    const abs = Math.abs(minutes);
    const offset = `UTC${sign}${Math.floor(abs / 60)}:${String(abs % 60).padStart(2, "0")}`;
    expect(formatCloudscapeTimestamp(NOON)).toContain(`(${offset})`);
  });

  it("writes a Japanese date for the Japanese locale", () => {
    expect(formatCloudscapeTimestamp(NOON, "ja")).toMatch(
      /^2026年11月19日 \d{2}:\d{2} \(UTC[+-]\d{1,2}:\d{2}\)$/,
    );
  });

  it("reads a missing value as a dash and keeps a value that is not a time", () => {
    expect(formatCloudscapeTimestamp(null)).toBe("-");
    expect(formatCloudscapeTimestamp(undefined)).toBe("-");
    expect(formatCloudscapeTimestamp("")).toBe("-");
    expect(formatCloudscapeTimestamp("not a time")).toBe("not a time");
  });
});

describe("formatCloudscapeDate", () => {
  it("writes the full date alone, in English or Japanese", () => {
    expect(formatCloudscapeDate(NOON)).toBe("November 19, 2026");
    expect(formatCloudscapeDate(NOON, "ja")).toBe("2026年11月19日");
  });

  it("reads a missing value as a dash and keeps a value that is not a time", () => {
    expect(formatCloudscapeDate(null)).toBe("-");
    expect(formatCloudscapeDate("")).toBe("-");
    expect(formatCloudscapeDate("not a time")).toBe("not a time");
  });
});
