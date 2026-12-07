// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  CANVAS_FLOOR,
  DEFAULT_PANEL_SIZE,
  isNarrowLayout,
  maxPanelSize,
  MIN_PANEL_SIZE,
  NARROW_LAYOUT,
  panelDisplay,
  storedPanelSize,
  storePanelSize,
  useStoredPanelSize,
  workspaceFloor,
} from "./studio-layout";

const KEY = "scl.designerPanelSize";

/**
 * Stands in for localStorage, holding `stored`; `off` throws on every call,
 * as storage that is turned off or full does. (happy-dom's own storage keeps
 * its methods once used, so a spy on it can miss calls.)
 */
function fakeStorage(
  stored: Record<string, string> = {},
  { off = false } = {},
) {
  const items = new Map(Object.entries(stored));
  const storage = {
    getItem: vi.fn((key: string) => {
      if (off) throw new DOMException("denied", "SecurityError");
      return items.get(key) ?? null;
    }),
    setItem: vi.fn((key: string, value: string) => {
      if (off) throw new DOMException("full", "QuotaExceededError");
      items.set(key, value);
    }),
  };
  vi.stubGlobal("localStorage", storage);
  return storage;
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("the side panel's stored width", () => {
  it("reads the width kept in this browser", () => {
    fakeStorage({ [KEY]: "512" });
    expect(storedPanelSize()).toBe(512);
  });

  it.each([
    ["missing", {}],
    ["not a number", { [KEY]: "wide" }],
    ["zero", { [KEY]: "0" }],
    ["negative", { [KEY]: "-40" }],
  ])("falls back to the default when the value is %s", (_, stored) => {
    fakeStorage(stored);
    expect(storedPanelSize()).toBe(DEFAULT_PANEL_SIZE);
  });

  it("falls back to the default, and keeps nothing, when storage is off", () => {
    const storage = fakeStorage({ [KEY]: "512" }, { off: true });
    expect(storedPanelSize()).toBe(DEFAULT_PANEL_SIZE);
    expect(() => storePanelSize(500)).not.toThrow();
    expect(storage.setItem).toHaveBeenCalledTimes(1);
  });

  it("stores whole pixels", () => {
    const storage = fakeStorage();
    storePanelSize(487.6);
    expect(storage.setItem).toHaveBeenCalledWith(KEY, "488");
  });

  it("writes the width once a drag rests, and at once when the page closes during one", () => {
    vi.useFakeTimers();
    const storage = fakeStorage({ [KEY]: "500" });
    const { result, unmount } = renderHook(() => useStoredPanelSize());
    expect(result.current[0]).toBe(500);
    act(() => {
      result.current[1](510);
      result.current[1](520);
    });
    expect(storage.setItem).not.toHaveBeenCalled();
    act(() => vi.advanceTimersByTime(300));
    expect(storage.setItem).toHaveBeenCalledTimes(1);
    expect(storage.setItem).toHaveBeenLastCalledWith(KEY, "520");
    act(() => result.current[1](600));
    unmount();
    expect(storage.setItem).toHaveBeenCalledTimes(2);
    expect(storage.setItem).toHaveBeenLastCalledWith(KEY, "600");
  });

  it("gives the width last dragged to, before it is written, for a panel drawn again", () => {
    vi.useFakeTimers();
    const storage = fakeStorage({ [KEY]: "500" });
    const { result, rerender } = renderHook(() => useStoredPanelSize());
    act(() => result.current[1](560));
    rerender();
    expect(result.current[0]).toBe(560);
    expect(storage.setItem).not.toHaveBeenCalled();
    // Read from storage once, when the page opened.
    expect(storage.getItem).toHaveBeenCalledTimes(1);
  });
});

describe("the graph and the side panel", () => {
  it("counts a layout too narrow for both, and an unmeasured one as wide", () => {
    expect(isNarrowLayout(0)).toBe(false);
    expect(isNarrowLayout(NARROW_LAYOUT - 1)).toBe(true);
    expect(isNarrowLayout(NARROW_LAYOUT)).toBe(false);
  });

  it("shows both side by side, or in a narrow layout one at a time", () => {
    expect(panelDisplay(true, false)).toBe("all");
    expect(panelDisplay(false, false)).toBe("main-only");
    expect(panelDisplay(true, true)).toBe("panel-only");
    expect(panelDisplay(false, true)).toBe("main-only");
  });

  it("lets the panel grow until the graph has its minimum, once the layout is measured", () => {
    expect(maxPanelSize(0)).toBeUndefined();
    expect(maxPanelSize(1400)).toBe(920);
    expect(maxPanelSize(700)).toBe(MIN_PANEL_SIZE);
  });
});

describe("workspaceFloor", () => {
  /** A workspace `height` tall whose canvas is `canvas` tall, or not drawn (null). */
  function workspace(height: number, canvas: number | null): HTMLElement {
    const root = document.createElement("div");
    const box = document.createElement("div");
    box.className = "coa-studio-canvas";
    root.append(box);
    vi.spyOn(root, "getBoundingClientRect").mockReturnValue(
      new DOMRect(0, 0, 900, height),
    );
    vi.spyOn(box, "getBoundingClientRect").mockReturnValue(
      new DOMRect(0, 0, 600, canvas ?? 0),
    );
    vi.spyOn(box, "getClientRects").mockReturnValue(
      (canvas === null ? [] : [new DOMRect(0, 0, 600, canvas)]) as never,
    );
    return root;
  }

  it("keeps everything but the canvas and gives the canvas the floor", () => {
    // 139.6px of container, search row and notes, rounded up.
    expect(workspaceFloor(workspace(700, 560.4))).toBe(140 + CANVAS_FLOOR);
    // The same rows with the window taller.
    expect(workspaceFloor(workspace(900, 760.4))).toBe(140 + CANVAS_FLOOR);
  });

  it("measures nothing while the graph is hidden, or not there", () => {
    expect(workspaceFloor(workspace(700, null))).toBeNull();
    expect(workspaceFloor(document.createElement("div"))).toBeNull();
  });
});
