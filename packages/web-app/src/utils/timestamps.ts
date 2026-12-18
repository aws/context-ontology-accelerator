// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * A time in the Cloudscape absolute format, "November 19, 2026, 20:35
 * (UTC-5:00)": the full date, a 24-hour time and the viewer's UTC offset,
 * never abbreviated. Japanese writes the date its own way and drops the
 * comma after it. A missing value reads "-"; one that is not a time is shown
 * as it is.
 */
export function formatCloudscapeTimestamp(
  value: string | number | Date | null | undefined,
  locale: string = "en",
): string {
  if (value === null || value === undefined || value === "") return "-";
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const japanese = locale.startsWith("ja");
  const day = cloudscapeDay(date, japanese);
  const time = new Intl.DateTimeFormat("en-GB", {
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(date);
  return `${day}${japanese ? " " : ", "}${time} (${utcOffset(date)})`;
}

/**
 * The day alone in the Cloudscape absolute format, "November 19, 2026"
 * (Japanese "2026年11月19日"). A missing value reads "-"; one that is not a
 * time is shown as it is.
 */
export function formatCloudscapeDate(
  value: string | number | Date | null | undefined,
  locale: string = "en",
): string {
  if (value === null || value === undefined || value === "") return "-";
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return cloudscapeDay(date, locale.startsWith("ja"));
}

function cloudscapeDay(date: Date, japanese: boolean): string {
  return new Intl.DateTimeFormat(japanese ? "ja-JP" : "en-US", {
    year: "numeric",
    month: "long",
    day: "numeric",
  }).format(date);
}

/** The viewer's offset from UTC at that time, as "UTC+9:00" or "UTC-5:00". */
function utcOffset(date: Date): string {
  const minutes = -date.getTimezoneOffset();
  const sign = minutes < 0 ? "-" : "+";
  const abs = Math.abs(minutes);
  return `UTC${sign}${Math.floor(abs / 60)}:${String(abs % 60).padStart(2, "0")}`;
}
