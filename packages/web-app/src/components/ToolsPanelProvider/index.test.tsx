// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { act, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import {
  APP_HELP_DRAWER_ID,
  INFO_ICON,
  isPageHelpDrawer,
  shownDrawers,
  ToolsPanelProvider,
  useToolsPanel,
  type DrawerDefinition,
} from "./index";

let renders = 0;
let tools: ReturnType<typeof useToolsPanel> | null = null;

/** Reads the drawers as the app shell does, and counts its renders. */
function Consumer() {
  tools = useToolsPanel();
  renders += 1;
  return <p>{tools.state.activeDrawerId ?? "none"}</p>;
}

function renderTools() {
  renders = 0;
  render(
    <ToolsPanelProvider>
      <Consumer />
    </ToolsPanelProvider>,
  );
}

function drawer(id: string): DrawerDefinition {
  return {
    id,
    content: id,
    trigger: { iconSvg: INFO_ICON },
    ariaLabels: { drawerName: id },
  };
}

const APP_HELP = drawer(APP_HELP_DRAWER_ID);
const GET_STARTED = drawer("onboarding");
const DESIGNER_HELP = drawer("designer-help");

describe("ToolsPanelProvider", () => {
  it("does not render its consumers again when no drawer is open and one is closed", () => {
    renderTools();
    const before = renders;
    act(() => tools?.closeDrawer());
    expect(renders).toBe(before);
    expect(screen.getByText("none")).toBeInTheDocument();
  });

  it("closes the open drawer", () => {
    renderTools();
    act(() => tools?.openDrawer("help"));
    expect(screen.getByText("help")).toBeInTheDocument();
    act(() => tools?.closeDrawer());
    expect(screen.getByText("none")).toBeInTheDocument();
  });
});

describe("the drawers the app layout offers", () => {
  it("knows a page's own help by its id", () => {
    expect(isPageHelpDrawer("designer-help")).toBe(true);
    expect(isPageHelpDrawer("versions-help")).toBe(true);
    expect(isPageHelpDrawer(APP_HELP_DRAWER_ID)).toBe(false);
    expect(isPageHelpDrawer("onboarding")).toBe(false);
  });

  it("offers the app-wide help where no page has help of its own", () => {
    const state = {
      drawers: [APP_HELP, GET_STARTED],
      activeDrawerId: APP_HELP_DRAWER_ID,
    };
    expect(shownDrawers(state)).toBe(state);
  });

  it("offers a page's own help in place of the app-wide help, and leaves the other drawers", () => {
    expect(
      shownDrawers({
        drawers: [APP_HELP, GET_STARTED, DESIGNER_HELP],
        activeDrawerId: null,
      }),
    ).toEqual({ drawers: [GET_STARTED, DESIGNER_HELP], activeDrawerId: null });
  });

  it("shows the page's help where the app-wide help was open", () => {
    expect(
      shownDrawers({
        drawers: [APP_HELP, DESIGNER_HELP],
        activeDrawerId: APP_HELP_DRAWER_ID,
      }).activeDrawerId,
    ).toBe("designer-help");
    expect(
      shownDrawers({
        drawers: [APP_HELP, GET_STARTED, DESIGNER_HELP],
        activeDrawerId: "onboarding",
      }).activeDrawerId,
    ).toBe("onboarding");
  });

  it("offers the app-wide help again once the page's help goes", () => {
    renderTools();
    act(() => {
      tools?.registerDrawer(APP_HELP);
      tools?.registerDrawer(DESIGNER_HELP);
    });
    expect(shownDrawers(tools!.state).drawers.map((d) => d.id)).toEqual([
      "designer-help",
    ]);
    act(() => tools?.unregisterDrawer("designer-help"));
    expect(shownDrawers(tools!.state).drawers.map((d) => d.id)).toEqual([
      APP_HELP_DRAWER_ID,
    ]);
  });
});
