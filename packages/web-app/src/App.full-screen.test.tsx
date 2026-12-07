// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Full screen hides the shell's chrome around the Ontology designer, not its
// drawers: a page's Info link still opens its help there, and the drawers'
// buttons stay in the layout's toolbar.

import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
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

// The gate asks the API whether the role sees the ontology; these tests are
// about the shell around the page.
vi.mock("@components/SchemaAccessGate", () => ({
  SchemaAccessGate: ({ children }: { children: React.ReactNode }) => children,
}));

// The designer, down to what the shell sees of it: a help drawer of its own,
// as the Versions tab has, its Full screen button, and an Info link.
vi.mock("./pages/ontology/studio/StudioPage", async () => {
  const { useEffect } = await import("react");
  const { useFullScreen } = await import("@components/FullScreenProvider");
  const { useToolsPanel } = await import("@components/ToolsPanelProvider");
  function Designer() {
    const { fullScreen, setFullScreen } = useFullScreen();
    const { registerDrawer, unregisterDrawer, openDrawer } = useToolsPanel();
    useEffect(() => {
      registerDrawer({
        id: "designer-help",
        content: <p>DESIGNER HELP</p>,
        trigger: { iconName: "support" },
        ariaLabels: {
          drawerName: "Designer help",
          triggerButton: "Designer help",
          closeButton: "Close designer help",
        },
      });
      return () => unregisterDrawer("designer-help");
    }, [registerDrawer, unregisterDrawer]);
    return (
      <>
        <button onClick={() => setFullScreen(!fullScreen)}>
          {fullScreen ? "Exit full screen" : "Full screen"}
        </button>
        <button onClick={() => openDrawer("designer-help")}>Info</button>
      </>
    );
  }
  return { StudioRoute: Designer };
});

const DESIGNER = "/namespaces/ns-1/ontology/proposals/p-1/designer";

function renderDesigner() {
  // happy-dom lays out nothing, so the toolbar would measure 0 wide and put
  // every drawer button in its overflow menu; a wide window shows them.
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
        <MemoryRouter initialEntries={[DESIGNER]}>
          <App />
        </MemoryRouter>
      </QueryClientProvider>
    </RuntimeConfigContext.Provider>,
  );
  return createWrapper(container).findAppLayoutToolbar()!;
}

/** The top navigation, the breadcrumbs and the side navigation are hidden. */
function expectChromeHidden() {
  expect(document.getElementById("top-nav")).toHaveStyle({ display: "none" });
  expect(screen.queryByRole("navigation", { name: "Breadcrumbs" })).toBeNull();
  // Not only closed, as the designer starts it: not there at all.
  expect(
    screen.queryByRole("link", { name: "Sources", hidden: true }),
  ).toBeNull();
}

describe("the drawers while the designer is full screen", () => {
  it("keeps the drawers' buttons and opens the page's help from its Info link", async () => {
    const layout = renderDesigner();
    fireEvent.click(await screen.findByRole("button", { name: "Full screen" }));
    expectChromeHidden();
    // The page's own help, in place of the shell's.
    expect(layout.findDrawerTriggerById("help")).toBeNull();
    expect(layout.findDrawerTriggerById("designer-help")).not.toBeNull();
    expect(layout.findActiveDrawer()).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Info" }));
    expect(layout.findActiveDrawer()?.getElement()).toHaveTextContent(
      "DESIGNER HELP",
    );
    expectChromeHidden();
  });

  it("opens and closes a drawer from its button", async () => {
    const layout = renderDesigner();
    fireEvent.click(await screen.findByRole("button", { name: "Full screen" }));
    const trigger = layout.findDrawerTriggerById("designer-help")!.getElement();
    fireEvent.click(trigger);
    expect(layout.findActiveDrawer()?.getElement()).toHaveTextContent(
      "DESIGNER HELP",
    );
    fireEvent.click(layout.findActiveDrawerCloseButton()!.getElement());
    expect(layout.findActiveDrawer()).toBeNull();
    // Closed, the drawer hands the focus back to its button.
    await waitFor(() => expect(trigger).toHaveFocus());
  });

  it("keeps the help open as the designer enters and leaves full screen", async () => {
    const layout = renderDesigner();
    fireEvent.click(await screen.findByRole("button", { name: "Info" }));
    expect(layout.findActiveDrawer()?.getElement()).toHaveTextContent(
      "DESIGNER HELP",
    );
    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    expectChromeHidden();
    expect(layout.findActiveDrawer()?.getElement()).toHaveTextContent(
      "DESIGNER HELP",
    );
    fireEvent.click(screen.getByRole("button", { name: "Exit full screen" }));
    expect(document.getElementById("top-nav")).not.toHaveStyle({
      display: "none",
    });
    expect(
      screen.getByRole("navigation", { name: "Breadcrumbs" }),
    ).toBeInTheDocument();
    expect(layout.findActiveDrawer()?.getElement()).toHaveTextContent(
      "DESIGNER HELP",
    );
  });
});
