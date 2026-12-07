// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import App from "./App";

vi.mock("./auth", () => ({
  useUser: () => ({
    user: { profile: { email: "demo@example.test" } },
    logout: vi.fn(),
  }),
}));

vi.mock("./components/NamespaceProvider", () => ({
  NamespaceProvider: ({ children }: { children: React.ReactNode }) => children,
  useCurrentNamespace: () => ({
    current: { namespaceId: "ns-1", name: "demo" },
    namespaces: [{ namespaceId: "ns-1", name: "demo" }],
    setNamespace: vi.fn(),
    namespaceId: "ns-1",
    isLoading: false,
  }),
}));

vi.mock("./pages/GraphMetricDetail", () => ({
  GraphMetricDetail: () => <div>GRAPH METRIC PAGE</div>,
}));

vi.mock("./pages/MetricForm", () => ({
  MetricForm: () => <div>METRIC FORM</div>,
}));

function renderAt(path: string) {
  const runtime = {
    region: "us-east-1",
    authority: "https://idp.example.test",
    clientId: "client",
    oidcConfig: { authority: "https://idp.example.test", clientId: "client" },
  } as unknown as React.ContextType<typeof RuntimeConfigContext>;
  return render(
    <RuntimeConfigContext.Provider value={runtime}>
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={[path]}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>
    </RuntimeConfigContext.Provider>,
  );
}

const DETAIL = "/namespaces/ns-1/graph-metrics/seg-1";
const EDIT = "/namespaces/ns-1/graph-metrics/seg-1/edit";

describe("the graph-metric routes", () => {
  it("routes to the graph-metric page and its edit form", async () => {
    renderAt(DETAIL);
    expect(await screen.findByText("GRAPH METRIC PAGE")).toBeInTheDocument();
    renderAt(EDIT);
    expect(await screen.findByText("METRIC FORM")).toBeInTheDocument();
  });

  it("keeps the SQL metric edit form", async () => {
    renderAt("/namespaces/ns-1/metrics/revenue/edit");
    expect(await screen.findByText("METRIC FORM")).toBeInTheDocument();
  });
});
