// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The designer page's layout: the side panel's width kept in this browser,
 * which of the graph and the side panel show, and the height the workspace
 * needs so the graph stays readable.
 */
import { useCallback, useEffect, useRef } from "react";
import type { PanelLayoutProps } from "@cloudscape-design/components/panel-layout";

/**
 * The side panel's width until the user drags it: room for the six tabs'
 * names side by side, in English and Japanese, so none is behind a scroll
 * arrow. A narrower layout gets less (maxPanelSize keeps the graph its
 * room).
 */
export const DEFAULT_PANEL_SIZE = 560;
/** The narrowest side panel: room for the Inspector's forms. */
export const MIN_PANEL_SIZE = 320;
/** The narrowest the graph gets beside the side panel. */
export const MIN_GRAPH_WIDTH = 480;
/** A layout narrower than this has no room for both: they take turns. */
export const NARROW_LAYOUT = MIN_PANEL_SIZE + MIN_GRAPH_WIDTH;
/**
 * A window narrower than this opens with the side panel hidden. The layout is
 * the window less the content paddings (24px a side), and it has no measured
 * width yet when the page first draws.
 */
export const NARROW_WINDOW = NARROW_LAYOUT + 48;
/** The shortest canvas the graph gets; in a shorter window the page scrolls. */
export const CANVAS_FLOOR = 480;

const PANEL_SIZE_KEY = "scl.designerPanelSize";
/** A drag reports every move; the width is written once it rests this long. */
const PANEL_SIZE_SAVE_MS = 300;

/** The side panel width stored in this browser, or the default. */
export function storedPanelSize(): number {
  try {
    const stored = Number(window.localStorage.getItem(PANEL_SIZE_KEY));
    return Number.isFinite(stored) && stored > 0 ? stored : DEFAULT_PANEL_SIZE;
  } catch {
    return DEFAULT_PANEL_SIZE;
  }
}

export function storePanelSize(size: number): void {
  try {
    window.localStorage.setItem(PANEL_SIZE_KEY, String(Math.round(size)));
  } catch {
    // Storage is off or full: the width lasts until the page is left.
  }
}

/**
 * The side panel width to open with, and the function a resize calls: the
 * stored width at first, then the width last dragged to, for a workspace
 * drawn again (after Retry, say), as the panel reads its width only when it
 * is first drawn. The width is written when the drag rests, and at once when
 * the page closes during a drag.
 */
export function useStoredPanelSize(): [number, (size: number) => void] {
  // A ref, not state: a drag reports every move, and the page need not draw
  // again for each.
  const latest = useRef(0);
  if (latest.current === 0) latest.current = storedPanelSize();
  const pending = useRef<number | null>(null);
  const timer = useRef(0);
  const save = useCallback(() => {
    window.clearTimeout(timer.current);
    if (pending.current !== null) storePanelSize(pending.current);
    pending.current = null;
  }, []);
  const resized = useCallback(
    (size: number) => {
      latest.current = size;
      pending.current = size;
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(save, PANEL_SIZE_SAVE_MS);
    },
    [save],
  );
  useEffect(() => save, [save]);
  return [latest.current, resized];
}

/** Whether a layout `width` wide has no room for the graph beside the panel. 0 is not measured yet, and counts as wide. */
export function isNarrowLayout(width: number): boolean {
  return width > 0 && width < NARROW_LAYOUT;
}

/**
 * What the workspace shows: both side by side, or in a narrow layout the
 * graph or the panel, as the user switches.
 */
export function panelDisplay(
  panelShown: boolean,
  narrow: boolean,
): PanelLayoutProps.Display {
  if (!panelShown) return "main-only";
  return narrow ? "panel-only" : "all";
}

/** The widest side panel that leaves the graph its minimum, once the layout is measured. */
export function maxPanelSize(layoutWidth: number): number | undefined {
  return layoutWidth > 0
    ? Math.max(MIN_PANEL_SIZE, layoutWidth - MIN_GRAPH_WIDTH)
    : undefined;
}

/**
 * The workspace height at which the graph's canvas (`.coa-studio-canvas`) is
 * CANVAS_FLOOR tall: everything in the workspace but the canvas (the graph's
 * container, its search row and notes) keeps its height, and the canvas takes
 * the rest. Null while the graph is not drawn (a narrow layout showing the
 * panel), when nothing can be measured.
 */
export function workspaceFloor(workspace: HTMLElement): number | null {
  const canvas = workspace.querySelector<HTMLElement>(".coa-studio-canvas");
  if (!canvas || canvas.getClientRects().length === 0) return null;
  const others =
    workspace.getBoundingClientRect().height -
    canvas.getBoundingClientRect().height;
  return Math.ceil(others + CANVAS_FLOOR);
}
