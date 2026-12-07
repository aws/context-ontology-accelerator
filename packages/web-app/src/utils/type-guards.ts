// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/** A plain object (not null, not an array): its fields can be read as unknown and narrowed. */
export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Whether ``value`` is one of ``values``: narrows a select's string value to the union it was built from. */
export function isOneOf<T extends string>(
  values: readonly T[],
  value: unknown,
): value is T {
  return values.some((v) => v === value);
}
