// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { createContext, useCallback, useContext, useState } from "react";
import type { IconProps } from "@cloudscape-design/components/icon";

export interface DrawerDefinition {
  /**
   * A page's own help has an id ending in "-help", such as "designer-help":
   * while one is registered, the app-wide help is not offered (see
   * shownDrawers).
   */
  id: string;
  content: React.ReactNode;
  trigger: {
    iconName?: IconProps.Name;
    iconSvg?: React.ReactNode;
  };
  ariaLabels: {
    drawerName: string;
    closeButton?: string;
    triggerButton?: string;
  };
}

/** The app-wide help, the Playground help, which App registers. */
export const APP_HELP_DRAWER_ID = "help";

/** The (i) icon of help: the app-wide help's, and a page's own in its place. */
export const INFO_ICON = (
  <svg
    viewBox="0 0 16 16"
    xmlns="http://www.w3.org/2000/svg"
    focusable="false"
    aria-hidden="true"
  >
    <circle cx="8" cy="8" r="7" fill="none" stroke="currentColor" />
    <path d="M8 12V7M8 6V4" stroke="currentColor" />
  </svg>
);

/** The drawer is a page's own help (see DrawerDefinition.id). */
export function isPageHelpDrawer(id: string): boolean {
  return id !== APP_HELP_DRAWER_ID && id.endsWith("-help");
}

interface ToolsPanelState {
  drawers: DrawerDefinition[];
  activeDrawerId: string | null;
}

/**
 * The drawers the app layout offers. Where a page registered help of its
 * own, the app-wide help is left out, so one help icon opens the page's help;
 * the app-wide help, if it was open, shows as the page's.
 */
export function shownDrawers(state: ToolsPanelState): ToolsPanelState {
  const pageHelp = state.drawers.find((d) => isPageHelpDrawer(d.id));
  if (!pageHelp) return state;
  return {
    drawers: state.drawers.filter((d) => d.id !== APP_HELP_DRAWER_ID),
    activeDrawerId:
      state.activeDrawerId === APP_HELP_DRAWER_ID
        ? pageHelp.id
        : state.activeDrawerId,
  };
}

interface ToolsPanelContextValue {
  state: ToolsPanelState;
  registerDrawer: (drawer: DrawerDefinition) => void;
  unregisterDrawer: (id: string) => void;
  openDrawer: (id: string) => void;
  closeDrawer: () => void;
}

const ToolsPanelContext = createContext<ToolsPanelContextValue>({
  state: { drawers: [], activeDrawerId: null },
  registerDrawer: () => {},
  unregisterDrawer: () => {},
  openDrawer: () => {},
  closeDrawer: () => {},
});

export function ToolsPanelProvider({
  children,
}: {
  children: React.ReactNode;
}) {
  const [state, setState] = useState<ToolsPanelState>({
    drawers: [],
    activeDrawerId: null,
  });

  const registerDrawer = useCallback((drawer: DrawerDefinition) => {
    setState((prev) => {
      const existing = prev.drawers.findIndex((d) => d.id === drawer.id);
      if (existing >= 0) {
        const updated = [...prev.drawers];
        updated[existing] = drawer;
        return { ...prev, drawers: updated };
      }
      return { ...prev, drawers: [...prev.drawers, drawer] };
    });
  }, []);

  const unregisterDrawer = useCallback((id: string) => {
    setState((prev) => ({
      drawers: prev.drawers.filter((d) => d.id !== id),
      activeDrawerId: prev.activeDrawerId === id ? null : prev.activeDrawerId,
    }));
  }, []);

  const openDrawer = useCallback((id: string) => {
    setState((prev) => ({ ...prev, activeDrawerId: id }));
  }, []);

  // Like the split panel's close: with no drawer open the state stays, and
  // nothing renders again.
  const closeDrawer = useCallback(() => {
    setState((prev) =>
      prev.activeDrawerId === null ? prev : { ...prev, activeDrawerId: null },
    );
  }, []);

  return (
    <ToolsPanelContext.Provider
      value={{
        state,
        registerDrawer,
        unregisterDrawer,
        openDrawer,
        closeDrawer,
      }}
    >
      {children}
    </ToolsPanelContext.Provider>
  );
}

export function useToolsPanel() {
  return useContext(ToolsPanelContext);
}
