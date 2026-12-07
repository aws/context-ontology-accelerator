// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// The Ontology designer's address ends in /designer; its earlier one, which
// ended in /studio, still opens it. A page with help of its own, as the
// designer has, offers that help under the one help icon, in place of the
// app-wide help.

import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { describe, expect, it, onTestFinished, vi } from "vitest";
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

vi.mock("@components/SchemaAccessGate", () => ({
  SchemaAccessGate: ({ children }: { children: React.ReactNode }) => children,
}));

vi.mock("./pages/PlaygroundHelpPanel", () => ({
  PlaygroundHelpPanel: () => <p>PLAYGROUND HELP</p>,
}));

const DESIGNER = "/namespaces/ns-1/ontology/proposals/p-1/designer";

// A page without help of its own, with a way to the designer.
vi.mock("./pages/HomePage", () => ({
  HomePage: () => {
    const navigate = useNavigate();
    return (
      <button onClick={() => navigate(DESIGNER)}>Open the designer</button>
    );
  },
}));

// The designer, down to its help drawer and where it was opened.
vi.mock("./pages/ontology/studio/StudioPage", async () => {
  const { useEffect } = await import("react");
  const { useToolsPanel } = await import("@components/ToolsPanelProvider");
  function Designer() {
    const { pathname, search, hash } = useLocation();
    const { registerDrawer, unregisterDrawer } = useToolsPanel();
    useEffect(() => {
      registerDrawer({
        id: "designer-help",
        content: <p>DESIGNER HELP</p>,
        trigger: { iconName: "support" },
        ariaLabels: {
          drawerName: "Designer help",
          triggerButton: "Designer help",
        },
      });
      return () => unregisterDrawer("designer-help");
    }, [registerDrawer, unregisterDrawer]);
    return <p data-testid="designer-at">{pathname + search + hash}</p>;
  }
  return { StudioRoute: Designer };
});

function renderAt(path: string) {
  // happy-dom lays out nothing: a wide toolbar shows every drawer's button.
  const box = vi
    .spyOn(HTMLElement.prototype, "getBoundingClientRect")
    .mockReturnValue(new DOMRect(0, 0, 1280, 40));
  onTestFinished(() => box.mockRestore());
  const runtime = {
    region: "us-east-1",
    authority: "https://idp.example.test",
    clientId: "client",
    oidcConfig: { authority: "https://idp.example.test", clientId: "client" },
  } as unknown as React.ContextType<typeof RuntimeConfigContext>;
  const { container } = render(
    <RuntimeConfigContext.Provider value={runtime}>
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={[path]}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>
    </RuntimeConfigContext.Provider>,
  );
  return createWrapper(container).findAppLayoutToolbar()!;
}

describe("the designer's address", () => {
  it("opens the designer", async () => {
    renderAt(DESIGNER);
    expect((await screen.findByTestId("designer-at")).textContent).toBe(
      DESIGNER,
    );
  });

  it("opens the designer from its earlier address, with the query string and hash", async () => {
    renderAt("/namespaces/ns-1/ontology/proposals/p-1/studio?tab=chat#top");
    expect((await screen.findByTestId("designer-at")).textContent).toBe(
      `${DESIGNER}?tab=chat#top`,
    );
  });

  it("keeps an encoded proposal id encoded", async () => {
    renderAt("/namespaces/ns-1/ontology/proposals/p%2F1/studio");
    expect((await screen.findByTestId("designer-at")).textContent).toBe(
      "/namespaces/ns-1/ontology/proposals/p%2F1/designer",
    );
  });
});

describe("the help icon", () => {
  it("opens the app-wide help on a page without help of its own", async () => {
    const layout = renderAt("/");
    await screen.findByRole("button", { name: "Open the designer" });
    expect(layout.findDrawerTriggerById("designer-help")).toBeNull();
    // An icon alone on the toolbar: its accessible name is all a screen reader has.
    expect(
      layout
        .findDrawerTriggerById("help")!
        .getElement()
        .getAttribute("aria-label"),
    ).toBe("Info");
    fireEvent.click(layout.findDrawerTriggerById("help")!.getElement());
    expect(layout.findActiveDrawer()?.getElement()).toHaveTextContent(
      "PLAYGROUND HELP",
    );
  });

  it("opens the designer's own help on the designer, and nothing else does", async () => {
    const layout = renderAt(DESIGNER);
    await screen.findByTestId("designer-at");
    expect(layout.findDrawerTriggerById("help")).toBeNull();
    fireEvent.click(
      layout.findDrawerTriggerById("designer-help")!.getElement(),
    );
    expect(layout.findActiveDrawer()?.getElement()).toHaveTextContent(
      "DESIGNER HELP",
    );
  });

  it("shows the designer's help in place of the app-wide help that was open", async () => {
    const layout = renderAt("/");
    const open = await screen.findByRole("button", {
      name: "Open the designer",
    });
    fireEvent.click(layout.findDrawerTriggerById("help")!.getElement());
    expect(layout.findActiveDrawer()?.getElement()).toHaveTextContent(
      "PLAYGROUND HELP",
    );
    fireEvent.click(open);
    await screen.findByTestId("designer-at");
    expect(layout.findDrawerTriggerById("help")).toBeNull();
    expect(layout.findActiveDrawer()?.getElement()).toHaveTextContent(
      "DESIGNER HELP",
    );
  });
});
