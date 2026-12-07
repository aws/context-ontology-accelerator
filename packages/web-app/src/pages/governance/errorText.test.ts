// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";
import { ApiError } from "@components/ApiClientProvider";
import { errorText } from "./errorText";

describe("errorText", () => {
  const fallback = "Couldn't publish rules. Please try again.";

  it("shows the API's specific reason for a 4xx", () => {
    const err = new ApiError(
      422,
      "",
      "this namespace has no published ontology",
    );
    expect(errorText(err, fallback)).toBe(
      "this namespace has no published ontology",
    );
  });

  it("shows the friendly fallback for a 5xx instead of raw server text", () => {
    expect(
      errorText(new ApiError(500, "", "Internal server error"), fallback),
    ).toBe(fallback);
    expect(errorText(new ApiError(502, "", "Bad Gateway"), fallback)).toBe(
      fallback,
    );
  });

  it("shows the fallback for a network failure or an empty message", () => {
    expect(errorText(new Error("Failed to fetch"), fallback)).toBe(fallback);
    expect(errorText(new ApiError(400, "", "  "), fallback)).toBe(fallback);
    expect(errorText(null, fallback)).toBe(fallback);
  });
});
