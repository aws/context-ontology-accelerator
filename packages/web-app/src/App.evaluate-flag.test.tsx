// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// The deployed app shows no Evaluate link or route unless runtime-config.json sets "evaluatePanel": true.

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

vi.mock("./pages/EvaluateMetrics", () => ({
  EvaluateMetrics: () => <div>EVALUATE PAGE</div>,
}));

function renderAt(path: string, evaluatePanel?: unknown) {
  const runtime = {
    region: "us-east-1",
    authority: "https://idp.example.test",
    clientId: "client",
    oidcConfig: { authority: "https://idp.example.test", clientId: "client" },
    ...(evaluatePanel === undefined ? {} : { evaluatePanel }),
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

describe("the Evaluate page flag in the app shell", () => {
  // The panel is off unless production runtime config sets evaluatePanel to exactly true.
  it.each([undefined, false, "true", 1, "yes", null, {}])(
    "hides the route and the nav link when evaluatePanel is %o",
    (flag) => {
      renderAt("/namespaces/ns-1/evaluate", flag);
      expect(screen.queryByText("EVALUATE PAGE")).toBeNull();
      expect(
        screen.queryAllByRole("link", { name: "Evaluate metrics" }),
      ).toHaveLength(0);
    },
  );

  it("shows the route and the nav link when evaluatePanel is true", async () => {
    renderAt("/namespaces/ns-1/evaluate", true);
    expect(await screen.findByText("EVALUATE PAGE")).toBeInTheDocument();
    // The side navigation links it (the breadcrumb names the current page too, without an href).
    const hrefs = screen
      .getAllByRole("link", { name: "Evaluate metrics" })
      .map((a) => a.getAttribute("href"));
    expect(hrefs).toContain("/namespaces/ns-1/evaluate");
  });
});

// The nav link says what it evaluates, next to Metrics; the flag still gates it.
describe("the Evaluate metrics nav label", () => {
  it("is 'Evaluate metrics', right after 'Metrics', when evaluatePanel is true", async () => {
    renderAt("/namespaces/ns-1/evaluate", true);
    await screen.findByText("EVALUATE PAGE");
    const links = screen.getAllByRole("link").map((a) => a.textContent?.trim());
    const at = links.indexOf("Metrics");
    expect(at).toBeGreaterThanOrEqual(0);
    expect(links[at + 1]).toBe("Evaluate metrics");
  });

  it("is absent when evaluatePanel is not true", () => {
    renderAt("/namespaces/ns-1/evaluate", false);
    expect(
      screen.queryAllByRole("link", { name: "Evaluate metrics" }),
    ).toHaveLength(0);
  });
});
