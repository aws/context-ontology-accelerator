// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import {
  StaticApiClientProvider,
  type ApiClient,
} from "@components/ApiClientProvider";
import { EvaluatePanel, refusalMessage } from "./EvaluatePanel";
import { formatAppMessage } from "../i18n/appMessages";
import { SUPPORTED_LOCALES } from "../i18n/LocaleProvider";

/** Evaluate metrics says what it runs, and where SQL metrics are answered. */
const CATALOG = { entities: [], segments: [], metrics: [] };

function client(): ApiClient {
  return {
    get: <T,>() => Promise.resolve(CATALOG as T),
    post: vi.fn(
      <T,>() => Promise.reject(new Error("unused")) as Promise<T>,
    ) as ApiClient["post"],
    put: <T,>() => Promise.reject(new Error("unused")) as Promise<T>,
    del: <T,>() => Promise.reject(new Error("unused")) as Promise<T>,
  };
}

describe("Evaluate metrics, what it runs", () => {
  it("runs governed metrics and points SQL metrics to the Playground", async () => {
    render(
      <MemoryRouter>
        <QueryClientProvider client={new QueryClient()}>
          <StaticApiClientProvider client={client()}>
            <EvaluatePanel namespaceId="ns" />
          </StaticApiClientProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    );
    const note = await waitFor(() =>
      screen.getByTestId("evaluate-what-it-runs"),
    );
    expect(note).toHaveTextContent(
      "Evaluate a graph metric over a segment's members. SQL metrics are answered in the Playground.",
    );
    expect(note).not.toHaveTextContent(/governed/i);
    expect(
      within(note).getByRole("link", { name: "Playground" }),
    ).toHaveAttribute("href", "/playground");
  });

  it.each([
    "multiple_data_sources",
    "alias_conflict",
    "duplicate_name",
    "in_use",
    "shadowed_metric",
  ])("uses plain metric terminology for %s", (code) => {
    for (const locale of SUPPORTED_LOCALES) {
      const message = refusalMessage(
        (key, values) => formatAppMessage(locale, key, values),
        code,
      );
      expect(message).not.toMatch(/governed|ガバナンス/i);
    }
  });
});
