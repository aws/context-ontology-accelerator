// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * What the app shell shows on the current route: the side navigation, the
 * content width, whether the page asked for full screen, and the split
 * panel's size. Kept out of App.tsx, which no test renders, so the rules can
 * be tested on their own.
 */
import { useCallback, useState } from "react";
import { useMatch } from "react-router-dom";
import { useFullScreen } from "@components/FullScreenProvider";

/**
 * The Ontology designer's route. App.tsx declares it as a literal, which
 * App.routes.test.ts reads and compares with this one. Its earlier address,
 * …/studio, redirects here.
 */
export const DESIGNER_PATH =
  "/namespaces/:namespaceId/ontology/proposals/:proposalId/designer";

export interface ShellLayout {
  readonly navigationOpen: boolean;
  readonly setNavigationOpen: (open: boolean) => void;
  /** Number.MAX_VALUE uses the whole width; undefined keeps Cloudscape's cap. */
  readonly maxContentWidth: number | undefined;
  /** The page is full screen, so the shell hides its chrome. */
  readonly chromeHidden: boolean;
}

export function useShellLayout(): ShellLayout {
  const designer = useMatch(DESIGNER_PATH) !== null;
  const { fullScreen } = useFullScreen();
  const [navOpen, setNavOpen] = useState(true);
  // The designer is an editing page, so its side navigation starts closed. It
  // has a state of its own: the user can open it there, which holds on
  // designer pages until a reload and leaves the other pages as they were.
  const [designerNavOpen, setDesignerNavOpen] = useState(false);
  return {
    navigationOpen: designer ? designerNavOpen : navOpen,
    setNavigationOpen: designer ? setDesignerNavOpen : setNavOpen,
    maxContentWidth: designer ? Number.MAX_VALUE : undefined,
    // Only the designer asks for full screen; on any other route (the moment
    // before the designer's own cleanup turns it off) the chrome shows.
    chromeHidden: designer && fullScreen,
  };
}

export type SplitPanelPosition = "side" | "bottom";

/**
 * The split panel's size at `position`, and the function its resize calls.
 * The app layout keeps one size for both positions: a width dragged at the
 * side would open the next panel at the bottom that tall (pages open their
 * panel at the side, and its preferences can move it to the bottom). So each
 * position keeps its own. Until the panel is resized at a position, it opens there at
 * the app layout's own default: a third of the window's width at the side,
 * half its height at the bottom.
 */
export function useSplitPanelSize(
  position: SplitPanelPosition,
): [number, (size: number) => void] {
  const [sizes, setSizes] = useState<
    Partial<Record<SplitPanelPosition, number>>
  >({});
  const setSize = useCallback(
    (size: number) => setSizes((s) => ({ ...s, [position]: size })),
    [position],
  );
  return [sizes[position] ?? defaultSplitPanelSize(position), setSize];
}

function defaultSplitPanelSize(position: SplitPanelPosition): number {
  const { clientWidth, clientHeight } = document.documentElement;
  return position === "side" ? clientWidth / 3 : clientHeight / 2;
}
