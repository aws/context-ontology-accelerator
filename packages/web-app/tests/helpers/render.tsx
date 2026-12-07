// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  RuntimeConfigContext,
  type RuntimeContext,
} from "../../src/components/RuntimeContext";
import { LocaleProvider } from "../../src/i18n/LocaleProvider";

/** The deployment settings every test page runs with; a test adds the feature switches it needs. */
export const TEST_RUNTIME: RuntimeContext = {
  region: "us-east-1",
  authority: "https://test.example",
  clientId: "test",
  oidcConfig: { authority: "https://test.example", clientId: "test" },
};

/** A query client that fails at once, so a test sees an error instead of waiting through retries. */
export const testQueryClient = () =>
  new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });

/** Renders ``ui`` inside the providers the app wraps every page in: locale, runtime settings, queries, router. */
export function renderWithAppProviders(
  ui: React.ReactElement,
  {
    runtime = {},
    initialEntries,
  }: { runtime?: Partial<RuntimeContext>; initialEntries?: string[] } = {},
) {
  return render(
    <LocaleProvider>
      <RuntimeConfigContext.Provider value={{ ...TEST_RUNTIME, ...runtime }}>
        <QueryClientProvider client={testQueryClient()}>
          <MemoryRouter initialEntries={initialEntries}>{ui}</MemoryRouter>
        </QueryClientProvider>
      </RuntimeConfigContext.Provider>
    </LocaleProvider>,
  );
}
